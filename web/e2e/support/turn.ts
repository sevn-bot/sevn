/**
 * Minimal local TURN server for the remote-access Playwright e2e (plan 0080 W1.5).
 * UDP only, long-term credential auth (HMAC-SHA1 TURN REST credentials), Allocate,
 * Refresh, CreatePermission, ChannelBind, Send/Data indications and ChannelData.
 */
import {
  createHash,
  createHmac,
  randomBytes,
  timingSafeEqual,
} from "node:crypto";
import { createSocket, type RemoteInfo, type Socket } from "node:dgram";

const MAGIC = 0x2112a442;
const REALM = "sevn";
const NONCE = randomBytes(8).toString("hex");

const ATTR_USERNAME = 0x0006;
const ATTR_MESSAGE_INTEGRITY = 0x0008;
const ATTR_ERROR_CODE = 0x0009;
const ATTR_CHANNEL_NUMBER = 0x000c;
const ATTR_LIFETIME = 0x000d;
const ATTR_XOR_PEER_ADDRESS = 0x0012;
const ATTR_DATA = 0x0013;
const ATTR_REALM = 0x0014;
const ATTR_NONCE = 0x0015;
const ATTR_XOR_RELAYED_ADDRESS = 0x0016;
const ATTR_XOR_MAPPED_ADDRESS = 0x0020;

const METHOD_ALLOCATE = 0x003;
const METHOD_REFRESH = 0x004;
const METHOD_SEND = 0x006;
const METHOD_DATA = 0x007;
const METHOD_CREATE_PERMISSION = 0x008;
const METHOD_CHANNEL_BIND = 0x009;

function encodeType(method: number, cls: number): number {
  return (
    (method & 0x000f) |
    ((method & 0x0070) << 1) |
    ((method & 0x0f80) << 2) |
    ((cls & 1) << 4) |
    ((cls & 2) << 7)
  );
}

function decodeType(type: number): { method: number; cls: number } {
  return {
    method: (type & 0x000f) | ((type & 0x00e0) >> 1) | ((type & 0x3e00) >> 2),
    cls: ((type & 0x0010) >> 4) | ((type & 0x0100) >> 7),
  };
}

type Attr = { type: number; value: Buffer; offset: number; fullLength: number };

function parseAttributes(message: Buffer): Attr[] {
  const out: Attr[] = [];
  let offset = 20;
  while (offset + 4 <= message.length) {
    const type = message.readUInt16BE(offset);
    const length = message.readUInt16BE(offset + 2);
    const fullLength = 4 + length + ((4 - (length % 4)) % 4);
    out.push({
      type,
      value: message.subarray(offset + 4, offset + 4 + length),
      offset,
      fullLength,
    });
    offset += fullLength;
  }
  return out;
}

function encodeAttr(type: number, value: Buffer): Buffer {
  const padding = (4 - (value.length % 4)) % 4;
  const out = Buffer.alloc(4 + value.length + padding);
  out.writeUInt16BE(type, 0);
  out.writeUInt16BE(value.length, 2);
  value.copy(out, 4);
  return out;
}

function encodeMessage(
  method: number,
  cls: number,
  transactionId: Buffer,
  attrs: Buffer[],
  key?: Buffer,
): Buffer {
  const body = Buffer.concat(attrs);
  const header = Buffer.alloc(20);
  header.writeUInt16BE(encodeType(method, cls), 0);
  header.writeUInt16BE(body.length + (key === undefined ? 0 : 24), 2);
  header.writeUInt32BE(MAGIC, 4);
  transactionId.copy(header, 8);
  if (key === undefined) {
    return Buffer.concat([header, body]);
  }
  const signingLength = body.length + 24;
  header.writeUInt16BE(signingLength, 2);
  const mac = createHmac("sha1", key)
    .update(Buffer.concat([header, body]))
    .digest();
  header.writeUInt16BE(body.length + 24, 2);
  return Buffer.concat([header, body, encodeAttr(ATTR_MESSAGE_INTEGRITY, mac)]);
}

function attrValue(attrs: Attr[], type: number): Buffer | undefined {
  return attrs.find((attr) => attr.type === type)?.value;
}

function errorAttr(code: number, reason: string): Buffer {
  const cls = Math.floor(code / 100);
  const number = code % 100;
  const prefix = Buffer.from([0, 0, cls & 0x07, number & 0xff]);
  return Buffer.concat([prefix, Buffer.from(reason, "utf8")]);
}

function encodeXorAddress(address: string, port: number): Buffer | null {
  const parts = address.split(".").map(Number);
  if (
    parts.length !== 4 ||
    parts.some((part) => !Number.isInteger(part) || part < 0 || part > 255)
  ) {
    return null;
  }
  const value = Buffer.alloc(8);
  value.writeUInt16BE(1, 0);
  value.writeUInt16BE((port ^ (MAGIC >>> 16)) & 0xffff, 2);
  const [a = 0, b = 0, c = 0, d = 0] = parts;
  const ip = ((a << 24) | (b << 16) | (c << 8) | d) >>> 0;
  value.writeUInt32BE((ip ^ MAGIC) >>> 0, 4);
  return value;
}

function decodeXorAddress(
  value: Buffer,
): { address: string; port: number } | null {
  if (value.length < 8 || value.readUInt16BE(0) !== 1) {
    return null;
  }
  const port = value.readUInt16BE(2) ^ (MAGIC >>> 16);
  const ip = (value.readUInt32BE(4) ^ MAGIC) >>> 0;
  const address = [
    ip >>> 24,
    (ip >>> 16) & 255,
    (ip >>> 8) & 255,
    ip & 255,
  ].join(".");
  return { address, port };
}

type Allocation = {
  client: string;
  clientPort: number;
  socket: Socket;
  relayPort: number;
  username: string;
  key: Buffer;
  permissions: Set<string>;
  channels: Map<number, { address: string; port: number }>;
  peerChannels: Map<string, number>;
  timer: ReturnType<typeof setTimeout>;
};

export type LocalTurnServer = {
  port: number;
  stats: () => { allocations: number; relayedPackets: number };
  close: () => Promise<void>;
};

export async function startLocalTurnServer(
  secret: string,
): Promise<LocalTurnServer> {
  const allocations = new Map<string, Allocation>();
  const server = createSocket({ type: "udp4", reuseAddr: true });
  let allocationCount = 0;
  let relayedPackets = 0;

  function clientKey(info: RemoteInfo): string {
    return `${info.address}:${info.port}`;
  }

  // Loopback test only. The edge mints TURN REST credentials using HMAC-SHA1.
  // Browser STUN long-term authentication without PASSWORD-ALGORITHMS uses
  // MD5 for the key (RFC 8489 section 9.2.2) and SHA-1 for MESSAGE-INTEGRITY.
  function expectedKey(username: string): Buffer {
    const credential = createHmac("sha1", secret)
      .update(username)
      .digest("base64");
    return createHash("md5")
      .update(`${username}:${REALM}:${credential}`)
      .digest();
  }

  function verifyIntegrity(
    message: Buffer,
    attrs: Attr[],
    key: Buffer,
  ): boolean {
    const integrity = attrs.find(
      (attr) => attr.type === ATTR_MESSAGE_INTEGRITY,
    );
    if (integrity === undefined || integrity.value.length !== 20) {
      return false;
    }
    const copy = Buffer.from(message.subarray(0, integrity.offset));
    copy.writeUInt16BE(integrity.offset + 24 - 20, 2);
    const expected = createHmac("sha1", key).update(copy).digest();
    return timingSafeEqual(expected, integrity.value);
  }

  function authenticate(
    message: Buffer,
    attrs: Attr[],
  ): { username: string; key: Buffer } | null {
    const username = attrValue(attrs, ATTR_USERNAME)?.toString("utf8");
    const nonce = attrValue(attrs, ATTR_NONCE)?.toString("utf8");
    const realm = attrValue(attrs, ATTR_REALM)?.toString("utf8");
    if (
      username === undefined ||
      nonce !== NONCE ||
      realm !== REALM ||
      username.length === 0 ||
      attrValue(attrs, ATTR_MESSAGE_INTEGRITY) === undefined
    ) {
      return null;
    }
    const key = expectedKey(username);
    return verifyIntegrity(message, attrs, key) ? { username, key } : null;
  }

  function send(buffer: Buffer, info: RemoteInfo): void {
    server.send(buffer, info.port, info.address);
  }

  function sendDataToClient(
    allocation: Allocation,
    peer: RemoteInfo,
    data: Buffer,
  ): void {
    const channel = allocation.peerChannels.get(`${peer.address}:${peer.port}`);
    if (channel !== undefined) {
      const header = Buffer.alloc(4);
      header.writeUInt16BE(channel, 0);
      header.writeUInt16BE(data.length, 2);
      send(Buffer.concat([header, data]), {
        address: allocation.client,
        port: allocation.clientPort,
        family: "IPv4",
        size: 0,
      });
      return;
    }
    const peerAttr = encodeXorAddress(peer.address, peer.port);
    if (peerAttr === null) {
      return;
    }
    const transaction = randomBytes(12);
    const response = encodeMessage(METHOD_DATA, 1, transaction, [
      encodeAttr(ATTR_XOR_PEER_ADDRESS, peerAttr),
      encodeAttr(ATTR_DATA, data),
    ]);
    send(response, {
      address: allocation.client,
      port: allocation.clientPort,
      family: "IPv4",
      size: 0,
    });
  }

  async function allocate(
    message: Buffer,
    info: RemoteInfo,
    auth: { username: string; key: Buffer },
  ): Promise<void> {
    const transaction = message.subarray(8, 20);
    const relay = createSocket({ type: "udp4", reuseAddr: true });
    await new Promise<void>((resolve) => relay.bind(0, "127.0.0.1", resolve));
    const relayPort = relay.address().port;
    const key = clientKey(info);
    const old = allocations.get(key);
    if (old !== undefined) {
      old.socket.close();
      clearTimeout(old.timer);
    }
    const allocation: Allocation = {
      client: info.address,
      clientPort: info.port,
      socket: relay,
      relayPort,
      username: auth.username,
      key: auth.key,
      permissions: new Set(),
      channels: new Map(),
      peerChannels: new Map(),
      timer: setTimeout(() => undefined, 0),
    };
    clearTimeout(allocation.timer);
    allocationCount += 1;
    allocations.set(key, allocation);
    relay.on("message", (data, peer) => {
      if (!allocation.permissions.has(peer.address)) {
        return;
      }
      relayedPackets += 1;
      sendDataToClient(allocation, peer, data);
    });
    const relayAttr = encodeXorAddress("127.0.0.1", relayPort);
    const mappedAttr = encodeXorAddress(info.address, info.port);
    if (relayAttr === null || mappedAttr === null) {
      return;
    }
    const lifetime = Buffer.alloc(4);
    lifetime.writeUInt32BE(600, 0);
    const response = encodeMessage(
      METHOD_ALLOCATE,
      2,
      transaction,
      [
        encodeAttr(ATTR_XOR_RELAYED_ADDRESS, relayAttr),
        encodeAttr(ATTR_XOR_MAPPED_ADDRESS, mappedAttr),
        encodeAttr(ATTR_LIFETIME, lifetime),
      ],
      auth.key,
    );
    send(response, info);
  }

  function handleMessage(message: Buffer, info: RemoteInfo): void {
    if (message.length < 20 || message.readUInt32BE(4) !== MAGIC) {
      // ChannelData from a client (not a STUN message).
      if (message.length >= 4) {
        const channel = message.readUInt16BE(0);
        if (channel >= 0x4000 && channel <= 0x7fff) {
          const allocation = allocations.get(clientKey(info));
          const dataLength = message.readUInt16BE(2);
          if (allocation === undefined) {
            return;
          }
          const peer = allocation.channels.get(channel);
          if (peer === undefined) {
            return;
          }
          relayedPackets += 1;
          allocation.socket.send(
            message.subarray(4, 4 + dataLength),
            peer.port,
            peer.address,
          );
        }
      }
      return;
    }
    const type = decodeType(message.readUInt16BE(0));
    const transaction = message.subarray(8, 20);
    const attrs = parseAttributes(message);
    if (type.cls === 1) {
      if (type.method === METHOD_SEND) {
        const allocation = allocations.get(clientKey(info));
        const peer = decodeXorAddress(
          attrValue(attrs, ATTR_XOR_PEER_ADDRESS) ?? Buffer.alloc(0),
        );
        const data = attrValue(attrs, ATTR_DATA);
        if (
          allocation === undefined ||
          peer === null ||
          data === undefined ||
          !allocation.permissions.has(peer.address)
        ) {
          return;
        }
        relayedPackets += 1;
        allocation.socket.send(data, peer.port, peer.address);
      }
      return;
    }
    const auth = authenticate(message, attrs);
    if (auth === null) {
      const response = encodeMessage(type.method, 3, transaction, [
        encodeAttr(ATTR_ERROR_CODE, errorAttr(401, "Unauthorized")),
        encodeAttr(ATTR_REALM, Buffer.from(REALM, "utf8")),
        encodeAttr(ATTR_NONCE, Buffer.from(NONCE, "utf8")),
      ]);
      send(response, info);
      return;
    }
    const key = clientKey(info);
    if (type.method === METHOD_ALLOCATE) {
      void allocate(message, info, auth);
      return;
    }
    const allocation = allocations.get(key);
    if (allocation === undefined) {
      return;
    }
    if (
      type.method === METHOD_CREATE_PERMISSION ||
      type.method === METHOD_CHANNEL_BIND ||
      type.method === METHOD_REFRESH
    ) {
      if (type.method === METHOD_CREATE_PERMISSION) {
        for (const attr of attrs) {
          if (attr.type !== ATTR_XOR_PEER_ADDRESS) {
            continue;
          }
          const peer = decodeXorAddress(attr.value);
          if (peer !== null) {
            allocation.permissions.add(peer.address);
          }
        }
      }
      if (type.method === METHOD_CHANNEL_BIND) {
        const channelValue = attrValue(attrs, ATTR_CHANNEL_NUMBER);
        const peer = decodeXorAddress(
          attrValue(attrs, ATTR_XOR_PEER_ADDRESS) ?? Buffer.alloc(0),
        );
        if (
          channelValue !== undefined &&
          channelValue.length >= 2 &&
          peer !== null
        ) {
          const channel = channelValue.readUInt16BE(0);
          allocation.channels.set(channel, peer);
          allocation.peerChannels.set(`${peer.address}:${peer.port}`, channel);
          allocation.permissions.add(peer.address);
        }
      }
      const responseAttrs: Buffer[] = [];
      if (type.method === METHOD_REFRESH) {
        const lifetime = Buffer.alloc(4);
        lifetime.writeUInt32BE(600, 0);
        responseAttrs.push(encodeAttr(ATTR_LIFETIME, lifetime));
      }
      send(
        encodeMessage(type.method, 2, transaction, responseAttrs, auth.key),
        info,
      );
    }
  }

  server.on("message", (message, info) => {
    handleMessage(message, info);
  });
  await new Promise<void>((resolve) => server.bind(0, "127.0.0.1", resolve));
  return {
    port: server.address().port,
    stats: () => ({ allocations: allocationCount, relayedPackets }),
    close: async () => {
      for (const allocation of allocations.values()) {
        clearTimeout(allocation.timer);
        allocation.socket.close();
      }
      allocations.clear();
      await new Promise<void>((resolve) => server.close(() => resolve()));
    },
  };
}
