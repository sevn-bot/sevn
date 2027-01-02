import Foundation
import SevnContracts

/// A parsed `sevn://pair` link: `h` host id, `k` host fingerprint, `t` ticket, optional `d`/`e`.
public struct PairLink: Equatable, Sendable {
    public let hostID: String
    public let hostFingerprint: String
    public let ticket: String
    public let directURL: URL?
    public let edgeURL: URL?

    public init(
        hostID: String,
        hostFingerprint: String,
        ticket: String,
        directURL: URL?,
        edgeURL: URL?
    ) {
        self.hostID = hostID
        self.hostFingerprint = hostFingerprint
        self.ticket = ticket
        self.directURL = directURL
        self.edgeURL = edgeURL
    }

    public var rawLinkString: String {
        var items: [URLQueryItem] = [
            URLQueryItem(name: "h", value: hostID),
            URLQueryItem(name: "k", value: hostFingerprint),
            URLQueryItem(name: "t", value: ticket),
        ]
        if let directURL { items.append(URLQueryItem(name: "d", value: directURL.absoluteString)) }
        if let edgeURL { items.append(URLQueryItem(name: "e", value: edgeURL.absoluteString)) }
        var components = URLComponents()
        components.scheme = "sevn"
        components.host = "pair"
        components.queryItems = items
        return components.string ?? ""
    }

    public static func parse(_ raw: String) throws -> PairLink {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              let components = URLComponents(string: trimmed),
              components.scheme?.lowercased() == "sevn",
              components.host?.lowercased() == "pair",
              components.user == nil,
              components.password == nil,
              components.port == nil,
              components.fragment == nil else {
            throw DeviceIdentityError.invalidLink
        }
        var values: [String: String] = [:]
        for item in components.queryItems ?? [] {
            guard let name = item.name as String?, !name.isEmpty,
                  values[name] == nil,
                  let value = item.value else {
                throw DeviceIdentityError.invalidLink
            }
            values[name] = value
        }
        guard let hostID = values["h"], !hostID.isEmpty,
              let fingerprint = values["k"], !fingerprint.isEmpty,
              let ticket = values["t"], !ticket.isEmpty,
              Set(values.keys).isSubset(of: ["h", "k", "t", "d", "e"]) else {
            throw DeviceIdentityError.invalidLink
        }
        func checkedURL(_ raw: String?, schemes: Set<String>) throws -> URL? {
            guard let raw, !raw.isEmpty else { return nil }
            guard let url = URL(string: raw),
                  let scheme = url.scheme?.lowercased(),
                  schemes.contains(scheme),
                  let host = url.host, !host.isEmpty,
                  url.user == nil, url.password == nil,
                  url.fragment == nil else {
                throw DeviceIdentityError.invalidLink
            }
            return url
        }
        guard hostID.unicodeScalars.allSatisfy({ scalar in
            scalar.isASCII && (CharacterSet.alphanumerics.contains(scalar) || scalar == "_" || scalar == "-")
        }) else {
            throw DeviceIdentityError.invalidLink
        }
        let direct = try checkedURL(values["d"], schemes: ["ws", "wss"])
        let edge = try checkedURL(values["e"], schemes: ["https", "http", "wss", "ws"])
        return PairLink(
            hostID: hostID,
            hostFingerprint: fingerprint,
            ticket: ticket,
            directURL: direct,
            edgeURL: edge
        )
    }
}

/// A paired host profile stored in the shared App Group container (plan 0090 D1, D2).
public struct RemoteHostProfile: Codable, Equatable, Identifiable, Sendable {
    public var hostID: String
    public var name: String
    public var hostPubkey: String
    public var hostPubkeyFp: String
    public var deviceID: String
    public var scope: DeviceScope
    public var directURL: String?
    public var edgeURL: String?
    public var hostPushPubkey: String?

    public var id: String { hostID }

    public init(
        hostID: String,
        name: String,
        hostPubkey: String,
        hostPubkeyFp: String,
        deviceID: String,
        scope: DeviceScope,
        directURL: String? = nil,
        edgeURL: String? = nil,
        hostPushPubkey: String? = nil
    ) {
        self.hostID = hostID
        self.name = name
        self.hostPubkey = hostPubkey
        self.hostPubkeyFp = hostPubkeyFp
        self.deviceID = deviceID
        self.scope = scope
        self.directURL = directURL
        self.edgeURL = edgeURL
        self.hostPushPubkey = hostPushPubkey
    }

    enum CodingKeys: String, CodingKey {
        case hostID = "host_id"
        case name
        case hostPubkey = "host_pubkey"
        case hostPubkeyFp = "host_pubkey_fp"
        case deviceID = "device_id"
        case scope
        case directURL = "direct_url"
        case edgeURL = "edge_url"
        case hostPushPubkey = "host_push_pubkey"
    }

    public var resolvedEdgeURL: URL? {
        edgeURL.flatMap(URL.init(string:))
    }

    public var resolvedDirectURL: URL? {
        directURL.flatMap(URL.init(string:))
    }

    public var validationError: DeviceIdentityError? {
        guard !hostID.isEmpty, !name.isEmpty, !deviceID.isEmpty else {
            return .invalidPairing
        }
        guard let raw = try? Base64URL.decode(hostPubkey), raw.count == 32 else {
            return .invalidPairing
        }
        guard HandshakeVectorLayout.fingerprint(publicKey: raw) == hostPubkeyFp else {
            return .hostIdentityChanged
        }
        if let push = hostPushPubkey {
            guard let data = try? Base64URL.decode(push), data.count == 32 else {
                return .invalidPairing
            }
        }
        if directURL == nil && edgeURL == nil {
            return .invalidPairing
        }
        for raw in [directURL, edgeURL].compactMap({ $0 }) {
            guard let url = URL(string: raw), let scheme = url.scheme?.lowercased(),
                  ["ws", "wss", "https", "http"].contains(scheme), url.host != nil else {
                return .invalidPairing
            }
        }
        return nil
    }
}

public struct InvalidHostProfile: Equatable, Sendable {
    public let hostID: String?
    public let error: DeviceIdentityError

    public init(hostID: String?, error: DeviceIdentityError) {
        self.hostID = hostID
        self.error = error
    }
}

public struct LoadedHostProfiles: Equatable, Sendable {
    public let profiles: [RemoteHostProfile]
    public let invalid: [InvalidHostProfile]

    public init(profiles: [RemoteHostProfile], invalid: [InvalidHostProfile]) {
        self.profiles = profiles
        self.invalid = invalid
    }
}

/// Profiles live in `group.bot.sevn` so the app and its extensions share them (D1, D9).
public final class AppGroupProfileStore: @unchecked Sendable {
    public static let appGroupIdentifier = "group.bot.sevn"
    public static let fileName = "profiles.json"

    public let directory: URL
    /// False when the App Group container is unavailable and we fell back to a local folder.
    /// Reconciliation must not treat that fallback folder as an authoritative empty profile list.
    public let hasAppGroupContainer: Bool

    public init(directory: URL? = nil, sharedContainerAvailable: Bool? = nil) {
        if let directory {
            self.directory = directory
            self.hasAppGroupContainer = sharedContainerAvailable ?? true
        } else if let container = FileManager.default.containerURL(
            forSecurityApplicationGroupIdentifier: Self.appGroupIdentifier
        ) {
            self.directory = container
            self.hasAppGroupContainer = sharedContainerAvailable ?? true
        } else {
            let base = FileManager.default.urls(
                for: .applicationSupportDirectory,
                in: .userDomainMask
            )[0]
            self.directory = base.appendingPathComponent(Self.appGroupIdentifier, isDirectory: true)
            self.hasAppGroupContainer = sharedContainerAvailable ?? false
        }
    }

    public var fileURL: URL {
        directory.appendingPathComponent(Self.fileName, isDirectory: false)
    }

    public static func defaultDirectory() -> URL {
        AppGroupProfileStore().directory
    }

    private func rawEntries() throws -> [JSONValue] {
        guard FileManager.default.fileExists(atPath: fileURL.path) else {
            return []
        }
        let data = try Data(contentsOf: fileURL)
        return try JSONDecoder().decode([JSONValue].self, from: data)
    }

    public func loadWithIssues() throws -> LoadedHostProfiles {
        let entries = try rawEntries()
        var profiles: [RemoteHostProfile] = []
        var invalid: [InvalidHostProfile] = []
        for entry in entries {
            do {
                let profile = try entry.decode(as: RemoteHostProfile.self)
                if let error = profile.validationError {
                    let hostID = entry.objectValue?["host_id"]?.stringValue
                    invalid.append(InvalidHostProfile(hostID: hostID, error: error))
                } else {
                    profiles.append(profile)
                }
            } catch {
                let hostID = entry.objectValue?["host_id"]?.stringValue
                invalid.append(InvalidHostProfile(hostID: hostID, error: .invalidPairing))
            }
        }
        return LoadedHostProfiles(profiles: profiles, invalid: invalid)
    }

    /// Valid profiles only; invalid entries are skipped (see `loadWithIssues` for the report).
    public func load() throws -> [RemoteHostProfile] {
        try loadWithIssues().profiles
    }

    public func save(_ profiles: [RemoteHostProfile]) throws {
        var unique: [String: RemoteHostProfile] = [:]
        for profile in profiles {
            if let error = profile.validationError { throw error }
            unique[profile.hostID] = profile
        }
        let ordered = unique.values.sorted { $0.hostID < $1.hostID }
        try writeEntries(try ordered.map { try JSONValue.encode($0) })
    }

    /// Write the exact raw entries back so records that could not be decoded survive edits
    /// to other hosts (including pairing a second host).
    private func writeEntries(_ entries: [JSONValue]) throws {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes]
        let data = try encoder.encode(entries)
        try FileManager.default.createDirectory(
            at: directory,
            withIntermediateDirectories: true,
            attributes: [.posixPermissions: 0o700]
        )
        var target = directory
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try? target.setResourceValues(values)
        let temporary = directory.appendingPathComponent(
            ".\(Self.fileName).\(UUID().uuidString).tmp"
        )
        FileManager.default.createFile(
            atPath: temporary.path,
            contents: data,
            attributes: [.posixPermissions: 0o600]
        )
        if FileManager.default.fileExists(atPath: fileURL.path) {
            _ = try FileManager.default.replaceItemAt(fileURL, withItemAt: temporary)
        } else {
            try FileManager.default.moveItem(at: temporary, to: fileURL)
        }
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o600],
            ofItemAtPath: fileURL.path
        )
        var exclude = URLResourceValues()
        exclude.isExcludedFromBackup = true
        var file = fileURL
        try? file.setResourceValues(exclude)
    }

    public func get(hostID: String) throws -> RemoteHostProfile? {
        try load().first { $0.hostID == hostID }
    }

    public func upsert(_ profile: RemoteHostProfile) throws {
        if let error = profile.validationError { throw error }
        var entries = try rawEntries()
        let encoded = try JSONValue.encode(profile)
        if let index = entries.firstIndex(where: {
            $0.objectValue?["host_id"]?.stringValue == profile.hostID
        }) {
            entries[index] = encoded
        } else {
            entries.append(encoded)
        }
        try writeEntries(entries)
    }

    public func delete(hostID: String) throws {
        var entries = try rawEntries()
        entries.removeAll { $0.objectValue?["host_id"]?.stringValue == hostID }
        try writeEntries(entries)
    }
}
