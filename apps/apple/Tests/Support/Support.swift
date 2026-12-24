import Foundation
import SevnContracts

enum TestPaths {
    static var repoRoot: URL {
        var url = URL(fileURLWithPath: #filePath)
        for _ in 0..<5 {
            url = url.deletingLastPathComponent()
        }
        return url
    }

    static func fixture(_ relative: String) -> URL {
        repoRoot.appendingPathComponent(relative)
    }
}

func encodedObject<T: Encodable>(_ value: T) -> JSONObject {
    (try? JSONValue.encode(value).objectValue) ?? [:]
}

func jsonMessages(from url: URL) throws -> (messages: [JSONObject], update: [JSONObject]) {
    let data = try Data(contentsOf: url)
    let object = try JSONDecoder().decode(JSONObject.self, from: data)
    let messages = (object["messages"]?.arrayValue ?? []).compactMap { $0.objectValue }
    let update = (object["update"]?.arrayValue ?? []).compactMap { $0.objectValue }
    return (messages, update)
}

func fixtureMessages(_ name: String) throws -> (messages: [JSONObject], update: [JSONObject]) {
    try jsonMessages(from: TestPaths.fixture("contracts/a2ui/golden/\(name).json"))
}

@MainActor
func waitUntil(
    timeout: TimeInterval = 3,
    _ condition: @MainActor () -> Bool
) async -> Bool {
    let deadline = Date().addingTimeInterval(timeout)
    while Date() < deadline {
        if condition() { return true }
        try? await Task.sleep(nanoseconds: 5_000_000)
    }
    return condition()
}

func sampleBot(
    id: String = "bot_1",
    name: String = "Alpha",
    title: String = "Alpha's tasks"
) -> BotRecord {
    BotRecord(
        access: .workspace,
        approval_policy: .ask,
        avatar: "",
        can_create_bots: true,
        created_at: "2026-12-23T00:00:00+00:00",
        created_by: "user",
        id: id,
        instructions: "",
        model: "echo",
        name: name,
        network: .off,
        paused: false,
        runtime: "pydantic_ai",
        scope: "",
        title: title,
        updated_at: "2026-12-23T00:00:00+00:00",
        workspace_path: "/tmp/\(id)"
    )
}

func sampleAgent(
    id: String = "agent_1",
    botID: String = "bot_1",
    threadID: String = "thread_1",
    title: String = "First lane",
    status: AgentStatus = .idle
) -> AgentRecord {
    AgentRecord(
        bot_id: botID,
        created_at: "2026-12-23T00:00:00+00:00",
        id: id,
        isolation: "shared",
        last_activity_at: "2026-12-23T00:00:01+00:00",
        runtime: "pydantic_ai",
        status: status,
        summary: "",
        thread_id: threadID,
        title: title
    )
}

func sampleMessage(
    id: String = "msg_1",
    threadID: String = "thread_1",
    agentID: String = "agent_1",
    role: String = "user",
    text: String = "hello",
    createdAt: String = "2026-12-23T00:00:02+00:00"
) -> MessageRecord {
    MessageRecord(
        agent_id: agentID,
        author: role == "user" ? "user" : "bot_1",
        created_at: createdAt,
        id: id,
        parts: [["type": "text", "text": text]],
        role: role,
        thread_id: threadID,
        turn_id: "turn_1"
    )
}

func samplePending(
    id: String = "pending_1",
    agentID: String = "agent_1",
    kind: String = "approval",
    name: String = "shell"
) -> PendingRecord {
    PendingRecord(
        agent_id: agentID,
        args: ["command": .string("echo hi")],
        id: id,
        kind: kind,
        name: name,
        status: "waiting",
        turn_id: "turn_1"
    )
}

func sampleMemory(
    id: String = "mem_1",
    botID: String = "bot_1",
    text: String = "Ada likes tea",
    tier: Tier = .recall
) -> MemoryRecord {
    MemoryRecord(
        bot_id: botID,
        id: id,
        origin: .user,
        revision: 1,
        text: text,
        tier: tier
    )
}
