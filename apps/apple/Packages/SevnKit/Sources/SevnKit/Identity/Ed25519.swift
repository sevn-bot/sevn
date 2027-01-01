import CryptoKit
import Foundation

/// Deterministic RFC 8032 Ed25519 signing (CryptoKit's Ed25519 signatures are randomized,
/// but the handshake vectors and cross-platform parity require deterministic signatures).
enum DeterministicEd25519 {
    private static let mask51: UInt64 = (1 << 51) - 1
    private static let mask128 = UInt128(mask51)
    private static let pLimbs: [UInt64] = [
        (1 << 51) - 19, mask51, mask51, mask51, mask51,
    ]

    private struct FieldElement {
        var l: [UInt64]

        init(_ limbs: [UInt64]) { self.l = limbs }
        init(_ value: UInt64) { self.l = [value, 0, 0, 0, 0] }
        static let zero = FieldElement([0, 0, 0, 0, 0])
        static let one = FieldElement([1, 0, 0, 0, 0])
        static let d = FieldElement([
            929955233495203, 466365720129213, 1662059464998953,
            2033849074728123, 1442794654840575,
        ])
        static let twoD = FieldElement([
            1859910466990425, 932731440258426, 1072319116312658,
            1815898335770999, 633789495995903,
        ])

        static func less(_ a: [UInt64], _ b: [UInt64]) -> Bool {
            for index in (0..<5).reversed() where a[index] != b[index] {
                return a[index] < b[index]
            }
            return false
        }

        static func subtract(_ a: [UInt64], _ b: [UInt64]) -> [UInt64] {
            var out = [UInt64](repeating: 0, count: 5)
            var borrow: UInt64 = 0
            for index in 0..<5 {
                let sub = b[index] + borrow
                if a[index] >= sub {
                    out[index] = a[index] - sub
                    borrow = 0
                } else {
                    out[index] = a[index] &+ (1 << 51) &- sub
                    borrow = 1
                }
            }
            return out
        }

        func normalized() -> FieldElement {
            var out = l
            for _ in 0..<3 {
                var carry: UInt64 = 0
                for index in 0..<5 {
                    let value = out[index] + carry
                    out[index] = value & mask51
                    carry = value >> 51
                }
                if carry == 0 { break }
                out[0] += carry &* 19
            }
            return FieldElement(out)
        }

        func canonical() -> [UInt64] {
            let value = normalized().l
            if FieldElement.less(value, pLimbs) { return value }
            return FieldElement.subtract(value, pLimbs)
        }

        func add(_ other: FieldElement) -> FieldElement {
            var out = [UInt64](repeating: 0, count: 5)
            for index in 0..<5 { out[index] = l[index] + other.l[index] }
            return FieldElement(out).normalized()
        }

        func sub(_ other: FieldElement) -> FieldElement {
            var out = [UInt64](repeating: 0, count: 5)
            for index in 0..<5 {
                out[index] = l[index] + 2 * pLimbs[index] - other.l[index]
            }
            return FieldElement(out).normalized()
        }

        func mul(_ other: FieldElement) -> FieldElement {
            let a0 = UInt128(l[0]), a1 = UInt128(l[1]), a2 = UInt128(l[2])
            let a3 = UInt128(l[3]), a4 = UInt128(l[4])
            let b0 = UInt128(other.l[0]), b1 = UInt128(other.l[1])
            let b2 = UInt128(other.l[2]), b3 = UInt128(other.l[3])
            let b4 = UInt128(other.l[4])
            let p0 = a0 * b0 + 19 * (a1 * b4 + a2 * b3 + a3 * b2 + a4 * b1)
            let p1 = a0 * b1 + a1 * b0 + 19 * (a2 * b4 + a3 * b3 + a4 * b2)
            let p2 = a0 * b2 + a1 * b1 + a2 * b0 + 19 * (a3 * b4 + a4 * b3)
            let p3 = a0 * b3 + a1 * b2 + a2 * b1 + a3 * b0 + 19 * (a4 * b4)
            let p4 = a0 * b4 + a1 * b3 + a2 * b2 + a3 * b1 + a4 * b0
            var carry = p0 >> 51
            let r0 = UInt64(p0 & mask128)
            let q1 = p1 + carry
            carry = q1 >> 51
            let r1 = UInt64(q1 & mask128)
            let q2 = p2 + carry
            carry = q2 >> 51
            let r2 = UInt64(q2 & mask128)
            let q3 = p3 + carry
            carry = q3 >> 51
            let r3 = UInt64(q3 & mask128)
            let q4 = p4 + carry
            let topCarry = UInt64(q4 >> 51)
            let r4 = UInt64(q4 & mask128)
            var out0 = r0 + topCarry &* 19
            let c0 = out0 >> 51
            out0 &= mask51
            let out1 = r1 + c0
            let c1 = out1 >> 51
            let out2 = r2 + c1
            let c2 = out2 >> 51
            let out3 = r3 + c2
            let c3 = out3 >> 51
            let out4 = r4 + c3
            return FieldElement([out0, out1 & mask51, out2 & mask51, out3 & mask51, out4 & mask51])
        }

        func square() -> FieldElement { mul(self) }

        private static let pMinus2: [UInt64] = [
            0xffff_ffff_ffff_ffeb, 0xffff_ffff_ffff_ffff,
            0xffff_ffff_ffff_ffff, 0x7fff_ffff_ffff_ffff,
        ]

        func invert() -> FieldElement {
            var result = FieldElement.one
            var base = self
            for bit in 0..<256 {
                if ((FieldElement.pMinus2[bit / 64] >> UInt64(bit % 64)) & 1) == 1 {
                    result = result.mul(base)
                }
                base = base.square()
            }
            return result
        }

        var isOdd: Bool { (canonical()[0] & 1) == 1 }

        func toBytes() -> [UInt8] {
            let limbs = canonical()
            var bytes = [UInt8](repeating: 0, count: 32)
            for index in 0..<5 {
                let bit = index * 51
                let limb = limbs[index]
                for offset in 0..<51 where (limb >> UInt64(offset)) & 1 == 1 {
                    let position = bit + offset
                    bytes[position / 8] |= UInt8(1 << (position % 8))
                }
            }
            return bytes
        }
    }

    private struct Point {
        let x: FieldElement
        let y: FieldElement
        let z: FieldElement
        let t: FieldElement

        static let identity = Point(x: .zero, y: .one, z: .one, t: .zero)
        static let base = Point(
            x: FieldElement([
                1738742601995546, 1146398526822698, 2070867633025821,
                562264141797630, 587772402128613,
            ]),
            y: FieldElement([
                1801439850948184, 1351079888211148, 450359962737049,
                900719925474099, 1801439850948198,
            ]),
            z: .one,
            t: FieldElement([
                1841354044333475, 16398895984059, 755974180946558,
                900171276175154, 1821297809914039,
            ])
        )

        func doubled() -> Point {
            let a = x.square()
            let b = y.square()
            let c = z.square().add(z.square())
            let h = a.add(b)
            let xy = x.add(y)
            let e = h.sub(xy.square())
            let g = a.sub(b)
            let f = c.add(g)
            return Point(x: e.mul(f), y: g.mul(h), z: f.mul(g), t: e.mul(h))
        }

        func adding(_ other: Point) -> Point {
            let y1MinusX1 = y.sub(x)
            let y2MinusX2 = other.y.sub(other.x)
            let a = y1MinusX1.mul(y2MinusX2)
            let b = y.add(x).mul(other.y.add(other.x))
            let c = t.mul(FieldElement.twoD).mul(other.t)
            let d = z.mul(other.z).add(z.mul(other.z))
            let e = b.sub(a)
            let f = d.sub(c)
            let g = d.add(c)
            let h = b.add(a)
            return Point(x: e.mul(f), y: g.mul(h), z: f.mul(g), t: e.mul(h))
        }
    }

    private static func scalarMult(_ scalar: [UInt8], _ base: Point) -> Point {
        var result = Point.identity
        for bit in stride(from: 255, through: 0, by: -1) {
            result = result.doubled()
            if ((scalar[bit / 8] >> UInt8(bit % 8)) & 1) == 1 {
                result = result.adding(base)
            }
        }
        return result
    }

    private static func encode(_ point: Point) -> [UInt8] {
        let zInverse = point.z.invert()
        let x = point.x.mul(zInverse)
        let y = point.y.mul(zInverse)
        var bytes = y.toBytes()
        if x.isOdd { bytes[31] |= 0x80 }
        return bytes
    }

    // MARK: - Scalar arithmetic modulo L

    private static let l5: [UInt64] = [
        0x5812_631a_5cf5_d3ed, 0x14de_f9de_a2f7_9cd6,
        0x0000_0000_0000_0000, 0x1000_0000_0000_0000,
        0x0000_0000_0000_0000,
    ]

    private static func subtractL(_ limbs: inout [UInt64]) {
        var borrow: UInt64 = 0
        var out = [UInt64](repeating: 0, count: 5)
        for index in 0..<5 {
            let sub = l5[index] + borrow
            if limbs[index] >= sub {
                out[index] = limbs[index] - sub
                borrow = 0
            } else {
                // Wrapping subtraction adds the 2^64 base for the borrow.
                out[index] = limbs[index] &- sub
                borrow = 1
            }
        }
        limbs = out
    }

    private static func isLessThanL(_ limbs: [UInt64]) -> Bool {
        for index in (0..<5).reversed() where limbs[index] != l5[index] {
            return limbs[index] < l5[index]
        }
        return true
    }

    private static func reduceBytes(_ bytes: [UInt8]) -> [UInt64] {
        var limbs = [UInt64](repeating: 0, count: 5)
        for byte in bytes.reversed() {
            var carry: UInt64 = 0
            for index in 0..<5 {
                let next = limbs[index] >> 56
                limbs[index] = (limbs[index] << 8) | carry
                carry = next
            }
            limbs[0] |= UInt64(byte)
            while !isLessThanL(limbs) {
                subtractL(&limbs)
            }
        }
        return Array(limbs[0..<4])
    }

    private static func multiplyModL(_ a: [UInt64], _ b: [UInt64]) -> [UInt64] {
        var product = [UInt64](repeating: 0, count: 8)
        for i in 0..<4 {
            var carry: UInt128 = 0
            for j in 0..<4 {
                let total = UInt128(product[i + j]) + UInt128(a[i]) * UInt128(b[j]) + carry
                product[i + j] = UInt64(truncatingIfNeeded: total)
                carry = total >> 64
            }
            var k = i + 4
            while carry != 0 && k < 8 {
                let total = UInt128(product[k]) + carry
                product[k] = UInt64(truncatingIfNeeded: total)
                carry = total >> 64
                k += 1
            }
        }
        var bytes = [UInt8](repeating: 0, count: 64)
        for index in 0..<8 {
            for offset in 0..<8 {
                bytes[index * 8 + offset] = UInt8(truncatingIfNeeded: product[index] >> UInt64(offset * 8))
            }
        }
        return reduceBytes(bytes)
    }

    private static func addModL(_ a: [UInt64], _ b: [UInt64]) -> [UInt64] {
        var limbs = [UInt64](repeating: 0, count: 5)
        var carry: UInt64 = 0
        for index in 0..<4 {
            let total = UInt128(a[index]) + UInt128(b[index]) + UInt128(carry)
            limbs[index] = UInt64(truncatingIfNeeded: total)
            carry = UInt64(total >> 64)
        }
        limbs[4] = carry
        while !isLessThanL(limbs) {
            subtractL(&limbs)
        }
        return Array(limbs[0..<4])
    }

    private static func scalarBytes(_ limbs: [UInt64]) -> [UInt8] {
        var bytes = [UInt8](repeating: 0, count: 32)
        for index in 0..<4 {
            for offset in 0..<8 {
                bytes[index * 8 + offset] = UInt8(truncatingIfNeeded: limbs[index] >> UInt64(offset * 8))
            }
        }
        return bytes
    }

    private static func clamp(_ hash: [UInt8]) -> [UInt8] {
        var scalar = Array(hash[0..<32])
        scalar[0] &= 248
        scalar[31] &= 63
        scalar[31] |= 64
        return scalar
    }

    static func publicKey(seed: Data) -> Data {
        let digest = Array(SHA512.hash(data: seed))
        let scalar = clamp(digest)
        return Data(encode(scalarMult(scalar, Point.base)))
    }

    static func sign(seed: Data, message: Data) -> Data? {
        guard seed.count == 32 else { return nil }
        let digest = Array(SHA512.hash(data: seed))
        let scalar = clamp(digest)
        let prefix = Array(digest[32..<64])
        let publicKey = Array(encode(scalarMult(scalar, Point.base)))
        let r = reduceBytes(Array(SHA512.hash(data: Data(prefix) + message)))
        let rBytes = scalarBytes(r)
        let encodedR = Array(encode(scalarMult(rBytes, Point.base)))
        let k = reduceBytes(
            Array(SHA512.hash(data: Data(encodedR) + Data(publicKey) + message))
        )
        let scalarMod = reduceBytes(scalar)
        let s = addModL(r, multiplyModL(k, scalarMod))
        return Data(encodedR + scalarBytes(s))
    }
}
