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
}
