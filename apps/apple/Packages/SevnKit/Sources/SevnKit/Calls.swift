import Foundation
import SevnContracts

/// Typed wrappers around the protocol method table (D4). Every call goes through
/// `Connection.request`, which supplies `op_id` for mutating methods.
public struct Calls: Sendable {
    public let connection: any Connection

    public init(connection: any Connection) {
        self.connection = connection
    }

    public func call<P: Encodable, R: Decodable>(
        _ method: String,
        _ params: P,
        as type: R.Type = R.self
    ) async throws -> R {
        let encoded = try JSONValue.encode(params)
        let object = encoded.objectValue ?? [:]
        let result = try await connection.request(method: method, params: object, opId: nil)
        return try JSONValue.object(result).decode(as: type)
    }

    // MARK: - System and sync

    public func systemInfo() async throws -> SystemInfoResult {
        try await call("system.info", JSONObject(), as: SystemInfoResult.self)
    }

    public func syncSince(seq: Int, limit: Int = 200) async throws -> SyncSinceResult {
        try await call("sync.since", SyncSinceParams(limit: limit, seq: seq), as: SyncSinceResult.self)
    }

    // MARK: - Bots and agents

    public func botsList() async throws -> [BotRecord] {
        let result = try await call("bots.list", JSONObject(), as: BotsListResult.self)
        return result.bots
    }

    public func botsGet(botID: String) async throws -> BotRecord {
        try await call("bots.get", BotsGetParams(bot_id: botID), as: BotRecord.self)
    }

    public func botsCreate(
        name: String,
        title: String? = nil,
        instructions: String? = nil,
        runtime: RuntimeName? = nil,
        model: String? = nil,
        avatar: String? = nil
    ) async throws -> BotRecord {
        try await call(
            "bots.create",
            BotsCreateParams(
                avatar: avatar,
                instructions: instructions,
                model: model,
                name: name,
                runtime: runtime,
                title: title
            ),
            as: BotRecord.self
        )
    }

    public func botsUpdate(_ params: BotsUpdateParams) async throws -> BotRecord {
        try await call("bots.update", params, as: BotRecord.self)
    }

    public func botsDelete(botID: String, purge: Bool = false) async throws {
        let params = BotsDeleteParams(bot_id: botID, purge: purge)
        _ = try await call("bots.delete", params, as: BotsDeleteResult.self)
    }

    public func agentsList(botID: String) async throws -> [AgentRecord] {
        let result = try await call("agents.list", AgentsListParams(bot_id: botID), as: AgentsListResult.self)
        return result.agents
    }

    public func agentsGet(agentID: String) async throws -> AgentRecord {
        try await call("agents.get", AgentsGetParams(agent_id: agentID), as: AgentRecord.self)
    }

    public func modelsList() async throws -> [ModelInfo] {
        let result = try await call("models.list", JSONObject(), as: ModelsListResult.self)
        return result.models
    }

    // MARK: - Messages and lanes

    public func messagesList(botID: String, cursor: String? = nil) async throws -> MessagesListResult {
        try await call(
            "messages.list",
            MessagesListParams(bot_id: botID, cursor: cursor),
            as: MessagesListResult.self
        )
    }

    public func messagesSend(
        botID: String,
        text: String,
        agentID: String? = nil,
        newAgent: Bool = false
    ) async throws -> MessagesSendResult {
        try await call(
            "messages.send",
            MessagesSendParams(agent_id: agentID, bot_id: botID, new_agent: newAgent, text: text),
            as: MessagesSendResult.self
        )
    }

    public func messagesReroute(
        messageID: String,
        agentID: String? = nil,
        new: Bool = false
    ) async throws -> MessagesRerouteResult {
        try await call(
            "messages.reroute",
            MessagesRerouteParams(agent_id: agentID, message_id: messageID, new: new),
            as: MessagesRerouteResult.self
        )
    }

    public func turnsCancel(turnID: String) async throws -> TurnsCancelResult {
        try await call(
            "turns.cancel",
            TurnsCancelParams(turn_id: turnID),
            as: TurnsCancelResult.self
        )
    }

    // MARK: - Pending cards

    public func pendingList() async throws -> [PendingRecord] {
        let result = try await call("pending.list", JSONObject(), as: PendingListResult.self)
        return result.pending
    }

    public func pendingAnswer(
        pendingID: String,
        answer: String? = nil,
        optionID: String? = nil,
        text: String? = nil
    ) async throws -> PendingAnswerResult {
        try await call(
            "pending.answer",
            PendingAnswerParams(
                answer: answer,
                option_id: optionID,
                pending_id: pendingID,
                text: text
            ),
            as: PendingAnswerResult.self
        )
    }

    // MARK: - Browser

    public func browserAssistDone(assistID: String) async throws -> BrowserAssistDoneResult {
        try await call(
            "browser.assist.done",
            BrowserAssistDoneParams(assist_id: assistID),
            as: BrowserAssistDoneResult.self
        )
    }

    // MARK: - Memory, skills, secrets

    public func memoriesList(botID: String) async throws -> [MemoryRecord] {
        let result = try await call(
            "memories.list",
            MemoriesListParams(bot_id: botID),
            as: MemoriesListResult.self
        )
        return result.memories
    }

    public func memoriesPin(
        id: String,
        tier: String? = nil,
        revision: Int? = nil
    ) async throws -> MemoryRecord {
        try await call(
            "memories.pin",
            MemoriesPinParams(id: id, revision: revision, tier: tier),
            as: MemoryRecord.self
        )
    }

    public func memoriesDelete(id: String) async throws {
        _ = try await call(
            "memories.delete",
            MemoriesDeleteParams(id: id),
            as: MemoriesDeleteResult.self
        )
    }

    public func skillsList(botID: String) async throws -> [SkillSummary] {
        let result = try await call(
            "skills.list",
            SkillsListParams(bot_id: botID),
            as: SkillsListResult.self
        )
        return result.skills
    }

    public func skillsEnable(botID: String, name: String, on: Bool) async throws -> SkillsResult {
        try await call(
            "skills.enable",
            SkillsEnableParams(bot_id: botID, name: name, on: on),
            as: SkillsResult.self
        )
    }

    public func secretsList() async throws -> [SecretMetadata] {
        let result = try await call("secrets.list", JSONObject(), as: SecretsListResult.self)
        return result.secrets
    }

    public func secretSubmit(requestID: String, value: String) async throws -> Receipt {
        try await call(
            "secret.submit",
            SecretSubmitParams(request_id: requestID, value: value),
            as: Receipt.self
        )
    }

    public func secretsRemove(name: String, scope: String = "host", ownerID: String? = nil) async throws {
        _ = try await call(
            "secrets.remove",
            SecretNameParams(name: name, owner_id: ownerID, scope: scope),
            as: SecretRemoveResult.self
        )
    }

    public func secretsRotate(name: String, scope: String = "host", ownerID: String? = nil) async throws -> Receipt {
        try await call(
            "secrets.rotate",
            SecretNameParams(name: name, owner_id: ownerID, scope: scope),
            as: Receipt.self
        )
    }

    public func setSandboxMode(mode: String, confirm: String) async throws -> SandboxModeResult {
        try await call(
            "host.set_sandbox_mode",
            SandboxModeParams(confirm: confirm, mode: mode),
            as: SandboxModeResult.self
        )
    }

    // MARK: - Generative UI

    public func uiAction(
        surfaceID: String,
        action: String,
        data: JSONObject
    ) async throws -> UiActionResult {
        try await call(
            "ui.action",
            UiActionParams(action: action, data: data, surface_id: surfaceID),
            as: UiActionResult.self
        )
    }

    // MARK: - Dashboard and routines

    public func fleetOverview(botID: String? = nil) async throws -> FleetOverview {
        try await call(
            "fleet.overview",
            FleetOverviewParams(bot_id: botID),
            as: FleetOverview.self
        )
    }
    // MARK: - Screen / Computer panel

    public func screenSources(botID: String) async throws -> [ScreenSourceInfo] {
        let result = try await call(
            "screen.sources",
            ScreenSourcesParams(bot_id: botID),
            as: ScreenSourcesResult.self
        )
        return result.sources
    }

    public func screenOpen(
        botID: String,
        source: ScreenSourceName,
        mode: ScreenMode = .view
    ) async throws -> ScreenOpenResult {
        try await call(
            "screen.open",
            ScreenOpenParams(bot_id: botID, mode: mode, source: source),
            as: ScreenOpenResult.self
        )
    }

    public func screenControl(sessionID: String, on: Bool) async throws -> ScreenControlResult {
        try await call(
            "screen.control",
            ScreenControlParams(on: on, session_id: sessionID),
            as: ScreenControlResult.self
        )
    }

    public func screenClose(sessionID: String) async throws -> ScreenCloseResult {
        try await call(
            "screen.close",
            ScreenCloseParams(session_id: sessionID),
            as: ScreenCloseResult.self
        )
    }

    public func screenSnapshot(
        botID: String,
        source: ScreenSourceName
    ) async throws -> ScreenSnapshotResult {
        try await call(
            "screen.snapshot",
            ScreenSnapshotParams(bot_id: botID, source: source),
            as: ScreenSnapshotResult.self
        )
    }

    public func screenInput(sessionID: String, event: JSONObject) async throws -> ScreenInputResult {
        try await call(
            "screen.input",
            ScreenInputParams(event: event, session_id: sessionID),
            as: ScreenInputResult.self
        )
    }

    public func screenStopBot(
        botID: String,
        sessionID: String? = nil
    ) async throws -> ScreenStopBotResult {
        try await call(
            "screen.stop_bot",
            ScreenStopBotParams(bot_id: botID, session_id: sessionID),
            as: ScreenStopBotResult.self
        )
    }

}
