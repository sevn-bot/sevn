import CryptoKit
import Foundation
import SevnLink

/// Handshake byte layouts shared by the direct WS and DTLS-bound transports.
public enum HandshakeVectorLayout {
    public static func sha256(_ data: Data) -> Data {
        Data(SHA256.hash(data: data))
    }

    public static func challengeMessage(nonce: Data, origin: String) -> Data {
        Data("sevn-v1|chal|ws|".utf8)
            + nonce
            + Data(SHA256.hash(data: Data(origin.utf8)))
    }

    public static func authMessage(nonce: Data, origin: String, hostFingerprint: String) -> Data {
        Data("sevn-v1|auth|ws|".utf8)
            + nonce
            + Data(SHA256.hash(data: Data(origin.utf8)))
            + Data(hostFingerprint.utf8)
    }

    public static func dtlsChallengeMessage(
        nonce: Data,
        clientFingerprint: String,
        hostFingerprint: String
    ) -> Data {
        Data("sevn-v1|chal|".utf8)
            + nonce
            + Data(clientFingerprint.lowercased().utf8)
            + Data(hostFingerprint.lowercased().utf8)
    }

    public static func dtlsAuthMessage(
        nonce: Data,
        hostFingerprint: String,
        clientFingerprint: String
    ) -> Data {
        Data("sevn-v1|auth|".utf8)
            + nonce
            + Data(hostFingerprint.lowercased().utf8)
            + Data(clientFingerprint.lowercased().utf8)
    }

    /// `host_pubkey_fp`: base64url-nopad of the first 16 bytes of SHA-256(pubkey).
    public static func fingerprint(publicKey: Data) -> String {
        Base64URL.encode(Data(SHA256.hash(data: publicKey).prefix(16)))
    }

    /// Lowercase hex SHA-256 of a DER certificate (DTLS fingerprint).
    public static func dtlsFingerprint(certificate: Data) -> String {
        SHA256.hash(data: certificate).map { String(format: "%02x", $0) }.joined()
    }

    /// `host_` plus 26 lowercase base32 characters of SHA-256(pubkey).
    public static func hostID(publicKey: Data) -> String {
        let digest = [UInt8](SHA256.hash(data: publicKey))
        let alphabet = Array("abcdefghijklmnopqrstuvwxyz234567".utf8)
        var encoded = ""
        var buffer: UInt32 = 0
        var bits = 0
        for byte in digest {
            buffer = (buffer << 8) | UInt32(byte)
            bits += 8
            while bits >= 5 {
                bits -= 5
                encoded.append(Character(UnicodeScalar(alphabet[Int((buffer >> UInt32(bits)) & 31)])))
            }
        }
        if bits > 0 {
            encoded.append(Character(UnicodeScalar(alphabet[Int((buffer << UInt32(5 - bits)) & 31)])))
        }
        return "host_" + String(encoded.prefix(26))
    }

    public static func peerHelloMessage(
        hostID: String,
        deviceID: String,
        ts: Int,
        nonce: String
    ) -> Data {
        Data("sevn-v1|peer|\(hostID)\(deviceID)\(ts)|\(nonce)".utf8)
    }

    public static func presenceMessage(
        hostID: String,
        deviceID: String,
        ts: Int,
        nonce: String
    ) -> Data {
        Data("sevn-v1|presence|\(hostID)\(deviceID)\(ts)|\(nonce)".utf8)
    }
}

/// The 0068 `HandshakeSigner` backed by the per-host Keychain Ed25519 key and the pinned host key.
public final class KeychainHandshakeSigner: HandshakeSigner, @unchecked Sendable {
    public let hostPublicKey: Data
    public let devicePublicKey: Data
    private let signingKey: DeviceSigningKey

    public init(signingKey: DeviceSigningKey, hostPublicKey: Data) throws {
        guard hostPublicKey.count == 32 else {
            throw DeviceIdentityError.invalidKey
        }
        self.signingKey = signingKey
        self.hostPublicKey = hostPublicKey
        self.devicePublicKey = signingKey.rawPublicKey
    }

    public convenience init(
        hostID: String,
        hostPublicKey: Data,
        keyStore: DeviceKeyStore = DeviceKeyStore()
    ) throws {
        let signing = try keyStore.signingKey(for: hostID)
        try self.init(signingKey: signing, hostPublicKey: hostPublicKey)
    }

    public func sign(payload: Data) -> Data {
        (try? signingKey.sign(payload)) ?? Data()
    }

    public func verifyHost(payload: Data, sig: Data) -> Bool {
        guard sig.count == 64,
              let key = try? Curve25519.Signing.PublicKey(rawRepresentation: hostPublicKey) else {
            return false
        }
        return key.isValidSignature(sig, for: payload)
    }
}
