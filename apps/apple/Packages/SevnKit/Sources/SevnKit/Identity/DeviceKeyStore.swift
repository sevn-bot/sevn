import CryptoKit
import Foundation
import Security

public enum DeviceIdentityError: Error, Equatable, Sendable, LocalizedError {
    case invalidKey
    case invalidEncoding
    case keychain(OSStatus)
    case invalidLink
    case invalidPairing
    case pairingFailed(String)
    case hostIdentityChanged
    case missingKey

    public var errorDescription: String? {
        switch self {
        case .invalidKey: return "the device key is invalid"
        case .invalidEncoding: return "invalid base64url"
        case .keychain(let status): return "Keychain returned status \(status)"
        case .invalidLink: return "not a sevn pairing link"
        case .invalidPairing: return "the host's pairing reply could not be verified"
        case .pairingFailed(let reason): return "pairing failed: \(reason)"
        case .hostIdentityChanged: return "the host's identity changed; forget it before pairing again"
        case .missingKey: return "the device key is missing"
        }
    }
}

/// One Ed25519 signing key for a host (plan 0090 D1).
public struct DeviceSigningKey: @unchecked Sendable {
    private let material: Curve25519.Signing.PrivateKey

    public init() {
        material = Curve25519.Signing.PrivateKey()
    }

    public init(rawRepresentation: Data) throws {
        guard rawRepresentation.count == 32 else {
            throw DeviceIdentityError.invalidKey
        }
        do {
            material = try Curve25519.Signing.PrivateKey(rawRepresentation: rawRepresentation)
        } catch {
            throw DeviceIdentityError.invalidKey
        }
    }

    public var rawRepresentation: Data { material.rawRepresentation }
    public var rawPublicKey: Data { material.publicKey.rawRepresentation }
    public var publicKeyBase64URL: String { Base64URL.encode(rawPublicKey) }

    public func sign(_ payload: Data) throws -> Data {
        guard let signature = DeterministicEd25519.sign(
            seed: rawRepresentation,
            message: payload
        ) else {
            throw DeviceIdentityError.invalidKey
        }
        return signature
    }
}

/// An X25519 key-agreement key kept separate from the Ed25519 signing key (D1).
public struct DevicePushKey: @unchecked Sendable {
    private let material: Curve25519.KeyAgreement.PrivateKey

    public init() {
        material = Curve25519.KeyAgreement.PrivateKey()
    }

    public init(rawRepresentation: Data) throws {
        guard rawRepresentation.count == 32 else {
            throw DeviceIdentityError.invalidKey
        }
        do {
            material = try Curve25519.KeyAgreement.PrivateKey(rawRepresentation: rawRepresentation)
        } catch {
            throw DeviceIdentityError.invalidKey
        }
    }

    public var rawRepresentation: Data { material.rawRepresentation }
    public var rawPublicKey: Data { material.publicKey.rawRepresentation }
    public var publicKeyBase64URL: String { Base64URL.encode(rawPublicKey) }
}

/// Per-host device keys in the Keychain, protected after first unlock and never synced (D1, D9).
public final class DeviceKeyStore: @unchecked Sendable {
    public let service: String
    public let accessGroup: String?

    private static let signingPrefix = "ed25519."
    private static let pushPrefix = "x25519."

    public static var defaultAccessGroup: String? {
        guard let raw = Bundle.main.object(forInfoDictionaryKey: "SevnKeychainAccessGroup") as? String else {
            return nil
        }
        let cleaned = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        return cleaned.isEmpty ? nil : cleaned
    }

    public init(
        service: String = "bot.sevn.identity",
        accessGroup: String? = DeviceKeyStore.defaultAccessGroup
    ) {
        self.service = service
        self.accessGroup = accessGroup
    }

    // MARK: - Key lifecycle

    public func signingKey(for hostID: String) throws -> DeviceSigningKey {
        if let existing = try loadSigningKey(for: hostID) { return existing }
        let created = DeviceSigningKey()
        try saveData(created.rawRepresentation, account: Self.signingPrefix + hostID)
        return created
    }

    public func pushKey(for hostID: String) throws -> DevicePushKey {
        if let existing = try loadPushKey(for: hostID) { return existing }
        let created = DevicePushKey()
        try saveData(created.rawRepresentation, account: Self.pushPrefix + hostID)
        return created
    }

    public func loadSigningKey(for hostID: String) throws -> DeviceSigningKey? {
        guard let raw = readData(account: Self.signingPrefix + hostID) else { return nil }
        return try DeviceSigningKey(rawRepresentation: raw)
    }

    public func loadPushKey(for hostID: String) throws -> DevicePushKey? {
        guard let raw = readData(account: Self.pushPrefix + hostID) else { return nil }
        return try DevicePushKey(rawRepresentation: raw)
    }

    /// Store a freshly generated pair atomically enough to replace an older pairing's keys.
    public func saveKeys(
        signing: DeviceSigningKey,
        push: DevicePushKey,
        for hostID: String
    ) throws {
        try saveData(signing.rawRepresentation, account: Self.signingPrefix + hostID)
        try saveData(push.rawRepresentation, account: Self.pushPrefix + hostID)
    }

    /// Regenerate only the Ed25519 key; the X25519 push key is untouched.
    @discardableResult
    public func regenerateSigningKey(for hostID: String) throws -> DeviceSigningKey {
        let created = DeviceSigningKey()
        try saveData(created.rawRepresentation, account: Self.signingPrefix + hostID)
        return created
    }

    /// Regenerate only the X25519 push key; the Ed25519 signing key is untouched.
    @discardableResult
    public func regeneratePushKey(for hostID: String) throws -> DevicePushKey {
        let created = DevicePushKey()
        try saveData(created.rawRepresentation, account: Self.pushPrefix + hostID)
        return created
    }

    /// Rotate both keys on re-pair.
    @discardableResult
    public func rotateKeys(for hostID: String) throws -> (signing: DeviceSigningKey, push: DevicePushKey) {
        let signing = DeviceSigningKey()
        let push = DevicePushKey()
        try saveKeys(signing: signing, push: push, for: hostID)
        return (signing, push)
    }

    public func deleteKeys(for hostID: String) {
        deleteData(account: Self.signingPrefix + hostID)
        deleteData(account: Self.pushPrefix + hostID)
    }

    public func deleteAllKeys() {
        for hostID in hostIDsWithKeys() {
            deleteKeys(for: hostID)
        }
    }

    /// Remove keys whose host no longer has a profile (D9, first launch after reinstall).
    @discardableResult
    public func retainKeys(for hostIDs: Set<String>) -> [String] {
        var removed: [String] = []
        for hostID in hostIDsWithKeys() where !hostIDs.contains(hostID) {
            deleteKeys(for: hostID)
            removed.append(hostID)
        }
        return removed.sorted()
    }

    /// Host ids that currently hold at least one key for this store's service.
    public func hostIDsWithKeys() -> [String] {
        var result = Set<String>()
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecReturnAttributes as String: true,
            kSecMatchLimit as String: kSecMatchLimitAll,
        ]
        var item: CFTypeRef?
        var status = SecItemCopyMatching(withGroup(query) as CFDictionary, &item)
        if status == errSecMissingEntitlement, accessGroup != nil {
            status = SecItemCopyMatching(query as CFDictionary, &item)
        }
        guard status == errSecSuccess, let rows = item as? [[String: Any]] else {
            return []
        }
        for row in rows {
            guard let account = row[kSecAttrAccount as String] as? String else { continue }
            if account.hasPrefix(Self.signingPrefix) {
                result.insert(String(account.dropFirst(Self.signingPrefix.count)))
            } else if account.hasPrefix(Self.pushPrefix) {
                result.insert(String(account.dropFirst(Self.pushPrefix.count)))
            }
        }
        return result.sorted()
    }

    // MARK: - Keychain primitives

    private func withGroup(_ query: [String: Any]) -> [String: Any] {
        guard let accessGroup, !accessGroup.isEmpty else { return query }
        var out = query
        out[kSecAttrAccessGroup as String] = accessGroup
        return out
    }

    private func baseQuery(account: String) -> [String: Any] {
        [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
    }

    private func readData(account: String) -> Data? {
        var query = withGroup(baseQuery(account: account))
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var item: CFTypeRef?
        var status = SecItemCopyMatching(query as CFDictionary, &item)
        if status == errSecMissingEntitlement, accessGroup != nil {
            var fallback = baseQuery(account: account)
            fallback[kSecReturnData as String] = true
            fallback[kSecMatchLimit as String] = kSecMatchLimitOne
            status = SecItemCopyMatching(fallback as CFDictionary, &item)
        }
        guard status == errSecSuccess, let data = item as? Data else { return nil }
        return data
    }

    private func saveData(_ data: Data, account: String) throws {
        var status = writeData(data, account: account, group: accessGroup)
        if status == errSecMissingEntitlement, accessGroup != nil {
            status = writeData(data, account: account, group: nil)
        }
        guard status == errSecSuccess else {
            throw DeviceIdentityError.keychain(status)
        }
    }

    private func writeData(_ data: Data, account: String, group: String?) -> OSStatus {
        var deleteQuery = baseQuery(account: account)
        if let group { deleteQuery[kSecAttrAccessGroup as String] = group }
        SecItemDelete(deleteQuery as CFDictionary)
        var add = baseQuery(account: account)
        if let group { add[kSecAttrAccessGroup as String] = group }
        add[kSecValueData as String] = data
        add[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        return SecItemAdd(add as CFDictionary, nil)
    }

    private func deleteData(account: String) {
        var query = baseQuery(account: account)
        if let accessGroup, !accessGroup.isEmpty {
            query[kSecAttrAccessGroup as String] = accessGroup
        }
        var status = SecItemDelete(query as CFDictionary)
        if status == errSecMissingEntitlement, accessGroup != nil {
            status = SecItemDelete(baseQuery(account: account) as CFDictionary)
        }
        _ = status
    }
}

/// First-launch reconciliation after a reinstall (D9): stale keys without a profile are removed.
public enum IdentityReconciler {
    @discardableResult
    public static func reconcile(
        profiles: AppGroupProfileStore,
        keyStore: DeviceKeyStore
    ) throws -> [String] {
        let stored = try profiles.load()
        if stored.isEmpty {
            let stale = keyStore.hostIDsWithKeys()
            keyStore.deleteAllKeys()
            return stale
        }
        return keyStore.retainKeys(for: Set(stored.map(\.hostID)))
    }
}
