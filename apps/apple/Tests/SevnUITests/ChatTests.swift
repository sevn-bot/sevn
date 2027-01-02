import SevnContracts
import SevnKit
import SevnUI
import ViewInspector
import XCTest

@MainActor
final class ChatTests: XCTestCase {
    private func session(
        bots: [BotRecord] = [],
        agents: [AgentRecord] = [],
        messages: [MessageRecord] = [],
        pending: [PendingRecord] = [],
        override: FakeConnection.Handler? = nil
    ) async throws -> (Session, FakeConnection, URL) {
        let (log, directory) = try temporaryEventLog()
        let base = snapshotHandler(
            bots: bots,
            agents: agents,
            messages: messages,
            pending: pending
        )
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

    func testBotListAndCreate() async throws {
        let created = sampleBot(id: "bot_1", name: "Alpha")
        let (session, _, directory) = try await session(override: { method, _ in
            if method == "bots.create" {
                return encodedObject(created)
            }
            if method == "bots.get" {
                return encodedObject(created)
            }
            throw ProtocolRPCError(code: "method_not_found", message: method)
        })
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = ChatModel(session: session)
        let result = await model.createBot(named: "Alpha")
        XCTAssertEqual(result?.id, "bot_1")
        XCTAssertEqual(session.bots.map(\.name), ["Alpha"])
        XCTAssertEqual(model.selectedBotID, "bot_1")
        let view = BotListView(session: session, model: model)
        XCTAssertNoThrow(try view.inspect().find(text: "Alpha"))
    }

    func testChatThreadShowsSessionLastError() async throws {
        let (log, directory) = try temporaryEventLog()
        defer { try? FileManager.default.removeItem(at: directory) }
        let connection = FakeConnection { _, _ in
            throw ProtocolRPCError(code: "unavailable", message: "host unavailable")
        }
        let session = await MainActor.run { Session(connection: connection, eventLog: log) }
        do {
            try await session.start()
            XCTFail("expected snapshot failure")
        } catch {}
        let message = await MainActor.run { session.lastError }
        let errorText = try XCTUnwrap(message)
        XCTAssertTrue(errorText.contains("host unavailable"), errorText)
        let model = ChatModel(session: session)
        let view = ChatThreadView(session: session, model: model)
        XCTAssertNoThrow(try view.inspect().find(text: errorText))
        await session.stop()
    }

    func testChatScrollKeyTracksPendingAndQuestionCardsAndSendReturnsToBottom() async throws {
        let bot = sampleBot()
        let agent = sampleAgent()
        let pending = samplePending(id: "pending_1")
        let waiting = FleetWaiting(
            agent_id: "agent_1",
            agent_title: "First lane",
            args: [:],
            blocking: true,
            bot_id: "bot_1",
            bot_name: "Alpha",
            created_at: "2026-12-23T00:00:03+00:00",
            id: "question_1",
            kind: "question",
            name: "user.ask",
            options: [FleetOption(id: "opt_1", label: "Yes")],
            priority: .normal,
            text: "Deploy the host?",
            turn_id: "turn_1"
        )
        let fleet = FleetOverview(
            activity: [],
            as_of: "2026-12-23T00:00:03+00:00",
            bots: [],
            days: [],
            finished: [],
            host: FleetHost(
                as_of: "2026-12-23T00:00:03+00:00",
                max_running_turns: 3,
                ollama: OllamaStatus(configured: false, loaded: [], models: []),
                queued_jobs: 0,
                running_turns: 0,
                version: "0.0.0"
            ),
            kpis: [],
            metrics: [],
            projection_7d_usd: 0,
            projection_unpriced: 0,
            upcoming: [],
            waiting: [waiting]
        )
        let (session, _, directory) = try await session(
            bots: [bot],
            agents: [agent],
            pending: [pending],
            override: { method, _ in
                if method == "fleet.overview" {
                    return encodedObject(fleet)
                }
                throw ProtocolRPCError(code: "method_not_found", message: method)
            }
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = ChatModel(session: session, selectedBotID: "bot_1")
        let key = ChatScrollKey(model: model)
        XCTAssertEqual(key.pendingCardIDs, ["pending_1"])
        XCTAssertEqual(key.questionCardIDs, ["question_1"])
        let withoutPending = ChatScrollKey(
            selectedBotID: key.selectedBotID,
            messageCount: key.messageCount,
            lastMessageID: key.lastMessageID,
            streamingText: key.streamingText,
            pendingCardIDs: [],
            questionCardIDs: key.questionCardIDs
        )
        let withoutQuestions = ChatScrollKey(
            selectedBotID: key.selectedBotID,
            messageCount: key.messageCount,
            lastMessageID: key.lastMessageID,
            streamingText: key.streamingText,
            pendingCardIDs: key.pendingCardIDs,
            questionCardIDs: []
        )
        XCTAssertNotEqual(key, withoutPending, "a new approval card must change the scroll key")
        XCTAssertNotEqual(key, withoutQuestions, "a new question card must change the scroll key")

        var follow = ChatScrollFollowState()
        follow.scrolled(isAtBottom: false)
        XCTAssertFalse(follow.shouldFollowNewContent(), "scrolled up must not follow")
        follow.sentMessage()
        XCTAssertTrue(follow.shouldFollowNewContent(), "sending always returns to the bottom")
    }

    func testUpsertBotUpdatesProjectionAndLog() async throws {
        let bot = sampleBot(id: "bot_1", name: "Alpha", title: "Old")
        let (session, _, directory) = try await session(bots: [bot])
        defer { try? FileManager.default.removeItem(at: directory) }
        var updated = bot
        updated.name = "Renamed"
        updated.title = "New title"
        session.upsertBot(updated)
        XCTAssertEqual(session.bots.first?.name, "Renamed")
        XCTAssertEqual(session.bots.first?.title, "New title")
        let stored = try session.eventLog.bots().first
        XCTAssertEqual(stored?.name, "Renamed")
        XCTAssertEqual(stored?.title, "New title")
    }

    func testStreamingTextIntoBubble() async throws {
        let bot = sampleBot()
        let agent = sampleAgent()
        let (session, connection, directory) = try await session(
            bots: [bot],
            agents: [agent]
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = ChatModel(session: session, selectedBotID: "bot_1")
        await connection.emitTick(
            kind: "turn.delta",
            data: ["agent_id": .string("agent_1"), "text": .string("Hel")]
        )
        await connection.emitTick(
            kind: "turn.delta",
            data: ["agent_id": .string("agent_1"), "text": .string("lo")]
        )
        let updated = await waitUntil { model.streamingText == "Hello" }
        XCTAssertTrue(updated)
        let bubble = MessageBubbleView(
            text: model.streamingText,
            role: "assistant",
            isStreaming: true
        )
        XCTAssertNoThrow(try bubble.inspect().find(text: "Hello"))
        XCTAssertNoThrow(try bubble.inspect().find(text: "Streaming…"))
    }

    func testLanesWithStatus() async throws {
        let bot = sampleBot()
        let running = sampleAgent(id: "agent_1", threadID: "thread_1", title: "Fix build", status: .running)
        let waiting = sampleAgent(id: "agent_2", threadID: "thread_2", title: "Deploy", status: .waiting)
        let (session, _, directory) = try await session(
            bots: [bot],
            agents: [running, waiting]
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = ChatModel(session: session, selectedBotID: "bot_1")
        XCTAssertEqual(model.lanes.map(\.id), ["agent_1", "agent_2"])
        let lanes = LaneListView(
            agents: model.lanes,
            selectedAgentID: model.selectedAgentID,
            onSelect: { _ in }
        )
        XCTAssertNoThrow(try lanes.inspect().find(text: "Fix build"))
        XCTAssertNoThrow(try lanes.inspect().find(text: "running"))
        XCTAssertNoThrow(try lanes.inspect().find(text: "waiting"))
    }

    func testRoutingChipMoveCallsReroute() async throws {
        let bot = sampleBot()
        let agentOne = sampleAgent(id: "agent_1", threadID: "thread_1", title: "First")
        let agentTwo = sampleAgent(id: "agent_2", threadID: "thread_2", title: "Second")
        let message = sampleMessage()
        let (session, connection, directory) = try await session(
            bots: [bot],
            agents: [agentOne, agentTwo],
            messages: [message],
            override: { method, _ in
                if method == "messages.reroute" {
                    return encodedObject(
                        MessagesRerouteResult(agent_id: "agent_2", job_id: "job_2")
                    )
                }
                throw ProtocolRPCError(code: "method_not_found", message: method)
            }
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = ChatModel(
            session: session,
            selectedBotID: "bot_1"
        )
        model.selectedAgentID = "agent_1"

        var tapped: (String?, Bool)?
        let chipModel = RoutingChipModel()
        let chip = RoutingChipView(
            messageID: "msg_1",
            lanes: [agentTwo],
            model: chipModel,
            onReroute: { agentID, isNew in tapped = (agentID, isNew) }
        )
        let inspectedChip = try chip.inspect()
        try inspectedChip.find(button: "Start new").tap()
        XCTAssertNil(tapped?.0)
        XCTAssertEqual(tapped?.1, true)
        XCTAssertNoThrow(try inspectedChip.find(button: "Move to…"))
        chipModel.showingMove = true
        let openedChip = RoutingChipView(
            messageID: "msg_1",
            lanes: [agentTwo],
            model: chipModel,
            onReroute: { agentID, isNew in tapped = (agentID, isNew) }
        )
        XCTAssertNoThrow(try openedChip.inspect().find(button: "Second").tap())
        XCTAssertEqual(tapped?.0, "agent_2")

        let result = await model.reroute(messageID: "msg_1", agentID: "agent_2")
        XCTAssertEqual(result?.agent_id, "agent_2")
        XCTAssertEqual(model.selectedAgentID, "agent_2")
        XCTAssertEqual(model.messages.map(\.id), ["msg_1"])
        let requests = await connection.requests.filter { $0.method == "messages.reroute" }
        XCTAssertEqual(requests.count, 1)
        XCTAssertEqual(requests.first?.params["message_id"]?.stringValue, "msg_1")
        XCTAssertEqual(requests.first?.params["agent_id"]?.stringValue, "agent_2")
    }

    func testApprovalCardApprove() async throws {
        let bot = sampleBot()
        let agent = sampleAgent()
        let pending = samplePending()
        let (session, connection, directory) = try await session(
            bots: [bot],
            agents: [agent],
            pending: [pending],
            override: { method, _ in
                if method == "pending.answer" {
                    return encodedObject(
                        PendingAnswerResult(id: "pending_1", status: "resolved")
                    )
                }
                throw ProtocolRPCError(code: "method_not_found", message: method)
            }
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = ChatModel(session: session, selectedBotID: "bot_1")
        XCTAssertEqual(model.pendingCards.map(\.id), ["pending_1"])
        let card = ApprovalCardView(
            pending: pending,
            onApprove: { Task { await model.approve(pendingID: pending.id) } },
            onDeny: { Task { await model.deny(pendingID: pending.id) } }
        )
        XCTAssertNoThrow(try card.inspect().find(button: "Approve"))
        XCTAssertNoThrow(try card.inspect().find(button: "Deny"))
        await model.approve(pendingID: "pending_1")
        let gone = await waitUntil { model.pendingCards.isEmpty }
        XCTAssertTrue(gone)
        let requests = await connection.requests.filter { $0.method == "pending.answer" }
        XCTAssertEqual(requests.count, 1)
        XCTAssertEqual(requests.first?.params["pending_id"]?.stringValue, "pending_1")
        XCTAssertEqual(requests.first?.params["answer"]?.stringValue, "approve")
    }

    func testDeviceGrantCardChoosesOption() async throws {
        let bot = sampleBot()
        let agent = sampleAgent()
        let card = DeviceGrantCard(
            cap: "device.camera",
            device_id: "dev_1",
            options: [
                CardOption(id: "allow_once", label: "Allow once"),
                CardOption(id: "always", label: "Always allow for this bot"),
                CardOption(id: "deny", label: "Deny"),
            ],
            risk: "medium",
            text: "Let Alpha use this Mac's camera?"
        )
        let pending = PendingRecord(
            agent_id: "agent_1",
            args: [:],
            card: card,
            id: "pending_device",
            kind: "approval",
            name: "device.camera",
            status: "waiting",
            turn_id: "turn_1"
        )
        let (session, connection, directory) = try await session(
            bots: [bot],
            agents: [agent],
            pending: [pending],
            override: { method, _ in
                if method == "pending.answer" {
                    return encodedObject(
                        PendingAnswerResult(id: "pending_device", status: "resolved")
                    )
                }
                throw ProtocolRPCError(code: "method_not_found", message: method)
            }
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = ChatModel(session: session, selectedBotID: "bot_1")
        var chosen: String?
        let view = ApprovalCardView(
            pending: pending,
            onApprove: {},
            onDeny: {},
            onOption: { chosen = $0 }
        )
        XCTAssertNoThrow(try view.inspect().find(text: card.text))
        XCTAssertNoThrow(try view.inspect().find(button: "Allow once"))
        XCTAssertNoThrow(try view.inspect().find(button: "Always allow for this bot").tap())
        XCTAssertEqual(chosen, "always")
        await model.answerOption(pendingID: "pending_device", optionID: "always")
        let gone = await waitUntil { model.pendingCards.isEmpty }
        XCTAssertTrue(gone)
        let requests = await connection.requests.filter { $0.method == "pending.answer" }
        XCTAssertEqual(requests.count, 1)
        XCTAssertEqual(requests.first?.params["pending_id"]?.stringValue, "pending_device")
        XCTAssertEqual(requests.first?.params["option_id"]?.stringValue, "always")
        XCTAssertNil(requests.first?.params["answer"])
    }

    func testNoSelectedLaneShowsAllLanesAndSendsUnrouted() async throws {
        let bot = sampleBot()
        let one = sampleAgent(id: "agent_1", threadID: "thread_1", title: "First")
        let two = sampleAgent(id: "agent_2", threadID: "thread_2", title: "Second")
        let first = sampleMessage(
            id: "msg_1",
            threadID: "thread_1",
            agentID: "agent_1",
            text: "first lane"
        )
        let second = sampleMessage(
            id: "msg_2",
            threadID: "thread_2",
            agentID: "agent_2",
            text: "second lane"
        )
        let (session, connection, directory) = try await session(
            bots: [bot],
            agents: [one, two],
            messages: [first, second],
            override: { method, _ in
                if method == "messages.send" {
                    return encodedObject(
                        MessagesSendResult(agent_id: "agent_2", job_id: "job_2")
                    )
                }
                throw ProtocolRPCError(code: "method_not_found", message: method)
            }
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = ChatModel(session: session, selectedBotID: "bot_1")
        XCTAssertNil(model.selectedAgent)
        XCTAssertEqual(model.messages.map(\.id), ["msg_1", "msg_2"])
        model.draft = "route me"
        await model.send()
        let requests = await connection.requests.filter { $0.method == "messages.send" }
        XCTAssertEqual(requests.count, 1)
        XCTAssertNil(requests.first?.params["agent_id"])
        model.selectedAgentID = "agent_1"
        XCTAssertEqual(model.messages.map(\.id), ["msg_1"])
    }

    func testSwitchingBotClearsSelectedLaneAndSendOmitsStaleAgent() async throws {
        let botOne = sampleBot(id: "bot_1", name: "Alpha")
        let botTwo = sampleBot(id: "bot_2", name: "Beta")
        let agentOne = sampleAgent(id: "agent_1", botID: "bot_1", threadID: "thread_1", title: "A1")
        let agentTwo = sampleAgent(id: "agent_2", botID: "bot_2", threadID: "thread_2", title: "B1")
        let (session, connection, directory) = try await session(
            bots: [botOne, botTwo],
            agents: [agentOne, agentTwo],
            override: { method, _ in
                if method == "messages.send" {
                    return encodedObject(
                        MessagesSendResult(agent_id: "agent_2", job_id: "job_2")
                    )
                }
                throw ProtocolRPCError(code: "method_not_found", message: method)
            }
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = ChatModel(session: session, selectedBotID: "bot_1")
        model.selectedAgentID = "agent_1"
        XCTAssertEqual(model.selectedAgent?.id, "agent_1")
        model.selectedBotID = "bot_2"
        XCTAssertNil(model.selectedAgentID, "switching bots clears the previous bot's lane")
        XCTAssertNil(model.selectedAgent)
        model.draft = "hello beta"
        await model.send()
        let requests = await connection.requests.filter { $0.method == "messages.send" }
        XCTAssertEqual(requests.count, 1)
        XCTAssertEqual(requests.first?.params["bot_id"]?.stringValue, "bot_2")
        XCTAssertNil(requests.first?.params["agent_id"])
    }

    func testQuestionCardsAnswerFromFleetOverview() async throws {
        let bot = sampleBot()
        let agent = sampleAgent()
        let waiting = FleetWaiting(
            agent_id: "agent_1",
            agent_title: "First lane",
            args: [:],
            blocking: true,
            bot_id: "bot_1",
            bot_name: "Alpha",
            created_at: "2026-12-23T00:00:03+00:00",
            id: "question_1",
            kind: "question",
            name: "user.ask",
            options: [
                FleetOption(id: "opt_1", label: "Yes"),
                FleetOption(id: "opt_2", label: "No"),
            ],
            priority: .normal,
            text: "Deploy the host?",
            turn_id: "turn_1"
        )
        let fleet = FleetOverview(
            activity: [],
            as_of: "2026-12-23T00:00:03+00:00",
            bots: [],
            days: [],
            finished: [],
            host: FleetHost(
                as_of: "2026-12-23T00:00:03+00:00",
                max_running_turns: 3,
                ollama: OllamaStatus(configured: false, loaded: [], models: []),
                queued_jobs: 0,
                running_turns: 0,
                version: "0.0.0"
            ),
            kpis: [],
            metrics: [],
            projection_7d_usd: 0,
            projection_unpriced: 0,
            upcoming: [],
            waiting: [waiting]
        )
        let (session, connection, directory) = try await session(
            bots: [bot],
            agents: [agent],
            override: { method, _ in
                if method == "fleet.overview" {
                    return encodedObject(fleet)
                }
                if method == "pending.answer" {
                    return encodedObject(PendingAnswerResult(id: "question_1", status: "resolved"))
                }
                throw ProtocolRPCError(code: "method_not_found", message: method)
            }
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = ChatModel(session: session, selectedBotID: "bot_1")
        XCTAssertEqual(model.questionCards.map(\.id), ["question_1"])
        XCTAssertEqual(model.questionCards.first?.options.map(\.label), ["Yes", "No"])
        let view = ChatThreadView(session: session, model: model)
        XCTAssertNoThrow(try view.inspect().find(text: "Deploy the host?"))
        var tapped: String?
        let card = QuestionCardView(
            questionID: "question_1",
            text: "Deploy the host?",
            options: [("opt_1", "Yes"), ("opt_2", "No")],
            onAnswer: { optionID, _ in tapped = optionID }
        )
        XCTAssertNoThrow(try card.inspect().find(button: "Yes").tap())
        XCTAssertEqual(tapped, "opt_1")
        await model.answerQuestion(pendingID: "question_1", optionID: "opt_1")
        let cleared = await waitUntil { model.questionCards.isEmpty }
        XCTAssertTrue(cleared)
        let requests = await connection.requests.filter { $0.method == "pending.answer" }
        XCTAssertEqual(requests.count, 1)
        XCTAssertEqual(requests.first?.params["pending_id"]?.stringValue, "question_1")
        XCTAssertEqual(requests.first?.params["option_id"]?.stringValue, "opt_1")
    }

    func testMemoriesPanelPin() async throws {
        let bot = sampleBot()
        let memory = sampleMemory()
        let pinned = MemoryRecord(
            bot_id: "bot_1",
            id: "mem_1",
            origin: .user,
            revision: 2,
            text: memory.text,
            tier: .pinned
        )
        let (session, connection, directory) = try await session(
            bots: [bot],
            override: { method, _ in
                if method == "memories.list" {
                    return encodedObject(MemoriesListResult(memories: [memory]))
                }
                if method == "memories.pin" {
                    return encodedObject(pinned)
                }
                if method == "skills.list" {
                    return encodedObject(SkillsListResult(skills: []))
                }
                throw ProtocolRPCError(code: "method_not_found", message: method)
            }
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = LibraryModel(session: session, botID: "bot_1")
        await model.load()
        XCTAssertEqual(model.memories.map(\.tier), [.recall])
        var tapped = false
        let panel = MemoriesPanel(
            memories: model.memories,
            onPin: { _ in tapped = true },
            onDelete: { _ in }
        )
        XCTAssertNoThrow(try panel.inspect().find(button: "Pin").tap())
        XCTAssertTrue(tapped)
        await model.pin(memory, tier: "pinned")
        XCTAssertEqual(model.memories.first?.tier, .pinned)
        let requests = await connection.requests.filter { $0.method == "memories.pin" }
        XCTAssertEqual(requests.count, 1)
        XCTAssertEqual(requests.first?.params["id"]?.stringValue, "mem_1")
        XCTAssertEqual(requests.first?.params["tier"]?.stringValue, "pinned")
        let updatedPanel = MemoriesPanel(
            memories: model.memories,
            onPin: { _ in },
            onDelete: { _ in }
        )
        XCTAssertNoThrow(try updatedPanel.inspect().find(text: "Pinned"))
        XCTAssertNoThrow(try updatedPanel.inspect().find(button: "Unpin"))
    }
    func testSessionDataIsIsolatedPerBot() async throws {
        let botOne = sampleBot(id: "bot_1", name: "One")
        let botTwo = sampleBot(id: "bot_2", name: "Two")
        let agentOne = sampleAgent(id: "agent_1", botID: "bot_1", threadID: "thread_1")
        let agentTwo = sampleAgent(id: "agent_2", botID: "bot_2", threadID: "thread_2")
        let messageOne = MessageRecord(
            agent_id: "agent_1",
            author: "user",
            created_at: "2026-12-23T00:00:01+00:00",
            id: "msg_1",
            parts: [
                ["type": "text", "text": "bot one"],
                ["type": "ui_surface", "surface_id": "surface_1", "messages": "[]"],
            ],
            role: "user",
            thread_id: "thread_1",
            turn_id: "turn_1"
        )
        let messageTwo = MessageRecord(
            agent_id: "agent_2",
            author: "user",
            created_at: "2026-12-23T00:00:02+00:00",
            id: "msg_2",
            parts: [
                ["type": "text", "text": "bot two"],
                ["type": "ui_surface", "surface_id": "surface_2", "messages": "[]"],
            ],
            role: "user",
            thread_id: "thread_2",
            turn_id: "turn_2"
        )
        let pendingOne = samplePending(id: "pending_1", agentID: "agent_1")
        let pendingTwo = samplePending(id: "pending_2", agentID: "agent_2")
        let (session, connection, directory) = try await session(
            bots: [botOne, botTwo],
            agents: [agentOne, agentTwo],
            messages: [messageOne, messageTwo],
            pending: [pendingOne, pendingTwo]
        )
        defer { try? FileManager.default.removeItem(at: directory) }
        await connection.emitEvent(
            seq: 1,
            kind: "ui.surface",
            data: [
                "surface_id": .string("surface_1"),
                "version": .int(1),
                "messages": .array([
                    .object([
                        "version": .string("v0.9"),
                        "updateComponents": .object([
                            "surfaceId": .string("surface_1"),
                            "components": .array([]),
                        ]),
                    ]),
                ]),
            ]
        )
        await connection.emitEvent(
            seq: 2,
            kind: "ui.surface",
            data: [
                "surface_id": .string("surface_2"),
                "version": .int(1),
                "messages": .array([
                    .object([
                        "version": .string("v0.9"),
                        "updateComponents": .object([
                            "surfaceId": .string("surface_2"),
                            "components": .array([]),
                        ]),
                    ]),
                ]),
            ]
        )
        let surfacesReady = await waitUntil {
            session.surfaces["surface_1"] != nil && session.surfaces["surface_2"] != nil
        }
        XCTAssertTrue(surfacesReady)
        XCTAssertEqual(session.messages(forBot: "bot_1").map(\.id), ["msg_1"])
        XCTAssertEqual(session.messages(forBot: "bot_2").map(\.id), ["msg_2"])
        XCTAssertEqual(session.pending(forBot: "bot_1").map(\.id), ["pending_1"])
        XCTAssertEqual(session.pending(forBot: "bot_2").map(\.id), ["pending_2"])
        XCTAssertEqual(Set(session.surfaces(forBot: "bot_1").keys), ["surface_1"])
        XCTAssertEqual(Set(session.surfaces(forBot: "bot_2").keys), ["surface_2"])
        XCTAssertTrue(session.messages(forBot: "bot_empty").isEmpty)
        XCTAssertTrue(session.pending(forBot: "bot_empty").isEmpty)
        XCTAssertTrue(session.surfaces(forBot: "bot_empty").isEmpty)
    }
}
