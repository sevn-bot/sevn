import Foundation
import Security

public enum HostProfileKind: String, Codable, Equatable, Sendable {
    case local
    case remote
}

public enum TokenSource: Codable, Equatable, Sendable {
    case tokenFile(path: String?)
    case tokenHome(String)
    case keychain(service: String, account: String)

    private enum CodingKeys: String, CodingKey {
        case type
        case path
        case service
        case account
    }

    private enum Kind: String, Codable {
        case tokenFile = "token_file"
        case tokenHome = "token_home"
        case keychain
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let kind = try container.decode(Kind.self, forKey: .type)
        switch kind {
        case .tokenFile:
            self = .tokenFile(path: try container.decodeIfPresent(String.self, forKey: .path))
        case .tokenHome:
            self = .tokenHome(try container.decode(String.self, forKey: .path))
        case .keychain:
            self = .keychain(
                service: try container.decode(String.self, forKey: .service),
                account: try container.decode(String.self, forKey: .account)
            )
        }
    }

    public func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        switch self {
        case .tokenFile(let path):
            try container.encode(Kind.tokenFile, forKey: .type)
            try container.encodeIfPresent(path, forKey: .path)
        case .tokenHome(let home):
            try container.encode(Kind.tokenHome, forKey: .type)
            try container.encode(home, forKey: .path)
        case .keychain(let service, let account):
            try container.encode(Kind.keychain, forKey: .type)
            try container.encode(service, forKey: .service)
            try container.encode(account, forKey: .account)
        }
    }
}

public enum HostProfileError: Error, Equatable, Sendable, LocalizedError {
    case invalidURL(String)
    case insecureURL(String)
    case kindMismatch(String)
    case keychainSaveFailed

    public var errorDescription: String? {
        switch self {
        case .invalidURL(let url):
            return "invalid host profile URL: \(url)"
        case .insecureURL(let url):
            return "insecure remote host profile URL (wss required): \(url)"
        case .kindMismatch(let url):
            return "host profile kind does not match endpoint: \(url)"
        case .keychainSaveFailed:
            return "could not store the host token in Keychain"
        }
    }
}

/// D6 host profile: `{host_id, name, url, token_source, kind}`.
public struct HostProfile: Codable, Equatable, Identifiable, Sendable {
    public var hostID: String
    public var name: String
    public var url: String
    public var tokenSource: TokenSource
    public var kind: HostProfileKind

    public var id: String { hostID }

    public init(
        hostID: String,
        name: String,
        url: String,
        tokenSource: TokenSource,
        kind: HostProfileKind
    ) {
        self.hostID = hostID
        self.name = name
        self.url = url
        self.tokenSource = tokenSource
        self.kind = kind
    }

    enum CodingKeys: String, CodingKey {
        case hostID = "host_id"
        case name
        case url
        case tokenSource = "token_source"
        case kind
    }

    public var websocketURL: URL {
        URL(string: url) ?? URL(string: "ws://127.0.0.1:8787/ws")!
    }

    public static func validationError(for profile: HostProfile) -> HostProfileError? {
        do {
            try profile.validate()
            return nil
        } catch let error as HostProfileError {
            return error
        } catch {
            return .invalidURL(profile.url)
        }
    }

    public func validate() throws {
        guard let components = URLComponents(string: url),
              let scheme = components.scheme?.lowercased(),
              scheme == "ws" || scheme == "wss",
              let host = components.host,
              !host.isEmpty,
              components.user == nil,
              components.password == nil else {
            throw HostProfileError.invalidURL(url)
        }
        let loopback = Self.isLoopbackHost(host)
        if scheme == "ws" && !loopback {
            throw HostProfileError.insecureURL(url)
        }
        switch kind {
        case .local:
            guard loopback else { throw HostProfileError.kindMismatch(url) }
        case .remote:
            guard !loopback else { throw HostProfileError.kindMismatch(url) }
            guard scheme == "wss" else { throw HostProfileError.insecureURL(url) }
        }
    }

    private static func isLoopbackHost(_ host: String) -> Bool {
        let normalized = host.lowercased().trimmingCharacters(in: CharacterSet(charactersIn: "[]"))
        if normalized == "localhost" || normalized == "::1" { return true }
        let parts = normalized.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count == 4, Int(parts[0]) == 127 else { return false }
        return parts.allSatisfy { part in
            guard let value = Int(part) else { return false }
            return (0...255).contains(value)
        }
    }
}

enum PrivateStorage {
    static let directoryMode = 0o700
    static let fileMode = 0o600

    static func ensurePrivateDirectory(_ directory: URL) throws {
        let fileManager = FileManager.default
        try fileManager.createDirectory(at: directory, withIntermediateDirectories: true)
        try fileManager.setAttributes(
            [.posixPermissions: directoryMode],
            ofItemAtPath: directory.path
        )
    }

    static func prepareDirectory(forFile url: URL) throws {
        let parent = url.deletingLastPathComponent()
        if parent.lastPathComponent == "clients" {
            try ensurePrivateDirectory(parent.deletingLastPathComponent())
            try ensurePrivateDirectory(parent)
        } else {
            try FileManager.default.createDirectory(
                at: parent,
                withIntermediateDirectories: true
            )
        }
    }

    static func restrictFile(_ url: URL) throws {
        guard FileManager.default.fileExists(atPath: url.path) else { return }
        try FileManager.default.setAttributes(
            [.posixPermissions: fileMode],
            ofItemAtPath: url.path
        )
    }

    static func writePrivateData(_ data: Data, to url: URL) throws {
        let fileManager = FileManager.default
        try prepareDirectory(forFile: url)
        let temporary = url.deletingLastPathComponent().appendingPathComponent(
            ".\(url.lastPathComponent).\(UUID().uuidString).tmp"
        )
        let created = fileManager.createFile(
            atPath: temporary.path,
            contents: data,
            attributes: [.posixPermissions: fileMode]
        )
        guard created else {
            throw CocoaError(.fileWriteUnknown)
        }
        do {
            try restrictFile(temporary)
            if fileManager.fileExists(atPath: url.path) {
                _ = try fileManager.replaceItemAt(url, withItemAt: temporary)
            } else {
                try fileManager.moveItem(at: temporary, to: url)
            }
            try restrictFile(url)
        } catch {
            try? fileManager.removeItem(at: temporary)
            throw error
        }
    }
}

public enum TokenFile {
    public struct MissingToken: Error, Equatable, Sendable {
        public let path: String
    }

    /// The host home for this user: `$SEVN_HOME` when set, else Application Support/sevn.
    public static func defaultHome(
        environment: [String: String] = ProcessInfo.processInfo.environment
    ) -> URL {
        if let raw = environment["SEVN_HOME"], !raw.isEmpty {
            let expanded = (raw as NSString).expandingTildeInPath
            return URL(fileURLWithPath: expanded, isDirectory: true).standardizedFileURL
        }
        let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        return base.appendingPathComponent("sevn", isDirectory: true)
    }

    public static func tokenURL(home: URL) -> URL {
        home.appendingPathComponent("run", isDirectory: true).appendingPathComponent("token")
    }

    public static func read(home: URL) throws -> String {
        let url = tokenURL(home: home.standardizedFileURL)
        let raw = try String(contentsOf: url, encoding: .utf8)
        let token = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if token.isEmpty {
            throw MissingToken(path: url.path)
        }
        return token
    }

    public static func write(_ token: String, home: URL) throws {
        let url = tokenURL(home: home)
        let runDirectory = url.deletingLastPathComponent()
        try PrivateStorage.ensurePrivateDirectory(home.standardizedFileURL)
        try PrivateStorage.ensurePrivateDirectory(runDirectory)
        try PrivateStorage.writePrivateData(Data(token.utf8), to: url)
    }
}

public enum TokenResolver {
    public static func token(for source: TokenSource) async throws -> String {
        switch source {
        case .tokenFile(let path):
            let home = TokenFile.defaultHome()
            if let path, !path.isEmpty {
                let candidate = URL(fileURLWithPath: (path as NSString).expandingTildeInPath)
                    .standardizedFileURL
                let allowed = TokenFile.tokenURL(home: home).standardizedFileURL
                guard candidate == allowed else {
                    throw TokenFile.MissingToken(path: candidate.path)
                }
            }
            return try TokenFile.read(home: home)
        case .tokenHome(let home):
            let directory = URL(fileURLWithPath: (home as NSString).expandingTildeInPath)
                .standardizedFileURL
            return try TokenFile.read(home: directory)
        case .keychain(let service, let account):
            guard let token = KeychainStore.read(service: service, account: account) else {
                throw TokenFile.MissingToken(path: "keychain:\(service)/\(account)")
            }
            return token
        }
    }
}

public enum KeychainStore {
    public static func save(_ value: String, service: String, account: String) -> Bool {
        let data = Data(value.utf8)
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
        SecItemDelete(query as CFDictionary)
        var add = query
        add[kSecValueData as String] = data
        add[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlock
        return SecItemAdd(add as CFDictionary, nil) == errSecSuccess
    }

    public static func read(service: String, account: String) -> String? {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecReturnData as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne,
        ]
        var item: CFTypeRef?
        guard SecItemCopyMatching(query as CFDictionary, &item) == errSecSuccess,
              let data = item as? Data else {
            return nil
        }
        return String(data: data, encoding: .utf8)
    }

    public static func delete(service: String, account: String) {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
        SecItemDelete(query as CFDictionary)
    }
}

public enum HostProfiles {
    public static let defaultPort = 8787

    public static func storeURL() -> URL {
        TokenFile.defaultHome()
            .appendingPathComponent("clients", isDirectory: true)
            .appendingPathComponent("profiles.json")
    }

    public static func load(from url: URL? = nil) throws -> [HostProfile] {
        let target = url ?? storeURL()
        guard FileManager.default.fileExists(atPath: target.path) else { return [] }
        let parent = target.deletingLastPathComponent()
        if parent.lastPathComponent == "clients" {
            try PrivateStorage.ensurePrivateDirectory(parent.deletingLastPathComponent())
            try PrivateStorage.ensurePrivateDirectory(parent)
        }
        try PrivateStorage.restrictFile(target)
        let data = try Data(contentsOf: target)
        let profiles = try JSONDecoder().decode([HostProfile].self, from: data)
        for profile in profiles {
            try profile.validate()
        }
        return profiles
    }

    public static func save(_ profiles: [HostProfile], to url: URL? = nil) throws {
        for profile in profiles {
            try profile.validate()
        }
        let target = url ?? storeURL()
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        let data = try encoder.encode(profiles)
        try PrivateStorage.writePrivateData(data, to: target)
    }

    /// D6: the local profile the host manager creates automatically.
    public static func localDefault(
        hostID: String = "local",
        name: String = "This Mac",
        port: Int = HostProfiles.defaultPort
    ) -> HostProfile {
        HostProfile(
            hostID: hostID,
            name: name,
            url: "ws://127.0.0.1:\(port)/ws",
            tokenSource: .tokenFile(path: nil),
            kind: .local
        )
    }

    /// D6: another local URL (for example Docker on the same Mac) with a pasted token.
    public static func addLocal(
        name: String,
        url: String,
        token: String,
        hostID: String = UUID().uuidString.lowercased(),
        keychainService: String = "bot.sevn.app",
        saveToken: (String, String, String) -> Bool = { value, service, account in
            KeychainStore.save(value, service: service, account: account)
        }
    ) throws -> HostProfile {
        let profile = HostProfile(
            hostID: hostID,
            name: name,
            url: url,
            tokenSource: .keychain(service: keychainService, account: hostID),
            kind: .local
        )
        try profile.validate()
        guard saveToken(token, keychainService, hostID) else {
            throw HostProfileError.keychainSaveFailed
        }
        return profile
    }

    /// Profiles grouped by host: local hosts first, then remote hosts, sorted by name.
    public static func grouped(_ profiles: [HostProfile]) -> [(hostID: String, profiles: [HostProfile])] {
        let order: (HostProfile) -> Int = { $0.kind == .local ? 0 : 1 }
        let sorted = profiles.sorted { left, right in
            if order(left) != order(right) { return order(left) < order(right) }
            if left.name != right.name { return left.name < right.name }
            return left.hostID < right.hostID
        }
        var groups: [(hostID: String, profiles: [HostProfile])] = []
        for profile in sorted {
            if let index = groups.firstIndex(where: { $0.hostID == profile.hostID }) {
                groups[index].profiles.append(profile)
            } else {
                groups.append((profile.hostID, [profile]))
            }
        }
        return groups
    }
}
