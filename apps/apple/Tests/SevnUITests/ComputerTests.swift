import AppKit
import SevnContracts
import SevnKit
@testable import SevnUI
import ViewInspector
import XCTest

final class MockScreenMedia: ScreenVideoMedia, @unchecked Sendable {
    private let lock = NSLock()
    private var startCount = 0
    private var stopCount = 0
    private var owners: Set<UUID> = []
    private var onFrame: (@Sendable (ScreenVideoFrame) -> Void)?

    var started: Bool {
        lock.lock(); defer { lock.unlock() }
        return startCount > 0
    }

    var stopped: Bool {
        lock.lock(); defer { lock.unlock() }
        return stopCount > 0
    }

    func start(owner: UUID, onFrame: @escaping @Sendable (ScreenVideoFrame) -> Void) {
        lock.lock()
        self.onFrame = onFrame
        owners.insert(owner)
        startCount += 1
        lock.unlock()
    }

    func stop(owner: UUID) {
        lock.lock()
        owners.remove(owner)
        stopCount += 1
        lock.unlock()
    }

    /// Deliver a frame, also one that was decoded before the view stopped.
    func deliverFrame() throws {
        var buffer: CVPixelBuffer?
        CVPixelBufferCreate(nil, 64, 36, kCVPixelFormatType_32BGRA, nil, &buffer)
        let frame = ScreenVideoFrame(
            pixelBuffer: try XCTUnwrap(buffer),
            timestampUs: 1,
            keyframe: true
        )
        lock.lock()
        let deliver = onFrame
        lock.unlock()
        deliver?(frame)
    }
}

/// Plan 0075 W5: the macOS Computer panel contracts.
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

    private func sourcesHandler(hostStatus: ScreenSourceStatus = .available) -> FakeConnection.Handler {
        { method, params in
            switch method {
            case "screen.sources":
                return encodedObject(
                    ScreenSourcesResult(sources: [
                        ScreenSourceInfo(
                            available: hostStatus == .available,
                            control: hostStatus == .available,
                            reason: hostStatus == .needsPermission
                                ? "Screen Recording permission is needed."
                                : nil,
                            source: .host,
                            status: hostStatus
                        ),
                        ScreenSourceInfo(
                            available: true,
                            control: true,
                            reason: nil,
                            source: .browser,
                            status: .available
                        ),
                    ])
                )
            case "screen.snapshot":
                return [
                    "mime": .string("image/jpeg"),
                    "data": .string(Data([0xff, 0xd8, 0xff]).base64EncodedString()),
                    "width": .int(64),
                    "height": .int(36),
                ]
            case "screen.open":
                XCTAssertEqual(params["bot_id"]?.stringValue, "bot_1")
                XCTAssertEqual(params["source"]?.stringValue, "host")
                return encodedObject(
                    ScreenOpenResult(
                        session_id: "scr_1",
                        signal: ScreenSignal(
                            mode: .view,
                            session_id: "scr_1",
                            source: .host
                        )
                    )
                )
            case "screen.close":
                return encodedObject(ScreenCloseResult(closed: true))
            case "screen.control":
                return encodedObject(
                    ScreenControlResult(
                        control: params["on"]?.boolValue ?? false,
                        ok: true,
                        paused: params["on"]?.boolValue ?? false
                    )
                )
            case "screen.input":
                return encodedObject(ScreenInputResult(ok: true))
            case "screen.stop_bot":
                return encodedObject(
                    ScreenStopBotResult(cancelled: true, status: "cancelled", turn_id: "turn_1")
                )
            default:
                throw ProtocolRPCError(code: "method_not_found", message: method)
            }
        }
    }

    func testInspectorComputerTab() async throws {
        let bot = sampleBot()
        let (session, _, directory) = try await makeSession(bots: [bot])
        defer { try? FileManager.default.removeItem(at: directory) }
        let view = SettingsView(session: session, bot: bot)
        XCTAssertNoThrow(try view.inspect().find(text: "Computer"))
        await session.stop()
    }

    func testExpandOpensWindow() async throws {
        let bot = sampleBot()
        let (session, _, directory) = try await makeSession(bots: [bot], override: { method, params in
            if method == "screen.sources" {
                return encodedObject(
                    ScreenSourcesResult(sources: [
                        ScreenSourceInfo(
                            available: true,
                            control: true,
                            reason: nil,
                            source: .host,
                            status: .available
                        )
                    ])
                )
            }
            if method == "screen.open" {
                return encodedObject(
                    ScreenOpenResult(
                        session_id: "scr_1",
                        signal: ScreenSignal(mode: .view, session_id: "scr_1", source: .host)
                    )
                )
            }
            throw ProtocolRPCError(code: "method_not_found", message: method)
        })
        defer { try? FileManager.default.removeItem(at: directory) }
        let media = MockScreenMedia()
        let model = ComputerModel(session: session, botID: bot.id, media: media)
        await model.loadSources()
        XCTAssertEqual(model.selectedSource, .host)
        let panel = ComputerPanelView(model: model)
        XCTAssertNoThrow(try panel.inspect().find(button: "Expand"))
        await model.expand()
        XCTAssertTrue(model.expanded)
        XCTAssertEqual(model.sessionID, "scr_1")
        XCTAssertTrue(media.started)
        let expanded = ComputerExpandedView(model: model)
        XCTAssertNoThrow(try expanded.inspect().find(text: "Take control"))
        XCTAssertNoThrow(
            try expanded.inspect().find(text: "Waiting for the screen video…")
        )
        await session.stop()
    }

    func testControlToggleSendsInput() async throws {
        let bot = sampleBot()
        let (session, connection, directory) = try await makeSession(
            bots: [bot],
            override: sourcesHandler()
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let media = MockScreenMedia()
        let model = ComputerModel(session: session, botID: bot.id, media: media)
        await model.loadSources()
        await model.expand()
        await model.toggleControl()
        XCTAssertTrue(model.controlOn)
        await model.sendInput([
            "t": .string("move"),
            "x": .double(0.5),
            "y": .double(0.25),
        ])
        let control = await connection.requests.filter { $0.method == "screen.control" }
        XCTAssertEqual(control.count, 1)
        XCTAssertEqual(control.first?.params["on"]?.boolValue, true)
        let inputs = await connection.requests.filter { $0.method == "screen.input" }
        XCTAssertEqual(inputs.count, 1)
        let event = inputs.first?.params["event"]?.objectValue
        XCTAssertEqual(event?["x"]?.doubleValue, 0.5)
        XCTAssertEqual(event?["y"]?.doubleValue, 0.25)
        await model.collapse()
        XCTAssertFalse(model.expanded)
        XCTAssertTrue(media.stopped)
        let closes = await connection.requests.filter { $0.method == "screen.close" }
        XCTAssertEqual(closes.count, 1)
        await session.stop()
    }

    func testControlScrollSendsDOMPixels() throws {
        let view = ScreenControlView(frame: CGRect(x: 0, y: 0, width: 100, height: 100))
        view.enabled = true
        var events: [JSONObject] = []
        view.onInput = { events.append($0) }

        func scroll(_ units: CGScrollEventUnit, up: Int32, left: Int32) throws -> NSEvent {
            let event = try XCTUnwrap(
                CGEvent(
                    scrollWheelEvent2Source: nil,
                    units: units,
                    wheelCount: 2,
                    wheel1: up,
                    wheel2: left,
                    wheel3: 0
                )
            )
            return try XCTUnwrap(NSEvent(cgEvent: event))
        }

        // AppKit is positive up/left; the contract is DOM pixels, positive down/right.
        view.emitWheel(try scroll(.pixel, up: -30, left: 10), x: 0.5, y: 0.5)
        view.emitWheel(try scroll(.line, up: -2, left: 0), x: 0.5, y: 0.5)
        XCTAssertEqual(events.count, 2)
        XCTAssertEqual(events[0]["dy"]?.doubleValue, 30)
        XCTAssertEqual(events[0]["dx"]?.doubleValue, -10)
        XCTAssertGreaterThanOrEqual(try XCTUnwrap(events[1]["dy"]?.doubleValue), 40)
    }

    func testControlKeyDownMapsNamesAndModifiers() throws {
        let view = ScreenControlView()
        view.enabled = true
        var events: [JSONObject] = []
        view.onInput = { events.append($0) }
        let chord = try XCTUnwrap(
            NSEvent.keyEvent(
                with: .keyDown,
                location: .zero,
                modifierFlags: [.command, .shift],
                timestamp: 0,
                windowNumber: 0,
                context: nil,
                characters: "C",
                charactersIgnoringModifiers: "c",
                isARepeat: false,
                keyCode: 8
            )
        )
        view.keyDown(with: chord)
        let enter = try XCTUnwrap(
            NSEvent.keyEvent(
                with: .keyDown,
                location: .zero,
                modifierFlags: [],
                timestamp: 0,
                windowNumber: 0,
                context: nil,
                characters: "\r",
                charactersIgnoringModifiers: "\r",
                isARepeat: false,
                keyCode: 36
            )
        )
        view.keyDown(with: enter)
        XCTAssertEqual(events.count, 2)
        XCTAssertEqual(events[0]["t"]?.stringValue, "key")
        XCTAssertEqual(events[0]["key"]?.stringValue, "c")
        XCTAssertEqual(
            events[0]["mods"]?.arrayValue?.compactMap(\.stringValue).sorted(),
            ["meta", "shift"]
        )
        XCTAssertEqual(events[1]["t"]?.stringValue, "key")
        XCTAssertEqual(events[1]["key"]?.stringValue, "Enter")
    }

    func testControlTypingSendsTheCharacterThatWasTyped() throws {
        let view = ScreenControlView()
        view.enabled = true
        var events: [JSONObject] = []
        view.onInput = { events.append($0) }
        let typed: [(NSEvent.ModifierFlags, String, String, UInt16)] = [
            ([.shift], "A", "A", 0),
            ([.capsLock], "A", "a", 0),
            ([.shift], "?", "?", 44),
            ([.option], "@", "l", 37),
            ([.control], "\u{1}", "a", 0),
        ]
        for (flags, characters, plain, code) in typed {
            view.keyDown(
                with: try XCTUnwrap(
                    NSEvent.keyEvent(
                        with: .keyDown,
                        location: .zero,
                        modifierFlags: flags,
                        timestamp: 0,
                        windowNumber: 0,
                        context: nil,
                        characters: characters,
                        charactersIgnoringModifiers: plain,
                        isARepeat: false,
                        keyCode: code
                    )
                )
            )
        }
        XCTAssertEqual(
            events,
            [
                ["t": .string("key"), "key": .string("A"), "mods": .array([.string("shift")])],
                ["t": .string("key"), "key": .string("A"), "mods": .array([])],
                ["t": .string("key"), "key": .string("?"), "mods": .array([.string("shift")])],
                ["t": .string("text"), "text": .string("@")],
                ["t": .string("key"), "key": .string("a"), "mods": .array([.string("ctrl")])],
            ]
        )
    }

    func testControlPointerDragsAndButtonsUseDomIds() throws {
        let view = ScreenControlView()
        view.frame = NSRect(x: 0, y: 0, width: 100, height: 100)
        view.enabled = true
        var events: [JSONObject] = []
        view.onInput = { events.append($0) }
        func mouse(
            _ type: NSEvent.EventType,
            x: CGFloat,
            y: CGFloat,
            clickCount: Int = 1
        ) throws -> NSEvent {
            try XCTUnwrap(
                NSEvent.mouseEvent(
                    with: type,
                    location: NSPoint(x: x, y: y),
                    modifierFlags: [],
                    timestamp: 0,
                    windowNumber: 0,
                    context: nil,
                    eventNumber: 1,
                    clickCount: clickCount,
                    pressure: 1
                )
            )
        }
        view.mouseDown(with: try mouse(.leftMouseDown, x: 50, y: 25))
        view.mouseDragged(with: try mouse(.leftMouseDragged, x: 60, y: 25))
        view.mouseUp(with: try mouse(.leftMouseUp, x: 60, y: 25))
        view.rightMouseDown(with: try mouse(.rightMouseDown, x: 50, y: 25))
        view.rightMouseDragged(with: try mouse(.rightMouseDragged, x: 60, y: 25))
        view.rightMouseUp(with: try mouse(.rightMouseUp, x: 60, y: 25))
        view.otherMouseDown(with: try mouse(.otherMouseDown, x: 50, y: 25))
        view.otherMouseDragged(with: try mouse(.otherMouseDragged, x: 60, y: 25))
        view.otherMouseUp(with: try mouse(.otherMouseUp, x: 60, y: 25))
        XCTAssertEqual(
            events.map { "\($0["t"]?.stringValue ?? ""):\($0["button"]?.intValue ?? -1)" },
            [
                "down:0", "move:0", "up:0",
                "down:2", "move:2", "up:2",
                "down:1", "move:1", "up:1",
            ]
        )
        events.removeAll()
        view.mouseDown(with: try mouse(.leftMouseDown, x: 50, y: 25, clickCount: 2))
        view.mouseUp(with: try mouse(.leftMouseUp, x: 50, y: 25, clickCount: 2))
        XCTAssertEqual(events.map { $0["click_count"]?.intValue }, [2, 2])
    }

    func testControlPointerReleasesHeldButtonsWhenTheWindowLosesFocus() throws {
        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 100, height: 100),
            styleMask: [.borderless],
            backing: .buffered,
            defer: true
        )
        window.isReleasedWhenClosed = false
        let view = ScreenControlView()
        view.frame = NSRect(x: 0, y: 0, width: 100, height: 100)
        view.enabled = true
        var events: [JSONObject] = []
        view.onInput = { events.append($0) }
        window.contentView = view
        func mouse(_ type: NSEvent.EventType, x: CGFloat) throws -> NSEvent {
            try XCTUnwrap(
                NSEvent.mouseEvent(
                    with: type,
                    location: NSPoint(x: x, y: 25),
                    modifierFlags: [],
                    timestamp: 0,
                    windowNumber: 0,
                    context: nil,
                    eventNumber: 1,
                    clickCount: 1,
                    pressure: 1
                )
            )
        }
        func loseFocus() {
            NotificationCenter.default.post(name: NSWindow.didResignKeyNotification, object: window)
        }
        func sent() -> [String] {
            defer { events.removeAll() }
            return events.map {
                "\($0["t"]?.stringValue ?? ""):\($0["button"]?.intValue ?? -1)"
                    + "@\($0["x"]?.doubleValue ?? -1),\($0["y"]?.doubleValue ?? -1)"
            }
        }
        view.mouseDown(with: try mouse(.leftMouseDown, x: 50))
        view.mouseDragged(with: try mouse(.leftMouseDragged, x: 75))
        view.rightMouseDown(with: try mouse(.rightMouseDown, x: 75))
        loseFocus()
        XCTAssertEqual(
            sent(),
            ["down:0@0.5,0.75", "move:0@0.75,0.75", "down:2@0.75,0.75",
             "up:0@0.75,0.75", "up:2@0.75,0.75"]
        )
        // A late button event and another loss of focus must not release twice.
        view.mouseUp(with: try mouse(.leftMouseUp, x: 75))
        loseFocus()
        XCTAssertEqual(sent(), [])
        // The host releases buttons when control ends, so nothing is left to send then.
        view.mouseDown(with: try mouse(.leftMouseDown, x: 50))
        view.enabled = false
        loseFocus()
        XCTAssertEqual(sent(), ["down:0@0.5,0.75"])
        view.enabled = true
        view.mouseDown(with: try mouse(.leftMouseDown, x: 50))
        window.contentView = nil
        XCTAssertEqual(sent(), ["down:0@0.5,0.75", "up:0@0.5,0.75"])
    }

    func testControlPointerUsesFittedVideoRectAndIgnoresLetterbox() throws {
        let view = ScreenControlView()
        view.frame = NSRect(x: 0, y: 0, width: 400, height: 400)
        view.videoAspectRatio = 16.0 / 9.0
        view.enabled = true
        var events: [JSONObject] = []
        view.onInput = { events.append($0) }
        func mouse(_ type: NSEvent.EventType, x: CGFloat, y: CGFloat) throws -> NSEvent {
            try XCTUnwrap(
                NSEvent.mouseEvent(
                    with: type,
                    location: NSPoint(x: x, y: y),
                    modifierFlags: [],
                    timestamp: 0,
                    windowNumber: 0,
                    context: nil,
                    eventNumber: 1,
                    clickCount: 1,
                    pressure: 1
                )
            )
        }
        // 400x400 fitted to 16:9 is 400x225 centered vertically at y 87.5...312.5.
        view.mouseDown(with: try mouse(.leftMouseDown, x: 300, y: 200))
        view.mouseUp(with: try mouse(.leftMouseUp, x: 300, y: 200))
        XCTAssertEqual(events.count, 2)
        XCTAssertEqual(events[0]["t"]?.stringValue, "down")
        XCTAssertEqual(events[0]["x"]?.doubleValue ?? -1, 0.75, accuracy: 0.001)
        XCTAssertEqual(events[0]["y"]?.doubleValue ?? -1, 0.5, accuracy: 0.001)

        // A click in the top letterbox bar must not reach the host.
        view.mouseDown(with: try mouse(.leftMouseDown, x: 200, y: 390))
        view.mouseUp(with: try mouse(.leftMouseUp, x: 200, y: 390))
        XCTAssertEqual(events.count, 2)
    }

    func testControlKeyDownDistinguishesForwardDeleteAndBackspace() throws {
        let view = ScreenControlView()
        view.enabled = true
        var events: [JSONObject] = []
        view.onInput = { events.append($0) }
        func key(_ code: UInt16) throws -> NSEvent {
            try XCTUnwrap(
                NSEvent.keyEvent(
                    with: .keyDown,
                    location: .zero,
                    modifierFlags: [],
                    timestamp: 0,
                    windowNumber: 0,
                    context: nil,
                    characters: code == 117 ? "\u{7f}" : "\u{8}",
                    charactersIgnoringModifiers: code == 117 ? "\u{7f}" : "\u{8}",
                    isARepeat: false,
                    keyCode: code
                )
            )
        }
        view.keyDown(with: try key(117))
        view.keyDown(with: try key(51))
        XCTAssertEqual(events.map { $0["key"]?.stringValue }, ["Delete", "Backspace"])
        XCTAssertEqual(events.map { $0["t"]?.stringValue }, ["key", "key"])
    }

    func testClosingComputerWindowCollapsesScreenSession() async throws {
        let bot = sampleBot()
        let (session, connection, directory) = try await makeSession(
            bots: [bot],
            override: sourcesHandler()
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let media = MockScreenMedia()
        let model = ComputerModel(session: session, botID: bot.id, media: media)
        await model.loadSources()
        await model.expand()
        XCTAssertTrue(model.expanded)
        XCTAssertEqual(model.sessionID, "scr_1")
        let presenter = ComputerWindowPresenter()
        presenter.show(model: model)
        let window = try XCTUnwrap(NSApp.windows.first { $0.title == "Computer" })
        window.close()
        let collapsed = await waitUntil {
            !model.expanded && model.sessionID == nil && media.stopped
        }
        XCTAssertTrue(collapsed, "closing the Computer window must collapse the session")
        let closes = await connection.requests.filter { $0.method == "screen.close" }
        XCTAssertEqual(closes.count, 1)
        await session.stop()
    }

    func testNonPermissionUnavailableShowsPlainReason() async throws {
        let bot = sampleBot()
        let (session, _, directory) = try await makeSession(bots: [bot])
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = ComputerModel(session: session, botID: bot.id)
        model.sources = [
            ScreenSourceInfo(
                available: false,
                control: false,
                reason: "screen capture is turned off",
                source: .host,
                status: .unavailable
            ),
            ScreenSourceInfo(
                available: true,
                control: true,
                reason: nil,
                source: .browser,
                status: .available
            ),
        ]
        XCTAssertEqual(model.permissionMessage, "screen capture is turned off")
        await session.stop()
    }

    func testStopBotFailureShowsTypedReason() async throws {
        let bot = sampleBot()
        let message = "could not stop the bot; its turn may still be running"
        let base = sourcesHandler()
        let (session, _, directory) = try await makeSession(
            bots: [bot],
            override: { method, params in
                if method == "screen.stop_bot" {
                    throw ProtocolRPCError(code: "internal", message: message)
                }
                return try await base(method, params)
            }
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let media = MockScreenMedia()
        let model = ComputerModel(session: session, botID: bot.id, media: media)
        await model.loadSources()
        await model.expand()
        model.activity = ComputerActivity(
            tool: "click",
            targetApp: "Finder",
            targetWindow: "Desktop",
            status: "ok"
        )
        await model.stopBot()
        XCTAssertEqual(model.errorMessage, message)
        XCTAssertNotNil(model.activity)
        XCTAssertFalse(model.expanded, "the host has already ended the view")
        XCTAssertNil(model.sessionID)
        XCTAssertTrue(media.stopped)
        let panel = ComputerPanelView(model: model)
        XCTAssertNoThrow(try panel.inspect().find(text: message))
        let expanded = ComputerExpandedView(model: model)
        XCTAssertNoThrow(try expanded.inspect().find(text: message))
        await session.stop()
    }

    func testCollapseRetriesAFailedCloseAndNeverStopsTheBot() async throws {
        let bot = sampleBot()
        let base = sourcesHandler()
        let failures = FailOnce()
        let (session, connection, directory) = try await makeSession(
            bots: [bot],
            override: { method, params in
                if method == "screen.close", await failures.shouldFail() {
                    throw ProtocolRPCError(code: "internal", message: "close failed")
                }
                return try await base(method, params)
            }
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let media = MockScreenMedia()
        let model = ComputerModel(session: session, botID: bot.id, media: media)
        await model.loadSources()
        await model.expand()
        await model.toggleControl()
        let closed = await model.collapse()
        XCTAssertTrue(closed)
        XCTAssertFalse(model.expanded)
        XCTAssertNil(model.sessionID)
        XCTAssertFalse(model.controlOn)
        XCTAssertTrue(media.stopped)
        let requests = await connection.requests
        XCTAssertEqual(requests.filter { $0.method == "screen.close" }.count, 2)
        XCTAssertFalse(requests.contains { $0.method == "screen.stop_bot" })
        await session.stop()
    }

    func testCollapseKeepsSessionWhenCloseFailsTwice() async throws {
        let bot = sampleBot()
        let base = sourcesHandler()
        let (session, _, directory) = try await makeSession(
            bots: [bot],
            override: { method, params in
                if method == "screen.close" {
                    throw ProtocolRPCError(code: "internal", message: "failed")
                }
                return try await base(method, params)
            }
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let media = MockScreenMedia()
        let model = ComputerModel(session: session, botID: bot.id, media: media)
        await model.loadSources()
        await model.expand()
        let closed = await model.collapse()
        XCTAssertFalse(closed)
        XCTAssertTrue(model.expanded)
        XCTAssertEqual(model.sessionID, "scr_1")
        XCTAssertNotNil(model.errorMessage)
        await session.stop()
    }

    func testExpandShowsCaptureStartFailureAndStaysCollapsed() async throws {
        let bot = sampleBot()
        for (code, message) in [
            ("needs_permission", "Screen Recording permission is needed to view this Mac"),
            ("not_available", "the display is asleep"),
        ] {
            let base = sourcesHandler()
            let (session, _, directory) = try await makeSession(
                bots: [bot],
                override: { method, params in
                    if method == "screen.open" {
                        throw ProtocolRPCError(code: code, message: message)
                    }
                    return try await base(method, params)
                }
            )
            defer { try? FileManager.default.removeItem(at: directory) }
            let media = MockScreenMedia()
            let model = ComputerModel(session: session, botID: bot.id, media: media)
            await model.loadSources()
            let panel = ComputerPanelView(model: model)
            await model.expand()
            XCTAssertFalse(model.expanded)
            XCTAssertNil(model.sessionID)
            XCTAssertFalse(media.started)
            XCTAssertEqual(model.errorMessage, message)
            XCTAssertNoThrow(try panel.inspect().find(text: message))
            await model.refreshSnapshot()
            XCTAssertEqual(
                model.errorMessage,
                message,
                "a successful snapshot poll must not clear an expand error"
            )
            await session.stop()
        }
    }

    func testExpandShowsFallbackReasonAndOpensVideoAfterLinkReturns() async throws {
        let bot = sampleBot()
        let (session, connection, directory) = try await makeSession(
            bots: [bot],
            override: sourcesHandler()
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let reason =
            "Live screen video is unavailable while connected over the WebSocket fallback. Retrying sevn-link…"
        await connection.setLiveVideoUnavailableReason(reason)
        let media = MockScreenMedia()
        let model = ComputerModel(session: session, botID: bot.id, media: media)
        await model.loadSources()
        XCTAssertEqual(model.liveVideoUnavailableMessage, reason)
        let panel = ComputerPanelView(model: model)
        XCTAssertNoThrow(try panel.inspect().find(text: reason))
        await model.expand()
        XCTAssertFalse(model.expanded)
        XCTAssertNil(model.sessionID)
        XCTAssertFalse(media.started)
        XCTAssertEqual(model.errorMessage, reason)

        await connection.setLiveVideoUnavailableReason(nil)
        await model.refreshSnapshot()
        XCTAssertNil(model.liveVideoUnavailableMessage)
        await model.expand()
        XCTAssertTrue(model.expanded)
        XCTAssertEqual(model.sessionID, "scr_1")
        XCTAssertTrue(media.started)
        await session.stop()
    }

    func testSnapshotFailureShowsReasonAndClearsThumbnail() async throws {
        let bot = sampleBot()
        let base = sourcesHandler()
        let (session, _, directory) = try await makeSession(
            bots: [bot],
            override: { method, params in
                if method == "screen.snapshot" {
                    throw ProtocolRPCError(
                        code: "not_available",
                        message: "screen capture is turned off"
                    )
                }
                return try await base(method, params)
            }
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = ComputerModel(session: session, botID: bot.id)
        await model.loadSources()
        model.thumbnail = Data([0xff, 0xd8, 0xff])
        await model.refreshSnapshot()
        XCTAssertNil(model.thumbnail, "a failed snapshot must not keep a placeholder")
        XCTAssertEqual(model.errorMessage, "screen capture is turned off")
        let panel = ComputerPanelView(model: model)
        XCTAssertNoThrow(try panel.inspect().find(text: "screen capture is turned off"))
        await session.stop()
    }

    func testExpandedPollingRefreshesTransportWithoutSnapshotRequests() async throws {
        let bot = sampleBot()
        let (session, connection, directory) = try await makeSession(
            bots: [bot],
            override: sourcesHandler()
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let media = MockScreenMedia()
        let model = ComputerModel(session: session, botID: bot.id, media: media)
        await model.loadSources()
        await model.refreshSnapshot()
        let snapshotsCollapsed = await connection.requests.filter {
            $0.method == "screen.snapshot"
        }.count
        XCTAssertGreaterThan(snapshotsCollapsed, 0, "collapsed panel polls thumbnails")

        await model.expand()
        XCTAssertTrue(model.expanded)
        XCTAssertTrue(media.started)
        let snapshotsBefore = await connection.requests.filter {
            $0.method == "screen.snapshot"
        }.count
        await connection.setLiveVideoUnavailableReason("fallback while expanded")
        for _ in 0..<3 {
            await model.refreshSnapshot()
        }
        let snapshotsAfter = await connection.requests.filter {
            $0.method == "screen.snapshot"
        }.count
        XCTAssertEqual(
            snapshotsAfter,
            snapshotsBefore,
            "expanded live video must not request snapshots"
        )
        XCTAssertEqual(
            model.liveVideoUnavailableMessage,
            "fallback while expanded",
            "expanded polling still refreshes transport availability"
        )
        await model.collapse()
        await model.refreshSnapshot()
        let snapshotsAfterCollapse = await connection.requests.filter {
            $0.method == "screen.snapshot"
        }.count
        XCTAssertGreaterThan(
            snapshotsAfterCollapse,
            snapshotsAfter,
            "thumbnail polling resumes after collapse"
        )
        await session.stop()
    }

    func testCollapseWhileExpandInFlightClosesLateSession() async throws {
        let bot = sampleBot()
        let base = sourcesHandler()
        let (started, startedContinuation) = AsyncStream.makeStream(of: Void.self)
        let (release, releaseContinuation) = AsyncStream.makeStream(of: Void.self)
        let (session, connection, directory) = try await makeSession(
            bots: [bot],
            override: { method, params in
                if method == "screen.open" {
                    startedContinuation.yield()
                    var iterator = release.makeAsyncIterator()
                    _ = await iterator.next()
                    return encodedObject(
                        ScreenOpenResult(
                            session_id: "scr_late",
                            signal: ScreenSignal(
                                mode: .view,
                                session_id: "scr_late",
                                source: .host
                            )
                        )
                    )
                }
                return try await base(method, params)
            }
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let media = MockScreenMedia()
        let model = ComputerModel(session: session, botID: bot.id, media: media)
        await model.loadSources()
        let expanding = Task { await model.expand() }
        var iterator = started.makeAsyncIterator()
        let began = await iterator.next()
        XCTAssertNotNil(began)
        let closed = await model.collapse()
        XCTAssertTrue(closed)
        releaseContinuation.yield()
        await expanding.value
        let closes = await connection.requests.filter { $0.method == "screen.close" }
        XCTAssertEqual(closes.count, 1)
        XCTAssertEqual(closes.first?.params["session_id"]?.stringValue, "scr_late")
        XCTAssertFalse(model.expanded)
        XCTAssertNil(model.sessionID)
        XCTAssertFalse(media.started)
        await session.stop()
    }

    func testReconnectWhileExpandInFlightClosesTheOpenedSession() async throws {
        let bot = sampleBot()
        let base = sourcesHandler()
        let (started, startedContinuation) = AsyncStream.makeStream(of: Void.self)
        let (release, releaseContinuation) = AsyncStream.makeStream(of: Void.self)
        let (session, connection, directory) = try await makeSession(
            bots: [bot],
            override: { method, params in
                if method == "screen.open" {
                    startedContinuation.yield()
                    var iterator = release.makeAsyncIterator()
                    _ = await iterator.next()
                }
                return try await base(method, params)
            }
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let media = MockScreenMedia()
        let model = ComputerModel(session: session, botID: bot.id, media: media)
        await model.loadSources()
        let welcomes = session.welcomeCount
        let expanding = Task { await model.expand() }
        var iterator = started.makeAsyncIterator()
        _ = await iterator.next()
        await connection.emit(.welcome(Welcome(caps: [], host_seq: 0, proto: 1)))
        let reconnected = await waitUntil { session.welcomeCount > welcomes }
        XCTAssertTrue(reconnected)
        releaseContinuation.yield()
        await expanding.value
        let closes = await connection.requests.filter { $0.method == "screen.close" }
        XCTAssertEqual(closes.map { $0.params["session_id"]?.stringValue }, ["scr_1"])
        assertViewEnded(model, "disconnected")
        XCTAssertFalse(media.started)
        await session.stop()
    }

    func testSourceSwitchWhileExpandInFlightClosesLateSession() async throws {
        let bot = sampleBot()
        let base = sourcesHandler()
        let (started, startedContinuation) = AsyncStream.makeStream(of: Void.self)
        let (release, releaseContinuation) = AsyncStream.makeStream(of: Void.self)
        let (session, connection, directory) = try await makeSession(
            bots: [bot],
            override: { method, params in
                if method == "screen.open" {
                    startedContinuation.yield()
                    var iterator = release.makeAsyncIterator()
                    _ = await iterator.next()
                    return encodedObject(
                        ScreenOpenResult(
                            session_id: "scr_late",
                            signal: ScreenSignal(
                                mode: .view,
                                session_id: "scr_late",
                                source: .host
                            )
                        )
                    )
                }
                return try await base(method, params)
            }
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let media = MockScreenMedia()
        let model = ComputerModel(session: session, botID: bot.id, media: media)
        await model.loadSources()
        let expanding = Task { await model.expand() }
        var iterator = started.makeAsyncIterator()
        let began = await iterator.next()
        XCTAssertNotNil(began)
        await model.select(.browser)
        XCTAssertEqual(model.selectedSource, .browser)
        releaseContinuation.yield()
        await expanding.value
        let closes = await connection.requests.filter { $0.method == "screen.close" }
        XCTAssertEqual(closes.count, 1)
        XCTAssertEqual(closes.first?.params["session_id"]?.stringValue, "scr_late")
        XCTAssertFalse(model.expanded)
        XCTAssertNil(model.sessionID)
        XCTAssertFalse(media.started)
        await session.stop()
    }

    func testSessionStopAndDisconnectClearScreenIndicatorState() async throws {
        let bot = sampleBot()
        let (session, connection, directory) = try await makeSession(bots: [bot])
        defer { try? FileManager.default.removeItem(at: directory) }
        let screenPayload: JSONObject = [
            "session_id": .string("scr_1"),
            "bot_id": .string(bot.id),
            "source": .string("host"),
            "mode": .string("view"),
            "control": .bool(true),
            "open": .bool(true),
        ]
        let actionPayload: JSONObject = [
            "bot_id": .string(bot.id),
            "tool": .string("click"),
            "target_app": .string("Notes"),
            "target_window": .string("Window"),
            "result_status": .string("ok"),
        ]
        await connection.emitEvent(seq: 1, kind: "screen.session", data: screenPayload)
        await connection.emitEvent(seq: 2, kind: "computer.action", data: actionPayload)
        let seen = await waitUntil {
            session.screenSessions["scr_1"] != nil && session.computerActivity[bot.id] != nil
        }
        XCTAssertTrue(seen)
        await connection.emitStatus(.reconnecting)
        let cleared = await waitUntil {
            session.screenSessions.isEmpty && session.computerActivity.isEmpty
        }
        XCTAssertTrue(cleared, "a disconnect must clear stale indicator and activity state")
        await connection.emitStatus(.connected)
        await connection.emitEvent(
            seq: 3,
            kind: "screen.session",
            data: { var next = screenPayload; next["session_id"] = .string("scr_2"); return next }()
        )
        let seenAgain = await waitUntil { session.screenSessions["scr_2"] != nil }
        XCTAssertTrue(seenAgain)
        await session.stop()
        XCTAssertTrue(session.screenSessions.isEmpty)
        XCTAssertTrue(session.computerActivity.isEmpty)
    }

    private func makeControlledView(
        bot: BotRecord,
        override: FakeConnection.Handler? = nil
    ) async throws -> (ComputerModel, Session, FakeConnection, MockScreenMedia, URL) {
        let (session, connection, directory) = try await makeSession(
            bots: [bot],
            override: override ?? sourcesHandler()
        )
        let media = MockScreenMedia()
        let model = ComputerModel(session: session, botID: bot.id, media: media)
        await model.loadSources()
        await model.expand()
        await model.toggleControl()
        try media.deliverFrame()
        let shown = await waitUntil { model.latestFrame != nil }
        XCTAssertTrue(shown)
        XCTAssertTrue(model.controlOn)
        return (model, session, connection, media, directory)
    }

    private func screenEvent(_ sessionID: String, bot: BotRecord, open: Bool) -> JSONObject {
        [
            "session_id": .string(sessionID),
            "bot_id": .string(bot.id),
            "source": .string("host"),
            "mode": .string("view"),
            "control": .bool(open),
            "open": .bool(open),
        ]
    }

    private func assertViewEnded(_ model: ComputerModel, _ message: String) {
        XCTAssertFalse(model.expanded)
        XCTAssertFalse(model.controlOn)
        XCTAssertNil(model.sessionID)
        XCTAssertNil(model.latestFrame)
        XCTAssertEqual(model.errorMessage?.contains(message), true, model.errorMessage ?? "nil")
    }

    func testViewEndedByTheHostLeavesControl() async throws {
        let bot = sampleBot()
        let (model, session, connection, media, directory) = try await makeControlledView(bot: bot)
        defer { try? FileManager.default.removeItem(at: directory) }
        for (seq, id) in ["scr_1", "scr_other"].enumerated() {
            await connection.emitEvent(
                seq: seq + 1,
                kind: "screen.session",
                data: screenEvent(id, bot: bot, open: true)
            )
        }
        let listed = await waitUntil { session.screenSessions.count == 2 }
        XCTAssertTrue(listed)
        await connection.emitEvent(
            seq: 3,
            kind: "screen.session",
            data: screenEvent("scr_other", bot: bot, open: false)
        )
        let otherEnded = await waitUntil { session.screenSessions.count == 1 }
        XCTAssertTrue(otherEnded)
        XCTAssertTrue(model.controlOn, "another client's view ending must not end this one")
        await connection.emitEvent(
            seq: 4,
            kind: "screen.session",
            data: screenEvent("scr_1", bot: bot, open: false)
        )
        let ended = await waitUntil { !model.expanded }
        XCTAssertTrue(ended)
        assertViewEnded(model, "The screen view ended")
        try media.deliverFrame()
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertNil(model.latestFrame, "a late frame must not reappear")
        await session.stop()
    }

    func testReconnectEndsTheViewAndRestoresTheIndicator() async throws {
        let bot = sampleBot()
        let base = sourcesHandler()
        let (model, session, connection, _, directory) = try await makeControlledView(
            bot: bot,
            override: { method, params in
                guard method == "system.info" else { return try await base(method, params) }
                return encodedObject(
                    SystemInfoResult(
                        caps: SystemCaps(allow_all: false),
                        host_id: "host_1",
                        host_pubkey_fp: "fp",
                        proto: 1,
                        screen_sessions: [
                            ActiveScreenSession(
                                bot_id: bot.id,
                                control: true,
                                mode: .control,
                                session_id: "scr_web",
                                source: .host
                            )
                        ],
                        session_scope: "owner",
                        version: "0"
                    )
                )
            }
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        XCTAssertNotNil(
            session.screenSessions["scr_web"],
            "a view that was open before the app started must show"
        )
        await connection.emitStatus(.reconnecting)
        let ended = await waitUntil { !model.expanded }
        XCTAssertTrue(ended)
        assertViewEnded(model, "disconnected")
        XCTAssertTrue(session.screenSessions.isEmpty)
        await connection.emit(.welcome(Welcome(caps: [], host_seq: 0, proto: 1)))
        let restored = await waitUntil { session.screenSessions["scr_web"] != nil }
        XCTAssertTrue(restored, "someone still controls this Mac, so the indicator must return")
        XCTAssertEqual(session.screenSessions["scr_web"]?["control"]?.boolValue, true)
        await session.stop()
    }

    func testNewWelcomeWithoutADisconnectEndsTheView() async throws {
        let bot = sampleBot()
        let (model, session, connection, _, directory) = try await makeControlledView(bot: bot)
        defer { try? FileManager.default.removeItem(at: directory) }
        await connection.emit(.welcome(Welcome(caps: [], host_seq: 0, proto: 1)))
        let ended = await waitUntil { !model.expanded }
        XCTAssertTrue(ended, "a switch to another transport drops the view on the host")
        assertViewEnded(model, "disconnected")
        await session.stop()
    }

    func testClosingOrStoppingHereIsNotReportedAsALostView() async throws {
        let bot = sampleBot()
        let base = sourcesHandler()
        for method in ["screen.close", "screen.stop_bot"] {
            let (started, startedContinuation) = AsyncStream.makeStream(of: Void.self)
            let (release, releaseContinuation) = AsyncStream.makeStream(of: Void.self)
            let (model, session, connection, _, directory) = try await makeControlledView(
                bot: bot,
                override: { called, params in
                    if called == method {
                        startedContinuation.yield()
                        var iterator = release.makeAsyncIterator()
                        _ = await iterator.next()
                    }
                    return try await base(called, params)
                }
            )
            defer { try? FileManager.default.removeItem(at: directory) }
            await connection.emitEvent(
                seq: 1,
                kind: "screen.session",
                data: screenEvent("scr_1", bot: bot, open: true)
            )
            let listed = await waitUntil { !session.screenSessions.isEmpty }
            XCTAssertTrue(listed)
            let ending = Task {
                if method == "screen.close" { await model.collapse() } else { await model.stopBot() }
            }
            var iterator = started.makeAsyncIterator()
            _ = await iterator.next()
            await connection.emitEvent(
                seq: 2,
                kind: "screen.session",
                data: screenEvent("scr_1", bot: bot, open: false)
            )
            let ended = await waitUntil { !model.expanded }
            XCTAssertTrue(ended)
            releaseContinuation.yield()
            await ending.value
            XCTAssertNil(model.errorMessage, method)
            await session.stop()
        }
    }

    func testQueuedInputKeepsItsOrderAndMergesMovement() async throws {
        let bot = sampleBot()
        let base = sourcesHandler()
        let (model, session, connection, _, directory) = try await makeControlledView(
            bot: bot,
            override: { method, params in
                // A slow link: the first request takes the longest.
                if method == "screen.input" {
                    let kind = params["event"]?.objectValue?["t"]?.stringValue
                    try await Task.sleep(for: .milliseconds(kind == "down" ? 60 : 1))
                }
                return try await base(method, params)
            }
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        func pointer(_ kind: String, _ x: Double) -> JSONObject {
            ["t": .string(kind), "x": .double(x), "y": .double(0.5), "button": .int(0)]
        }
        func wheel(_ dy: Double) -> JSONObject {
            ["t": .string("wheel"), "x": .double(0.5), "y": .double(0.5), "dx": .double(0),
             "dy": .double(dy)]
        }
        for event in [
            pointer("down", 0.1), pointer("move", 0.2), pointer("move", 0.3), pointer("up", 0.3),
            wheel(30), wheel(12), wheel(9_990),
            ["t": .string("key"), "key": .string("a"), "mods": .array([])],
            ["t": .string("key"), "key": .string("a"), "mods": .array([])],
        ] as [JSONObject] {
            model.enqueueInput(event)
        }
        for _ in 0..<300 {
            let sent = await connection.requests.filter { $0.method == "screen.input" }.count
            if sent >= 6 { break }
            try await Task.sleep(for: .milliseconds(10))
        }
        let events = await connection.requests.filter { $0.method == "screen.input" }
            .compactMap { $0.params["event"]?.objectValue }
        XCTAssertEqual(
            events.map { $0["t"]?.stringValue ?? "" },
            ["down", "move", "up", "wheel", "key", "key"]
        )
        XCTAssertEqual(events[1]["x"]?.doubleValue, 0.3)
        XCTAssertEqual(events[3]["dy"]?.doubleValue, 10_000)
        await session.stop()
    }

    func testPermissionsFallback() async throws {
        let bot = sampleBot()
        let (session, _, directory) = try await makeSession(
            bots: [bot],
            override: sourcesHandler(hostStatus: .needsPermission)
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = ComputerModel(session: session, botID: bot.id)
        await model.loadSources()
        let message = try XCTUnwrap(model.permissionMessage)
        XCTAssertTrue(message.contains("Screen Recording permission"), message)
        let panel = ComputerPanelView(model: model)
        XCTAssertNoThrow(try panel.inspect().find(text: message))
        await session.stop()
    }
}

private actor FailOnce {
    private var failed = false

    func shouldFail() -> Bool {
        defer { failed = true }
        return !failed
    }
}
