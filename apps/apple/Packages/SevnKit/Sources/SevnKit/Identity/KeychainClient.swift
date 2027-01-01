import Foundation
import Security

/// Small seam around the Security framework so keychain logic can be tested without a login keychain.
public protocol KeychainClient: Sendable {
    func read(service: String, account: String, accessGroup: String?) throws -> Data?
    func save(_ data: Data, service: String, account: String, accessGroup: String?) throws
    func delete(service: String, account: String, accessGroup: String?) throws
    func accounts(service: String, accessGroup: String?) throws -> [String]
}

/// Real Security.framework implementation. Reads only swallow `errSecItemNotFound`; every
/// other status is surfaced so a locked keychain never looks like a missing key.
public struct SystemKeychainClient: KeychainClient, Sendable {
    public init() {}

    public func read(service: String, account: String, accessGroup: String?) throws -> Data? {
        var status = copy(service: service, account: account, accessGroup: accessGroup)
        var item = status.item
        var code = status.status
        if code == errSecMissingEntitlement, accessGroup != nil {
            let fallback = copy(service: service, account: account, accessGroup: nil)
            item = fallback.item
            code = fallback.status
        }
        if code == errSecItemNotFound { return nil }
        guard code == errSecSuccess else {
            throw DeviceIdentityError.keychain(code)
        }
        guard let data = item as? Data else {
            throw DeviceIdentityError.keychain(errSecDecode)
        }
        return data
    }

    private func copy(
        service: String,
        account: String,
        accessGroup: String?
    ) -> (status: OSStatus, item: CFTypeRef?) {
        var query = baseQuery(service: service, account: account, accessGroup: accessGroup)
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var item: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &item)
        return (status, item)
    }

    public func save(
        _ data: Data,
        service: String,
        account: String,
        accessGroup: String?
    ) throws {
        var status = write(data, service: service, account: account, accessGroup: accessGroup)
        if status == errSecMissingEntitlement, accessGroup != nil {
            status = write(data, service: service, account: account, accessGroup: nil)
        }
        guard status == errSecSuccess else {
            throw DeviceIdentityError.keychain(status)
        }
    }

    private func write(
        _ data: Data,
        service: String,
        account: String,
        accessGroup: String?
    ) -> OSStatus {
        let query = baseQuery(service: service, account: account, accessGroup: accessGroup)
        let attributes: [String: Any] = [
            kSecValueData as String: data,
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
        ]
        // Update in place: an existing pairing key is never deleted before replacement.
        let updated = SecItemUpdate(query as CFDictionary, attributes as CFDictionary)
        if updated != errSecItemNotFound { return updated }
        var add = query
        add[kSecValueData as String] = data
        add[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        return SecItemAdd(add as CFDictionary, nil)
    }

    public func delete(service: String, account: String, accessGroup: String?) throws {
        var status = SecItemDelete(
            baseQuery(service: service, account: account, accessGroup: accessGroup) as CFDictionary
        )
        if status == errSecMissingEntitlement, accessGroup != nil {
            status = SecItemDelete(
                baseQuery(service: service, account: account, accessGroup: nil) as CFDictionary
            )
        }
        guard status == errSecSuccess || status == errSecItemNotFound else {
            throw DeviceIdentityError.keychain(status)
        }
    }

    public func accounts(service: String, accessGroup: String?) throws -> [String] {
        var query = baseQuery(service: service, account: nil, accessGroup: accessGroup)
        query[kSecReturnAttributes as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitAll
        var item: CFTypeRef?
        var status = SecItemCopyMatching(query as CFDictionary, &item)
        if status == errSecMissingEntitlement, accessGroup != nil {
            let fallback = baseQuery(service: service, account: nil, accessGroup: nil)
            var query = fallback
            query[kSecReturnAttributes as String] = true
            query[kSecMatchLimit as String] = kSecMatchLimitAll
            status = SecItemCopyMatching(query as CFDictionary, &item)
        }
        if status == errSecItemNotFound { return [] }
        guard status == errSecSuccess, let rows = item as? [[String: Any]] else {
            throw DeviceIdentityError.keychain(status == errSecSuccess ? errSecDecode : status)
        }
        return rows.compactMap { $0[kSecAttrAccount as String] as? String }
    }

    private func baseQuery(
        service: String,
        account: String?,
        accessGroup: String?
    ) -> [String: Any] {
        var query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
        ]
        if let account { query[kSecAttrAccount as String] = account }
        if let accessGroup, !accessGroup.isEmpty {
            query[kSecAttrAccessGroup as String] = accessGroup
        }
        return query
    }
}
