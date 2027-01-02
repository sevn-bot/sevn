import CryptoKit
import Foundation

/// XSalsa20-Poly1305 `crypto_box_open` (NaCl secretbox) for sealed push envelopes v1.
/// CryptoKit provides X25519; the Salsa20/Poly1305 stream is implemented here so the
/// Notification Service Extension can open host envelopes without another dependency.
enum NaclSecretBox {
    private static let mask26: UInt64 = 0x3ff_ffff

    static func open(
        ciphertextAndTag: Data,
        nonce: Data,
        sharedSecret: Data
    ) -> Data? {
        guard nonce.count == 24, sharedSecret.count == 32 else { return nil }
        guard ciphertextAndTag.count >= 16 else { return nil }
        let tag = Array(ciphertextAndTag.prefix(16))
        let ciphertext = Array(ciphertextAndTag.suffix(ciphertextAndTag.count - 16))
        // crypto_box_beforenm: HSalsa20(x25519(sk, pk), zero16) is the secretbox key.
        let boxKey = hsalsa20(
            key: Array(sharedSecret),
            input: [UInt8](repeating: 0, count: 16)
        )
        let nonceBytes = Array(nonce)
        let subkey = hsalsa20(key: boxKey, input: Array(nonceBytes[0..<16]))
        let nonce8 = Array(nonceBytes[16..<24])
        let firstBlock = salsa20Block(key: subkey, nonce8: nonce8, counter: 0)
        let polyKey = Array(firstBlock[0..<32])
        var plaintext = [UInt8](repeating: 0, count: ciphertext.count)
        var counter: UInt64 = 0
        var block = firstBlock
        var offset = 32
        for index in ciphertext.indices {
            if offset == 64 {
                counter &+= 1
                block = salsa20Block(key: subkey, nonce8: nonce8, counter: counter)
                offset = 0
            }
            plaintext[index] = ciphertext[index] ^ block[offset]
            offset += 1
        }
        let computed = poly1305(key: polyKey, message: ciphertext)
        guard constantTimeEqual(computed, tag) else { return nil }
        return Data(plaintext)
    }

    private static func constantTimeEqual(_ left: [UInt8], _ right: [UInt8]) -> Bool {
        guard left.count == right.count else { return false }
        var difference: UInt8 = 0
        for index in left.indices {
            difference |= left[index] ^ right[index]
        }
        return difference == 0
    }

    // MARK: - Salsa20 / HSalsa20

    private static func load32LE(_ bytes: [UInt8], _ offset: Int) -> UInt32 {
        UInt32(bytes[offset])
            | (UInt32(bytes[offset + 1]) << 8)
            | (UInt32(bytes[offset + 2]) << 16)
            | (UInt32(bytes[offset + 3]) << 24)
    }

    private static func rotateLeft(_ value: UInt32, _ shift: UInt32) -> UInt32 {
        (value << shift) | (value >> (32 - shift))
    }

    private static func quarterRound(
        _ a: inout UInt32,
        _ b: inout UInt32,
        _ c: inout UInt32,
        _ d: inout UInt32
    ) {
        b ^= rotateLeft(a &+ d, 7)
        c ^= rotateLeft(b &+ a, 9)
        d ^= rotateLeft(c &+ b, 13)
        a ^= rotateLeft(d &+ c, 18)
    }

    private static func quarterRound(
        _ state: inout [UInt32],
        _ i0: Int,
        _ i1: Int,
        _ i2: Int,
        _ i3: Int
    ) {
        var a = state[i0]
        var b = state[i1]
        var c = state[i2]
        var d = state[i3]
        quarterRound(&a, &b, &c, &d)
        state[i0] = a
        state[i1] = b
        state[i2] = c
        state[i3] = d
    }

    private static func rounds(_ state: inout [UInt32]) {
        for _ in 0..<10 {
            quarterRound(&state, 0, 4, 8, 12)
            quarterRound(&state, 5, 9, 13, 1)
            quarterRound(&state, 10, 14, 2, 6)
            quarterRound(&state, 15, 3, 7, 11)
            quarterRound(&state, 0, 1, 2, 3)
            quarterRound(&state, 5, 6, 7, 4)
            quarterRound(&state, 10, 11, 8, 9)
            quarterRound(&state, 15, 12, 13, 14)
        }
    }

    private static let constants: [UInt32] = [0x6170_7865, 0x3320_646e, 0x7962_2d32, 0x6b20_6574]

    private static func initialKeyState(_ key: [UInt8]) -> [UInt32] {
        let k0 = load32LE(key, 0)
        let k1 = load32LE(key, 4)
        let k2 = load32LE(key, 8)
        let k3 = load32LE(key, 12)
        let k4 = load32LE(key, 16)
        let k5 = load32LE(key, 20)
        let k6 = load32LE(key, 24)
        let k7 = load32LE(key, 28)
        return [
            constants[0], k0, k1, k2,
            k3, constants[1], 0, 0,
            0, 0, constants[2], k4,
            k5, k6, k7, constants[3],
        ]
    }

    private static func hsalsa20(key: [UInt8], input: [UInt8]) -> [UInt8] {
        var state = initialKeyState(key)
        state[6] = load32LE(input, 0)
        state[7] = load32LE(input, 4)
        state[8] = load32LE(input, 8)
        state[9] = load32LE(input, 12)
        rounds(&state)
        let words = [state[0], state[5], state[10], state[15], state[6], state[7], state[8], state[9]]
        var out: [UInt8] = []
        out.reserveCapacity(32)
        for word in words {
            out.append(UInt8(truncatingIfNeeded: word))
            out.append(UInt8(truncatingIfNeeded: word >> 8))
            out.append(UInt8(truncatingIfNeeded: word >> 16))
            out.append(UInt8(truncatingIfNeeded: word >> 24))
        }
        return out
    }

    private static func salsa20Block(
        key: [UInt8],
        nonce8: [UInt8],
        counter: UInt64
    ) -> [UInt8] {
        var state = initialKeyState(key)
        state[6] = load32LE(nonce8, 0)
        state[7] = load32LE(nonce8, 4)
        state[8] = UInt32(truncatingIfNeeded: counter)
        state[9] = UInt32(truncatingIfNeeded: counter >> 32)
        var working = state
        rounds(&working)
        var out: [UInt8] = []
        out.reserveCapacity(64)
        for index in 0..<16 {
            let word = working[index] &+ state[index]
            out.append(UInt8(truncatingIfNeeded: word))
            out.append(UInt8(truncatingIfNeeded: word >> 8))
            out.append(UInt8(truncatingIfNeeded: word >> 16))
            out.append(UInt8(truncatingIfNeeded: word >> 24))
        }
        return out
    }

    // MARK: - Poly1305

    private static func poly1305(key: [UInt8], message: [UInt8]) -> [UInt8] {
        let r0 = UInt64(load32LE(key, 0) & 0x03ff_ffff)
        let r1 = UInt64((load32LE(key, 3) >> 2) & 0x03ff_ff03)
        let r2 = UInt64((load32LE(key, 6) >> 4) & 0x03ff_c0ff)
        let r3 = UInt64((load32LE(key, 9) >> 6) & 0x03f0_3fff)
        let r4 = UInt64((load32LE(key, 12) >> 8) & 0x000f_ffff)
        let s1 = r1 * 5
        let s2 = r2 * 5
        let s3 = r3 * 5
        let s4 = r4 * 5
        var h0: UInt64 = 0
        var h1: UInt64 = 0
        var h2: UInt64 = 0
        var h3: UInt64 = 0
        var h4: UInt64 = 0

        func absorb(_ block: [UInt8], full: Bool) {
            let word0 = load32LE(block, 0)
            let word1 = load32LE(block, 3)
            let word2 = load32LE(block, 6)
            let word3 = load32LE(block, 9)
            let word4 = load32LE(block, 12)
            h0 += UInt64(word0 & 0x03ff_ffff)
            h1 += UInt64((word1 >> 2) & 0x03ff_ffff)
            h2 += UInt64((word2 >> 4) & 0x03ff_ffff)
            h3 += UInt64((word3 >> 6) & 0x03ff_ffff)
            if full {
                h4 += UInt64((word4 >> 8) | (1 << 24))
            } else {
                h4 += UInt64(word4 >> 8)
            }
            let d0 = h0 * r0 + h1 * s4 + h2 * s3 + h3 * s2 + h4 * s1
            let d1 = h0 * r1 + h1 * r0 + h2 * s4 + h3 * s3 + h4 * s2
            let d2 = h0 * r2 + h1 * r1 + h2 * r0 + h3 * s4 + h4 * s3
            let d3 = h0 * r3 + h1 * r2 + h2 * r1 + h3 * r0 + h4 * s4
            let d4 = h0 * r4 + h1 * r3 + h2 * r2 + h3 * r1 + h4 * r0
            var carry = d0 >> 26
            h0 = d0 & mask26
            let e1 = d1 + carry
            carry = e1 >> 26
            h1 = e1 & mask26
            let e2 = d2 + carry
            carry = e2 >> 26
            h2 = e2 & mask26
            let e3 = d3 + carry
            carry = e3 >> 26
            h3 = e3 & mask26
            let e4 = d4 + carry
            carry = e4 >> 26
            h4 = e4 & mask26
            h0 += carry * 5
            carry = h0 >> 26
            h0 &= mask26
            h1 += carry
        }

        var offset = 0
        while message.count - offset >= 16 {
            absorb(Array(message[offset..<(offset + 16)]), full: true)
            offset += 16
        }
        let leftover = message.count - offset
        if leftover > 0 {
            var block = [UInt8](repeating: 0, count: 16)
            for index in 0..<leftover {
                block[index] = message[offset + index]
            }
            block[leftover] = 1
            absorb(block, full: false)
        }

        // Final carry chain.
        var carry = h1 >> 26
        h1 &= mask26
        h2 += carry
        carry = h2 >> 26
        h2 &= mask26
        h3 += carry
        carry = h3 >> 26
        h3 &= mask26
        h4 += carry
        carry = h4 >> 26
        h4 &= mask26
        h0 += carry * 5
        carry = h0 >> 26
        h0 &= mask26
        h1 += carry

        // Reduce modulo 2^130 - 5: select h + 5 - 2^130 when h >= p.
        var g0 = h0 + 5
        var c = g0 >> 26
        g0 &= mask26
        var g1 = h1 + c
        c = g1 >> 26
        g1 &= mask26
        var g2 = h2 + c
        c = g2 >> 26
        g2 &= mask26
        var g3 = h3 + c
        c = g3 >> 26
        g3 &= mask26
        var g4 = h4 + c
        let overflow = g4 >> 26
        g4 &= mask26
        if overflow == 1 {
            h0 = g0
            h1 = g1
            h2 = g2
            h3 = g3
            h4 = g4
        }
        let word0 = UInt32(truncatingIfNeeded: h0 | (h1 << 26))
        let word1 = UInt32(truncatingIfNeeded: (h1 >> 6) | (h2 << 20))
        let word2 = UInt32(truncatingIfNeeded: (h2 >> 12) | (h3 << 14))
        let word3 = UInt32(truncatingIfNeeded: (h3 >> 18) | (h4 << 8))
        let pad0 = UInt64(load32LE(key, 16))
        let pad1 = UInt64(load32LE(key, 20))
        let pad2 = UInt64(load32LE(key, 24))
        let pad3 = UInt64(load32LE(key, 28))
        let sum0 = UInt64(word0) + pad0
        let sum1 = UInt64(word1) + pad1 + (sum0 >> 32)
        let sum2 = UInt64(word2) + pad2 + (sum1 >> 32)
        let sum3 = UInt64(word3) + pad3 + (sum2 >> 32)
        let words = [UInt32(truncatingIfNeeded: sum0), UInt32(truncatingIfNeeded: sum1), UInt32(truncatingIfNeeded: sum2), UInt32(truncatingIfNeeded: sum3)]
        var out: [UInt8] = []
        out.reserveCapacity(16)
        for word in words {
            out.append(UInt8(truncatingIfNeeded: word))
            out.append(UInt8(truncatingIfNeeded: word >> 8))
            out.append(UInt8(truncatingIfNeeded: word >> 16))
            out.append(UInt8(truncatingIfNeeded: word >> 24))
        }
        return out
    }
}
