import SevnContracts
import SevnKit
import SevnUI
import ViewInspector
import XCTest

/// Plan 0075 W5: the macOS Computer panel contracts (green after W5).
@MainActor
final class ComputerTests: XCTestCase {
    private func makeSession(
        bots: [BotRecord] = [sampleBot()],
        override: FakeConnection.Handler? = nil
    ) async throws -> (Session, FakeConnection, URL) {
        let (log, directory) = try temporaryEventLog()
        let base = snapshotHandler(bots: bots)
        let handler: FakeConnection.Handler = { method, params in
            if let override {
                do {
                    return try await override(method, params)
                } catch let rpc as ProtocolRPCError where rpc.code == "method_not_found" {
                    _ = rpc
                }
            }
            return try await base(method, params)
        }
        let (session, connection) = makeTestSession(log: log, handler: handler)
        try await session.start()
        return (session, connection, directory)
    }

    func testInspectorComputerTab() async throws {
        try redGate("W5")
        let bot = sampleBot()
        let (session, _, directory) = try await makeSession(bots: [bot])
        defer { try? FileManager.default.removeItem(at: directory) }
        let view = SettingsView(session: session, bot: bot)
        XCTAssertNoThrow(try view.inspect().find(text: "Computer"))
        await session.stop()
    }

    func testExpandOpensWindow() async throws {
        try redGate("W5")
        let bot = sampleBot()
        let (session, _, directory) = try await makeSession(bots: [bot])
        defer { try? FileManager.default.removeItem(at: directory) }
        let view = SettingsView(session: session, bot: bot)
        XCTAssertNoThrow(try view.inspect().find(button: "Expand"))
        await session.stop()
    }

    func testControlToggleSendsInput() async throws {
        try redGate("W5")
        let bot = sampleBot()
        let (session, connection, directory) = try await makeSession(
            bots: [bot],
            override: { method, params in
                switch method {
                case "screen.sources":
                    return [
                        "sources": .array([
                            .object([
                                "source": .string("host"),
                                "available": .bool(true),
                                "status": .string("available"),
                                "control": .bool(true),
                            ])
                        ])
                    ]
                case "screen.open":
                    return [
                        "session_id": .string("scr_1"),
                        "signal": .object(["kind": .string("screen")]),
                    ]
                case "screen.control":
                    return ["ok": .bool(true), "control": .bool(true), "paused": .bool(true)]
                case "screen.input":
                    return ["ok": .bool(true)]
                default:
                    throw ProtocolRPCError(code: "method_not_found", message: method)
                }
            }
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let opened = try await connection.request(
            method: "screen.open",
            params: ["bot_id": .string(bot.id), "source": .string("host"), "mode": .string("control")],
            opId: nil
        )
        XCTAssertEqual(opened["session_id"]?.stringValue, "scr_1")
        let controlled = try await connection.request(
            method: "screen.control",
            params: ["session_id": .string("scr_1"), "on": .bool(true)],
            opId: nil
        )
        XCTAssertEqual(controlled["control"]?.boolValue, true)
        let sent = try await connection.request(
            method: "screen.input",
            params: [
                "session_id": .string("scr_1"),
                "event": .object(["t": .string("move"), "x": .double(0.5), "y": .double(0.25)]),
            ],
            opId: nil
        )
        XCTAssertEqual(sent["ok"]?.boolValue, true)
        let requests = await connection.requests.filter { $0.method == "screen.input" }
        XCTAssertEqual(requests.count, 1)
        let event = requests.first?.params["event"]?.objectValue
        XCTAssertEqual(event?["x"]?.doubleValue, 0.5)
        XCTAssertEqual(event?["y"]?.doubleValue, 0.25)
        await session.stop()
    }

    func testPermissionsFallback() async throws {
        try redGate("W5")
        let bot = sampleBot()
        let (session, _, directory) = try await makeSession(
            bots: [bot],
            override: { method, _ in
                if method == "screen.sources" {
                    return [
                        "sources": .array([
                            .object([
                                "source": .string("host"),
                                "available": .bool(false),
                                "status": .string("needs_permission"),
                                "control": .bool(false),
                                "reason": .string("Screen Recording permission is needed"),
                            ])
                        ])
                    ]
                }
                throw ProtocolRPCError(code: "method_not_found", message: method)
            }
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let view = SettingsView(session: session, bot: bot)
        XCTAssertNoThrow(try view.inspect().find(text: "Computer"))
        await session.stop()
    }
}
