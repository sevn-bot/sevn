import A2UICore
import AppKit
import SevnContracts
import SevnKit
@testable import SevnUI
import SwiftUI
import ViewInspector
import XCTest

@MainActor
final class GenUITests: XCTestCase {
    private func makeEngine(
        messages: [JSONObject],
        update: [JSONObject] = []
    ) -> GenUIEngine {
        let engine = GenUIEngine()
        engine.load(messages: messages)
        if !update.isEmpty {
            engine.apply(messages: update)
        }
        return engine
    }

    private func windowMessages(
        surfaceID: String = "s1",
        component: JSONObject
    ) -> [JSONObject] {
        [
            [
                "version": .string("v0.9"),
                "createSurface": .object([
                    "surfaceId": .string(surfaceID),
                    "catalogId": .string(
                        "https://a2ui.org/specification/v0_9/catalogs/basic/catalog.json"
                    ),
                ]),
            ],
            [
                "version": .string("v0.9"),
                "updateComponents": .object([
                    "surfaceId": .string(surfaceID),
                    "components": .array([.object(component)]),
                ]),
            ],
        ]
    }

    func testCatalogRenders() throws {
        let golden = try fixtureMessages("p1-form")
        let engine = makeEngine(messages: golden.messages)
        let snapshot = engine.snapshot()
        XCTAssertEqual(snapshot.surfaceIDs, ["p1-form"])
        XCTAssertTrue(snapshot.errors.isEmpty, snapshot.errors.joined(separator: "\n"))
        XCTAssertTrue(snapshot.hierarchy.contains("Email"), snapshot.hierarchy)
        XCTAssertTrue(snapshot.hierarchy.contains("Plan"), snapshot.hierarchy)
        XCTAssertTrue(snapshot.hierarchy.contains("Submit"), snapshot.hierarchy)
        XCTAssertTrue(snapshot.hierarchy.contains("ChoicePicker"), snapshot.hierarchy)
        XCTAssertTrue(snapshot.hierarchy.contains("DateTimeInput"), snapshot.hierarchy)
        let host = NSHostingView(rootView: GenUIView(engine: engine).frame(width: 600, height: 500))
        host.frame = NSRect(x: 0, y: 0, width: 600, height: 500)
        host.layoutSubtreeIfNeeded()
        XCTAssertGreaterThan(host.fittingSize.width, 0)
    }

    func testSecretFieldIsSecureAndSubmitsViaSecretSubmit() async throws {
        let golden = try fixtureMessages("p3-secret")
        let engine = makeEngine(messages: golden.messages)
        let snapshot = engine.snapshot()
        XCTAssertTrue(snapshot.hierarchy.contains("OpenCode API key"), snapshot.hierarchy)
        XCTAssertTrue(snapshot.hierarchy.contains("Stored securely, never shown to your bot"))

        let canary = "canary-\(UUID().uuidString)"
        var submittedName = ""
        var submittedValue = ""
        var submittedRequest = ""
        engine.onSecret = { request, name, value, _ in
            submittedRequest = request
            submittedName = name
            submittedValue = value
        }
        var actionPayloads: [JSONObject] = []
        engine.onAction = { action in actionPayloads.append(action.data) }
        let submitted = await engine.submitSecret(
            surfaceID: "p3-secret",
            name: "opencode_api_key",
            value: canary,
            requestID: "p3-secret"
        )
        XCTAssertTrue(submitted)
        XCTAssertEqual(submittedRequest, "p3-secret")
        XCTAssertEqual(submittedName, "opencode_api_key")
        XCTAssertEqual(submittedValue, canary)
        XCTAssertTrue(actionPayloads.isEmpty, "secret.submit must not emit a ui.action")
        XCTAssertTrue(engine.actions.isEmpty)
        let log = engine.logLines.joined(separator: "\n")
        XCTAssertTrue(log.contains("secret.submit «redacted»"), log)
        XCTAssertFalse(log.contains(canary))
        XCTAssertFalse(JSONValue.object(engine.currentDataModel()).canonicalString.contains(canary))
        XCTAssertFalse(engine.snapshot().hierarchy.contains(canary))

        // A rejected secret is reported as failure, never as Saved.
        let failing = GenUIEngine()
        failing.load(messages: golden.messages)
        failing.onSecret = { _, _, _, _ in
            throw ProtocolRPCError(code: "forbidden", message: "nope")
        }
        let failed = await failing.submitSecret(
            surfaceID: "p3-secret",
            name: "opencode_api_key",
            value: canary,
            requestID: "p3-secret"
        )
        XCTAssertFalse(failed)
        XCTAssertTrue(failing.actions.isEmpty)
        XCTAssertFalse(failing.errors.isEmpty)
        XCTAssertFalse(failing.logLines.joined(separator: "\n").contains(canary))
        XCTAssertFalse(failing.errors.joined(separator: "\n").contains(canary))

        // Submitting through the session sends the value only to secret.submit and never
        // persists it in the GRDB event log.
        let (eventLog, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let base = snapshotHandler()
        let connection = FakeConnection { method, params in
            if method == "secret.submit" {
                let request = params["request_id"]?.stringValue ?? ""
                return encodedObject(Receipt(name: "opencode_api_key", request_id: request, status: "saved"))
            }
            return try await base(method, params)
        }
        let session = Session(connection: connection, eventLog: eventLog)
        try await session.start()
        let receipt = try await session.submitSecret(
            requestID: submittedRequest,
            value: submittedValue
        )
        XCTAssertEqual(receipt.status, "saved")
        let submittedRequests = await connection.requests.filter { $0.method == "secret.submit" }
        XCTAssertEqual(submittedRequests.count, 1)
        XCTAssertEqual(submittedRequests.first?.params["request_id"]?.stringValue, "p3-secret")
        await connection.emitEvent(
            seq: 1,
            kind: "secret.saved",
            data: ["name": .string("opencode_api_key"), "status": .string("saved")]
        )
        let saved = await waitUntil { session.secretReceipts["opencode_api_key"] == "saved" }
        XCTAssertTrue(saved)
        let events = try eventLog.events()
        XCTAssertFalse(events.contains { $0.data.canonicalStringContains(canary) })
        let sqlite = try FileManager.default.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil)
            .filter { $0.pathExtension == "sqlite" }
        for file in sqlite {
            let dump = String(decoding: try Data(contentsOf: file), as: UTF8.self)
            XCTAssertFalse(dump.contains(canary), "secret value leaked into \(file.lastPathComponent)")
        }
        await session.stop()

        // The SecureField clears its value once submitted.
        var received: [String] = []
        let input = SecretFieldInputModel()
        input.value = canary
        let field = SecretFieldCardView(
            name: "opencode_api_key",
            label: "OpenCode API key",
            onSubmit: { value in
                received.append(value)
                return true
            }
        )
        XCTAssertNoThrow(try field.inspect().find(ViewType.SecureField.self))
        let taken = input.takeAndClear()
        XCTAssertEqual(taken, canary)
        XCTAssertEqual(input.value, "")
        received.append(taken)
        XCTAssertEqual(received, [canary])
    }

    func testSecretRotateCarriesNewRequestIDIntoSubmit() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let secret = SecretMetadata(
            kind: "api_key",
            name: "opencode_api_key",
            owner_id: "host",
            scope: "host",
            used_by: []
        )
        let base = snapshotHandler()
        let connection = FakeConnection { method, params in
            if method == "secrets.list" {
                return encodedObject(SecretsListResult(secrets: [secret]))
            }
            if method == "secrets.rotate" {
                return encodedObject(
                    Receipt(name: "opencode_api_key", request_id: "sr_rotated", status: "pending")
                )
            }
            if method == "secret.submit" {
                let request = params["request_id"]?.stringValue ?? ""
                return encodedObject(
                    Receipt(name: "opencode_api_key", request_id: request, status: "saved")
                )
            }
            return try await base(method, params)
        }
        let session = Session(connection: connection, eventLog: log)
        try await session.start()
        let model = SecretsModel(session: session)
        let requestID = await model.rotate(secret)
        XCTAssertEqual(requestID, "sr_rotated")
        XCTAssertEqual(model.pendingRotations[secret.secretKey], "sr_rotated")
        let canary = "canary-\(UUID().uuidString)"
        let saved = await model.submitRotation(secret, value: canary)
        XCTAssertTrue(saved)
        XCTAssertNil(model.pendingRotations[secret.secretKey])
        let submits = await connection.requests.filter { $0.method == "secret.submit" }
        XCTAssertEqual(submits.count, 1)
        XCTAssertEqual(submits.first?.params["request_id"]?.stringValue, "sr_rotated")
        await session.stop()

        // Surface Replace rotates first, then submits the new value with the fresh request id.
        let engine = GenUIEngine()
        var maintainCalls: [(String, String)] = []
        engine.onSecretMaintain = { action, name, _, _ in
            maintainCalls.append((action, name))
            return "sr_surface_rotated"
        }
        var submittedRequest = ""
        engine.onSecret = { request, _, _, _ in
            submittedRequest = request
        }
        let outcome = await engine.maintainSecret(
            action: "rotate",
            name: "opencode_api_key",
            scope: "host",
            ownerID: "host"
        )
        XCTAssertEqual(outcome, .rotated(requestID: "sr_surface_rotated"))
        XCTAssertEqual(maintainCalls.count, 1)
        XCTAssertEqual(maintainCalls.first?.0, "rotate")
        let submitted = await engine.submitSecret(
            surfaceID: "p3-secret",
            name: "opencode_api_key",
            value: canary,
            requestID: "sr_surface_rotated"
        )
        XCTAssertTrue(submitted)
        XCTAssertEqual(submittedRequest, "sr_surface_rotated")
        XCTAssertTrue(engine.actions.isEmpty)
        XCTAssertFalse(engine.logLines.joined(separator: "\n").contains(canary))
    }

    func testSecretRotationKeysIncludeScopeAndOwner() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let hostSecret = SecretMetadata(
            kind: "api_key",
            name: "shared_key",
            owner_id: "host",
            scope: "host",
            used_by: []
        )
        let botSecret = SecretMetadata(
            kind: "api_key",
            name: "shared_key",
            owner_id: "bot_1",
            scope: "bot",
            used_by: ["bot_1"]
        )
        let base = snapshotHandler()
        let connection = FakeConnection { method, params in
            if method == "secrets.list" {
                return encodedObject(SecretsListResult(secrets: [hostSecret, botSecret]))
            }
            if method == "secrets.rotate" {
                let scope = params["scope"]?.stringValue ?? ""
                let owner = params["owner_id"]?.stringValue ?? ""
                return encodedObject(
                    Receipt(name: "shared_key", request_id: "sr_\(scope)_\(owner)", status: "pending")
                )
            }
            if method == "secret.submit" {
                let request = params["request_id"]?.stringValue ?? ""
                return encodedObject(
                    Receipt(name: "shared_key", request_id: request, status: "saved")
                )
            }
            return try await base(method, params)
        }
        let session = Session(connection: connection, eventLog: log)
        try await session.start()
        let model = SecretsModel(session: session)
        await model.load()
        XCTAssertEqual(Set(model.secrets.map { $0.secretKey }).count, 2)
        let hostRequest = await model.rotate(hostSecret)
        let botRequest = await model.rotate(botSecret)
        XCTAssertEqual(hostRequest, "sr_host_host")
        XCTAssertEqual(botRequest, "sr_bot_bot_1")
        XCTAssertEqual(model.pendingRotations[hostSecret.secretKey], "sr_host_host")
        XCTAssertEqual(model.pendingRotations[botSecret.secretKey], "sr_bot_bot_1")
        let canary = "canary-\(UUID().uuidString)"
        let hostSaved = await model.submitRotation(hostSecret, value: canary)
        let botSaved = await model.submitRotation(botSecret, value: canary)
        XCTAssertTrue(hostSaved)
        XCTAssertTrue(botSaved)
        XCTAssertTrue(model.pendingRotations.isEmpty)
        let submits = await connection.requests.filter { $0.method == "secret.submit" }
        XCTAssertEqual(
            submits.map { $0.params["request_id"]?.stringValue },
            ["sr_host_host", "sr_bot_bot_1"]
        )
        await session.stop()
    }

    func testAssistCardFinishesBrowserAssist() async throws {
        let surfaceID = "browser-assist-asst_1"
        let messages = windowMessages(
            surfaceID: surfaceID,
            component: [
                "id": .string("root"),
                "component": .string("sevn.AssistCard"),
                "prompt": .string("Log in to the site"),
            ]
        )
        let engine = makeEngine(messages: messages)
        let snapshot = engine.snapshot()
        XCTAssertTrue(snapshot.hierarchy.contains("Log in to the site"), snapshot.hierarchy)
        XCTAssertTrue(snapshot.hierarchy.contains("Done"), snapshot.hierarchy)
        var actions: [GenUIAction] = []
        engine.onAction = { actions.append($0) }
        let context = GenUICatalogContext()
        context.engine = engine
        context.surfaceID = surfaceID
        let node = Node(
            id: "root",
            type: "sevn_AssistCard",
            properties: ["prompt": "Log in to the site"]
        )
        let card = SevnAssistCardView(node: node, context: context)
        XCTAssertNoThrow(try card.inspect().find(text: "Log in to the site"))
        XCTAssertNoThrow(try card.inspect().find(button: "Done").tap())
        XCTAssertEqual(actions.count, 1)
        XCTAssertEqual(actions.first?.action, "browser.assist.done")
        XCTAssertEqual(actions.first?.surfaceID, surfaceID)
        XCTAssertEqual(actions.first?.data["assist_id"]?.stringValue, "asst_1")

        let (eventLog, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let base = snapshotHandler()
        let connection = FakeConnection { method, params in
            if method == "browser.assist.done" {
                XCTAssertEqual(params["assist_id"]?.stringValue, "asst_1")
                return encodedObject(BrowserAssistDoneResult(done: true))
            }
            return try await base(method, params)
        }
        let session = Session(connection: connection, eventLog: eventLog)
        try await session.start()
        let result = try await session.calls.browserAssistDone(assistID: "asst_1")
        XCTAssertTrue(result.done)
        await session.stop()
    }

    func testSecretFieldShowsCancelDuringRotation() throws {
        var cancelled = false
        let field = SecretFieldCardView(
            name: "opencode_api_key",
            label: "New value for opencode_api_key",
            kind: "api_key",
            isSaved: false,
            onSubmit: { _ in true },
            onCancel: { cancelled = true }
        )
        XCTAssertNoThrow(try field.inspect().find(button: "Cancel").tap())
        XCTAssertTrue(cancelled)

        var oauthCancelled = false
        let oauth = SecretFieldCardView(
            name: "oauth_secret",
            label: "Sign in",
            link: "https://example.test/auth",
            kind: "oauth",
            isSaved: false,
            onSubmit: { _ in true },
            onCancel: { oauthCancelled = true }
        )
        XCTAssertNoThrow(try oauth.inspect().find(button: "Cancel").tap())
        XCTAssertTrue(oauthCancelled)
    }

    func testSameSizedSurfaceReplacementReloadsContent() throws {
        let first = windowMessages(component: [
            "id": .string("root"),
            "component": .string("Text"),
            "text": .string("First state"),
        ])
        let second = windowMessages(component: [
            "id": .string("root"),
            "component": .string("Text"),
            "text": .string("Second state"),
        ])
        let engine = makeEngine(messages: first)
        XCTAssertTrue(engine.snapshot().hierarchy.contains("First state"))
        engine.load(messages: second)
        XCTAssertFalse(engine.snapshot().hierarchy.contains("First state"))
        XCTAssertTrue(engine.snapshot().hierarchy.contains("Second state"))
    }

    func testAssistCardRoutesToEnvironmentSurfaceID() throws {
        let engine = GenUIEngine()
        var actions: [GenUIAction] = []
        engine.onAction = { actions.append($0) }
        let context = GenUICatalogContext()
        context.engine = engine
        context.surfaceID = "browser-assist-first"
        let node = Node(
            id: "root",
            type: "sevn_AssistCard",
            properties: ["prompt": "Continue in browser"]
        )
        let card = SevnAssistCardView(node: node, context: context)
            .environment(\.sevnSurfaceID, "browser-assist-second")
        let host = NSHostingView(rootView: card.frame(width: 300, height: 120))
        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 300, height: 120),
            styleMask: [.titled],
            backing: .buffered,
            defer: false
        )
        defer { window.orderOut(nil) }
        window.contentView = host
        window.makeKeyAndOrderFront(nil)
        host.layoutSubtreeIfNeeded()
        RunLoop.main.run(until: Date().addingTimeInterval(0.2))
        func clickButton(_ view: NSView) -> Bool {
            if let button = view as? NSButton {
                button.performClick(nil)
                return true
            }
            for sub in view.subviews where clickButton(sub) { return true }
            return false
        }
        XCTAssertTrue(clickButton(host))
        RunLoop.main.run(until: Date().addingTimeInterval(0.1))
        XCTAssertEqual(actions.count, 1)
        XCTAssertEqual(actions.first?.surfaceID, "browser-assist-second")
        XCTAssertEqual(actions.first?.data["assist_id"]?.stringValue, "second")
    }

    func testApprovalCardRendersEditAndSubmitsAllProfileFields() throws {
        let messages = windowMessages(
            surfaceID: "review-1",
            component: [
                "id": .string("root"),
                "component": .string("sevn.ApprovalCard"),
                "title": .string("Review proposed bot"),
                "profile": .object([
                    "name": .string("Proposed"),
                    "title": .string("Bot title"),
                    "scope": .string("workspace"),
                    "runtime": .string("pydantic_ai"),
                    "model": .string("echo"),
                    "skills": .array([.string("skill-a"), .string("skill-b")]),
                ]),
            ]
        )
        let engine = makeEngine(messages: messages)
        let surface = try XCTUnwrap(engine.surfaceModels.first)
        let node = try XCTUnwrap(surface.rootNode)
        var actions: [GenUIAction] = []
        engine.onAction = { actions.append($0) }
        let context = GenUICatalogContext()
        context.engine = engine
        context.surfaceID = "review-1"
        let card = SevnApprovalCardView(node: node, context: context)
        XCTAssertNoThrow(try card.inspect().find(text: "Review proposed bot"))
        for label in ["Name", "Title", "Scope", "Runtime", "Model", "Skills"] {
            XCTAssertNoThrow(try card.inspect().find(text: label), label)
        }
        let fields = try card.inspect().findAll(ViewType.TextField.self)
        XCTAssertEqual(
            try fields.map { try $0.input() },
            ["Proposed", "Bot title", "workspace", "pydantic_ai", "echo", "skill-a, skill-b"]
        )
        XCTAssertNoThrow(try card.inspect().find(button: "Approve").tap())
        XCTAssertEqual(actions.count, 1)
        let data = try XCTUnwrap(actions.first?.data)
        XCTAssertEqual(actions.first?.surfaceID, "review-1")
        XCTAssertEqual(actions.first?.action, "approve")
        XCTAssertEqual(data["name"]?.stringValue, "Proposed")
        XCTAssertEqual(data["title"]?.stringValue, "Bot title")
        XCTAssertEqual(data["scope"]?.stringValue, "workspace")
        XCTAssertEqual(data["runtime"]?.stringValue, "pydantic_ai")
        XCTAssertEqual(data["model"]?.stringValue, "echo")
        XCTAssertEqual(
            data["skills"]?.arrayValue?.compactMap { $0.stringValue },
            ["skill-a", "skill-b"]
        )
    }

    func testSignInCardShowsCode() throws {
        let messages = windowMessages(component: [
            "id": .string("root"),
            "component": .string("sevn.SignInCard"),
            "runtime": .string("codex"),
            "url": .string("https://auth.example.test/device"),
            "code": .string("ABCD-1234"),
            "status": .string("pending"),
        ])
        let engine = makeEngine(messages: messages)
        let snapshot = engine.snapshot()
        XCTAssertTrue(snapshot.errors.isEmpty, snapshot.errors.joined())
        XCTAssertTrue(snapshot.hierarchy.contains("Sign in to codex"), snapshot.hierarchy)
        XCTAssertTrue(snapshot.hierarchy.contains("ABCD-1234"), snapshot.hierarchy)
        let view = SignInCardView(
            runtime: "codex",
            url: "https://auth.example.test/device",
            code: "ABCD-1234",
            status: "pending"
        )
        XCTAssertNoThrow(try view.inspect().find(text: "ABCD-1234"))
        XCTAssertNoThrow(try view.inspect().find(text: "Sign in to codex"))
    }

    func testUnknownComponentFallback() throws {
        let messages = windowMessages(
            surfaceID: "unknown-surface",
            component: [
                "id": .string("root"),
                "component": .string("Column"),
                "children": .array([.string("ok"), .string("bad")]),
            ]
        ) + [
            [
                "version": .string("v0.9"),
                "updateComponents": .object([
                    "surfaceId": .string("unknown-surface"),
                    "components": .array([
                        .object([
                            "id": .string("ok"),
                            "component": .string("Text"),
                            "text": .string("Still here"),
                        ]),
                        .object([
                            "id": .string("bad"),
                            "component": .string("sevn.NotRegistered"),
                            "text": .string("nope"),
                        ]),
                    ]),
                ]),
            ]
        ]
        let engine = makeEngine(messages: messages)
        let snapshot = engine.snapshot()
        XCTAssertTrue(snapshot.hierarchy.contains("Still here"), snapshot.hierarchy)
        XCTAssertTrue(
            snapshot.hierarchy.contains("Unsupported: sevn.NotRegistered"),
            snapshot.hierarchy
        )
        XCTAssertEqual(snapshot.unsupported, ["sevn.NotRegistered"])
    }

    func testEveryGoldenPayloadRenders() throws {
        let goldenDir = TestPaths.fixture("contracts/a2ui/golden")
        let files = try FileManager.default.contentsOfDirectory(atPath: goldenDir.path)
            .filter { $0.hasSuffix(".json") }
            .sorted()
        XCTAssertFalse(files.isEmpty)
        for file in files {
            let url = goldenDir.appendingPathComponent(file)
            let payload = try jsonMessages(from: url)
            let engine = makeEngine(messages: payload.messages, update: payload.update)
            let snapshot = engine.snapshot()
            XCTAssertFalse(snapshot.surfaceIDs.isEmpty, "\(file) must create a surface")
            XCTAssertTrue(snapshot.errors.isEmpty, "\(file): \(snapshot.errors)")
            XCTAssertTrue(snapshot.unsupported.isEmpty, "\(file): \(snapshot.unsupported)")
            XCTAssertFalse(snapshot.hierarchy.isEmpty, "\(file) rendered nothing")
        }
        let p2 = try fixtureMessages("p2-table-update")
        let tableEngine = makeEngine(messages: p2.messages, update: p2.update)
        XCTAssertEqual(tableEngine.snapshot().tables.first?.rows, 3)
        let hierarchy = tableEngine.snapshot().hierarchy
        XCTAssertTrue(hierarchy.contains("Ada"))
        XCTAssertTrue(hierarchy.contains("9"))
        XCTAssertTrue(hierarchy.contains("Lin"))
    }

    func testIncrementalUpdateKeepsViewIdentity() throws {
        let p2 = try fixtureMessages("p2-table-update")
        let engine = GenUIEngine()
        engine.load(messages: p2.messages)
        let beforeModel = try XCTUnwrap(engine.surfaceModels.first)
        let before = engine.snapshot()
        XCTAssertEqual(before.tables.first?.id, "root")
        XCTAssertEqual(before.tables.first?.rows, 2)
        XCTAssertFalse(before.hierarchy.contains("9"))

        engine.apply(messages: p2.update)
        let afterModel = try XCTUnwrap(engine.surfaceModels.first)
        XCTAssertTrue(beforeModel === afterModel, "incremental update must keep the surface model")
        let after = engine.snapshot()
        XCTAssertEqual(after.tables.first?.id, before.tables.first?.id)
        XCTAssertEqual(after.tables.first?.rows, 3)
        XCTAssertTrue(after.hierarchy.contains("9"), after.hierarchy)
        XCTAssertFalse(after.hierarchy.contains("\n1\n"), after.hierarchy)
        XCTAssertTrue(after.hierarchy.contains("Lin"))
    }
}


private extension JSONObject {
    func canonicalStringContains(_ needle: String) -> Bool {
        JSONValue.object(self).canonicalString.contains(needle)
    }
}
