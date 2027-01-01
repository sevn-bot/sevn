import Foundation

/// Strict base64url without padding, matching the protocol and edge pairing vectors.
public enum Base64URL {
    private static let alphabet = Set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")

    public static func encode(_ data: Data) -> String {
        data.base64EncodedString()
            .replacingOccurrences(of: "+", with: "-")
            .replacingOccurrences(of: "/", with: "_")
            .replacingOccurrences(of: "=", with: "")
    }

    public static func decode(_ text: String) throws -> Data {
        guard !text.isEmpty, text.allSatisfy({ alphabet.contains($0) }) else {
            throw DeviceIdentityError.invalidEncoding
        }
        guard text.count % 4 != 1 else {
            throw DeviceIdentityError.invalidEncoding
        }
        let padded = text
            .replacingOccurrences(of: "-", with: "+")
            .replacingOccurrences(of: "_", with: "/")
            + String(repeating: "=", count: (4 - text.count % 4) % 4)
        guard let data = Data(base64Encoded: padded) else {
            throw DeviceIdentityError.invalidEncoding
        }
        // Reject non-canonical trailing bits.
        guard encode(data) == text else {
            throw DeviceIdentityError.invalidEncoding
        }
        return data
    }
}
