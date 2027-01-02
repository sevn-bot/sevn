import Foundation
import GRDB
import SevnContracts

public struct StoredEvent: Equatable, Sendable {
    public let seq: Int
    public let kind: String
    public let data: JSONObject

    public init(seq: Int, kind: String, data: JSONObject) {
        self.seq = seq
        self.kind = kind
        self.data = data
    }
}

/// D5: the per-host GRDB database holding durable events by `seq` and projections.
public final class EventLog: @unchecked Sendable {
    private let queue: DatabaseQueue

    public init(path: URL) throws {
        try PrivateStorage.prepareDirectory(forFile: path)
        if !FileManager.default.fileExists(atPath: path.path) {
            let created = FileManager.default.createFile(
                atPath: path.path,
                contents: nil,
                attributes: [.posixPermissions: PrivateStorage.fileMode]
            )
            guard created else {
                throw CocoaError(.fileWriteUnknown)
            }
        }
        try PrivateStorage.restrictFile(path)
        queue = try DatabaseQueue(path: path.path)
        try migrate()
        try PrivateStorage.restrictFile(path)
        if path.lastPathComponent != "clients" {
            var databaseURL = path
            var values = URLResourceValues()
            values.isExcludedFromBackup = true
            try? databaseURL.setResourceValues(values)
        }
    }

    public convenience init(directory: URL, hostID: String) throws {
        if directory.lastPathComponent == "clients" {
            try PrivateStorage.ensurePrivateDirectory(
                directory.deletingLastPathComponent()
            )
        }
        try PrivateStorage.ensurePrivateDirectory(directory)
        let safe = hostID.replacingOccurrences(
            of: "[^A-Za-z0-9._-]",
            with: "_",
            options: .regularExpression
        )
        try self.init(path: directory.appendingPathComponent("\(safe).sqlite"))
    }

    public static func defaultDirectory() -> URL {
        TokenFile.defaultHome().appendingPathComponent("clients", isDirectory: true)
    }

    public static func defaultURL(hostID: String) -> URL {
        let safe = hostID.replacingOccurrences(
            of: "[^A-Za-z0-9._-]",
            with: "_",
            options: .regularExpression
        )
        return defaultDirectory().appendingPathComponent("\(safe).sqlite")
    }

    private func migrate() throws {
        try queue.write { db in
            try db.create(table: "events", ifNotExists: true) { table in
                table.column("seq", .integer).primaryKey()
                table.column("kind", .text).notNull()
                table.column("data", .text).notNull()
            }
            try db.create(table: "bots", ifNotExists: true) { table in
                table.column("id", .text).primaryKey()
                table.column("data", .text).notNull()
            }
            try db.create(table: "agents", ifNotExists: true) { table in
                table.column("id", .text).primaryKey()
                table.column("bot_id", .text).notNull()
                table.column("data", .text).notNull()
            }
            try db.create(table: "messages", ifNotExists: true) { table in
                table.column("id", .text).primaryKey()
                table.column("thread_id", .text).notNull()
                table.column("agent_id", .text).notNull()
                table.column("created_at", .text).notNull()
                table.column("data", .text).notNull()
            }
            try db.create(table: "pending", ifNotExists: true) { table in
                table.column("id", .text).primaryKey()
                table.column("data", .text).notNull()
            }
            try db.create(table: "surfaces", ifNotExists: true) { table in
                table.column("surface_id", .text).primaryKey()
                table.column("state", .text).notNull()
            }
            try db.create(table: "meta", ifNotExists: true) { table in
                table.column("key", .text).primaryKey()
                table.column("value", .text).notNull()
            }
        }
    }

    // MARK: - Events

    public func lastSeq() throws -> Int {
        try queue.read { db in
            try Int.fetchOne(db, sql: "SELECT MAX(seq) FROM events") ?? 0
        }
    }

    /// Persist one event. Returns false when its `seq` is already stored (dedupe).
    @discardableResult
    public func append(seq: Int, kind: String, data: JSONObject) throws -> Bool {
        let text = JSONValue.object(data).canonicalString
        return try queue.write { db in
            try db.execute(
                sql: "INSERT OR IGNORE INTO events (seq, kind, data) VALUES (?, ?, ?)",
                arguments: Self.args([seq, kind, text])
            )
            return db.changesCount > 0
        }
    }

    public func events() throws -> [StoredEvent] {
        try queue.read { db in
            let rows = try Row.fetchAll(db, sql: "SELECT seq, kind, data FROM events ORDER BY seq")
            return rows.map { row in
                let seq: Int = row["seq"]
                let kind: String = row["kind"]
                let text: String = row["data"]
                let object = (try? JSONDecoder().decode(JSONValue.self, from: Data(text.utf8)).objectValue)
                    ?? [:]
                return StoredEvent(seq: seq, kind: kind, data: object)
            }
        }
    }

    public func clearAll() throws {
        try queue.write { db in
            for table in ["events", "bots", "agents", "messages", "pending", "surfaces"] {
                try db.execute(sql: "DELETE FROM \(table)")
            }
        }
    }

    // MARK: - Projections

    public func saveBots(_ bots: [BotRecord]) throws {
        try queue.write { db in
            try db.execute(sql: "DELETE FROM bots")
            for bot in bots {
                try db.execute(
                    sql: "INSERT OR REPLACE INTO bots (id, data) VALUES (?, ?)",
                    arguments: Self.args([bot.id, try Self.encode(bot)])
                )
            }
        }
    }

    public func upsertBot(_ bot: BotRecord) throws {
        try queue.write { db in
            try db.execute(
                sql: "INSERT OR REPLACE INTO bots (id, data) VALUES (?, ?)",
                arguments: Self.args([bot.id, try Self.encode(bot)])
            )
        }
    }

    public func deleteBot(_ id: String) throws {
        try queue.write { db in
            let agentIDs = try String.fetchAll(
                db,
                sql: "SELECT id FROM agents WHERE bot_id = ?",
                arguments: [id]
            )
            try db.execute(sql: "DELETE FROM bots WHERE id = ?", arguments: [id])
            try db.execute(sql: "DELETE FROM agents WHERE bot_id = ?", arguments: [id])
            if !agentIDs.isEmpty {
                let placeholders = Array(repeating: "?", count: agentIDs.count)
                    .joined(separator: ", ")
                try db.execute(
                    sql: "DELETE FROM messages WHERE agent_id IN (\(placeholders))",
                    arguments: StatementArguments(agentIDs)
                )
            }
        }
    }

    public func bots() throws -> [BotRecord] {
        try queue.read { db in
            let rows = try String.fetchAll(db, sql: "SELECT data FROM bots")
            return rows.compactMap { try? Self.decode(BotRecord.self, from: $0) }
        }
    }

    public func saveAgents(_ agents: [AgentRecord]) throws {
        try queue.write { db in
            try db.execute(sql: "DELETE FROM agents")
            for agent in agents {
                try db.execute(
                    sql: "INSERT OR REPLACE INTO agents (id, bot_id, data) VALUES (?, ?, ?)",
                    arguments: Self.args([agent.id, agent.bot_id, try Self.encode(agent)])
                )
            }
        }
    }

    public func upsertAgent(_ agent: AgentRecord) throws {
        try queue.write { db in
            try db.execute(
                sql: "INSERT OR REPLACE INTO agents (id, bot_id, data) VALUES (?, ?, ?)",
                arguments: Self.args([agent.id, agent.bot_id, try Self.encode(agent)])
            )
        }
    }

    public func agents(botID: String? = nil) throws -> [AgentRecord] {
        try queue.read { db in
            let rows: [String]
            if let botID {
                rows = try String.fetchAll(
                    db,
                    sql: "SELECT data FROM agents WHERE bot_id = ?",
                    arguments: [botID]
                )
            } else {
                rows = try String.fetchAll(db, sql: "SELECT data FROM agents")
            }
            return rows.compactMap { try? Self.decode(AgentRecord.self, from: $0) }
                .sorted { left, right in
                    if left.created_at != right.created_at {
                        return left.created_at < right.created_at
                    }
                    return left.id < right.id
                }
        }
    }

    public func saveMessages(_ messages: [MessageRecord]) throws {
        try queue.write { db in
            try db.execute(sql: "DELETE FROM messages")
            for message in messages {
                try db.execute(
                    sql: """
                        INSERT OR REPLACE INTO messages
                        (id, thread_id, agent_id, created_at, data) VALUES (?, ?, ?, ?, ?)
                        """,
                    arguments: Self.args([
                        message.id,
                        message.thread_id,
                        message.agent_id,
                        message.created_at,
                        try Self.encode(message),
                    ])
                )
            }
        }
    }

    public func upsertMessage(_ message: MessageRecord) throws {
        try queue.write { db in
            try db.execute(
                sql: """
                    INSERT OR REPLACE INTO messages
                    (id, thread_id, agent_id, created_at, data) VALUES (?, ?, ?, ?, ?)
                    """,
                arguments: Self.args([
                    message.id,
                    message.thread_id,
                    message.agent_id,
                    message.created_at,
                    try Self.encode(message),
                ])
            )
        }
    }

    public func messages(agentID: String? = nil) throws -> [MessageRecord] {
        try queue.read { db in
            let rows: [String]
            if let agentID {
                rows = try String.fetchAll(
                    db,
                    sql: "SELECT data FROM messages WHERE agent_id = ? ORDER BY created_at, id",
                    arguments: [agentID]
                )
            } else {
                rows = try String.fetchAll(
                    db,
                    sql: "SELECT data FROM messages ORDER BY created_at, id"
                )
            }
            return rows.compactMap { try? Self.decode(MessageRecord.self, from: $0) }
        }
    }

    public func savePending(_ pending: [PendingRecord]) throws {
        try queue.write { db in
            try db.execute(sql: "DELETE FROM pending")
            for item in pending {
                try db.execute(
                    sql: "INSERT OR REPLACE INTO pending (id, data) VALUES (?, ?)",
                    arguments: Self.args([item.id, try Self.encode(item)])
                )
            }
        }
    }

    public func upsertPending(_ item: PendingRecord) throws {
        try queue.write { db in
            try db.execute(
                sql: "INSERT OR REPLACE INTO pending (id, data) VALUES (?, ?)",
                arguments: Self.args([item.id, try Self.encode(item)])
            )
        }
    }

    public func removePending(_ id: String) throws {
        try queue.write { db in
            try db.execute(sql: "DELETE FROM pending WHERE id = ?", arguments: [id])
        }
    }

    public func pending() throws -> [PendingRecord] {
        try queue.read { db in
            let rows = try String.fetchAll(db, sql: "SELECT data FROM pending")
            return rows.compactMap { try? Self.decode(PendingRecord.self, from: $0) }
        }
    }

    public func upsertSurface(surfaceID: String, state: [JSONObject]) throws {
        let text = JSONValue.array(state.map { JSONValue.object($0) }).canonicalString
        try queue.write { db in
            try db.execute(
                sql: "INSERT OR REPLACE INTO surfaces (surface_id, state) VALUES (?, ?)",
                arguments: [surfaceID, text]
            )
        }
    }

    public func replaceSurfaces(_ surfaces: [String: [JSONObject]]) throws {
        try queue.write { db in
            try db.execute(sql: "DELETE FROM surfaces")
            for (surfaceID, state) in surfaces {
                let text = JSONValue.array(state.map { JSONValue.object($0) }).canonicalString
                try db.execute(
                    sql: "INSERT OR REPLACE INTO surfaces (surface_id, state) VALUES (?, ?)",
                    arguments: [surfaceID, text]
                )
            }
        }
    }

    public func surfaces() throws -> [String: [JSONObject]] {
        try queue.read { db in
            let rows = try Row.fetchAll(db, sql: "SELECT surface_id, state FROM surfaces ORDER BY surface_id")
            var result: [String: [JSONObject]] = [:]
            for row in rows {
                let id: String = row["surface_id"]
                let text: String = row["state"]
                if let value = try? JSONDecoder().decode(JSONValue.self, from: Data(text.utf8)),
                   let array = value.arrayValue {
                    result[id] = array.compactMap { $0.objectValue }
                }
            }
            return result
        }
    }

    public func deleteSurface(_ surfaceID: String) throws {
        try queue.write { db in
            try db.execute(sql: "DELETE FROM surfaces WHERE surface_id = ?", arguments: [surfaceID])
        }
    }

    private static func args(_ values: [(any DatabaseValueConvertible)?]) -> StatementArguments {
        StatementArguments(values)
    }

    private static func encode<T: Encodable>(_ value: T) throws -> String {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        let data = try encoder.encode(value)
        return String(decoding: data, as: UTF8.self)
    }

    private static func decode<T: Decodable>(_ type: T.Type, from text: String) throws -> T {
        try JSONDecoder().decode(type, from: Data(text.utf8))
    }
}
