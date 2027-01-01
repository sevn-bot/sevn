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
        do {
            return try material.signature(for: payload)
        } catch {
            throw DeviceIdentityError.invalidKey
        }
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
    private let keychain: any KeychainClient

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
        accessGroup: String? = DeviceKeyStore.defaultAccessGroup,
        keychain: any KeychainClient = SystemKeychainClient()
    ) {
        self.service = service
        self.accessGroup = accessGroup
        self.keychain = keychain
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
        guard let raw = try readData(account: Self.signingPrefix + hostID) else { return nil }
        return try DeviceSigningKey(rawRepresentation: raw)
    }

    public func loadPushKey(for hostID: String) throws -> DevicePushKey? {
        guard let raw = try readData(account: Self.pushPrefix + hostID) else { return nil }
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
        guard let accounts = try? keychain.accounts(service: service, accessGroup: accessGroup) else {
            return []
        }
        var result = Set<String>()
        for account in accounts {
            if account.hasPrefix(Self.signingPrefix) {
                result.insert(String(account.dropFirst(Self.signingPrefix.count)))
            } else if account.hasPrefix(Self.pushPrefix) {
                result.insert(String(account.dropFirst(Self.pushPrefix.count)))
            }
        }
        return result.sorted()
    }

    // MARK: - Keychain primitives

    private func readData(account: String) throws -> Data? {
        try keychain.read(service: service, account: account, accessGroup: accessGroup)
    }

    private func saveData(_ data: Data, account: String) throws {
        try keychain.save(data, service: service, account: account, accessGroup: accessGroup)
    }

    private func deleteData(account: String) {
        try? keychain.delete(service: service, account: account, accessGroup: accessGroup)
    }
}

/// First-launch reconciliation after a reinstall (D9): stale keys without a profile are removed.
public enum IdentityReconciler {
    @discardableResult
    public static func reconcile(
        profiles: AppGroupProfileStore,
        keyStore: DeviceKeyStore
    ) throws -> [String] {
        guard profiles.hasAppGroupContainer else { return [] }
        let loaded = try profiles.loadWithIssues()
        if loaded.profiles.isEmpty && loaded.invalid.isEmpty {
            let stale = keyStore.hostIDsWithKeys()
            keyStore.deleteAllKeys()
            return stale
        }
        var retained = Set(loaded.profiles.map(\.hostID))
        retained.formUnion(loaded.invalid.compactMap(\.hostID))
        return keyStore.retainKeys(for: retained)
    }
}
