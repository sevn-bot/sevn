import Foundation
import SevnContracts
import SevnKit
import SwiftUI

/// View model for chat actions (W3). It wraps a live `Session` and keeps the UI testable.
@MainActor
public final class ChatModel: ObservableObject {
    public let session: Session
    @Published public var selectedBotID: String? {
        didSet {
            if oldValue != selectedBotID {
                selectedAgentID = nil
            }
        }
    }
    @Published public var selectedAgentID: String?
    @Published public var draft: String = ""
    @Published public var newBotName: String = ""
    @Published public var errorMessage: String?
    @Published public var lastReceipt: Receipt?

    public init(session: Session, selectedBotID: String? = nil) {
        self.session = session
        self.selectedBotID = selectedBotID ?? session.bots.first?.id
    }

    public var selectedBot: BotRecord? {
        if let selectedBotID, let bot = session.bots.first(where: { $0.id == selectedBotID }) {
            return bot
        }
        return session.bots.first
    }

    public var lanes: [AgentRecord] {
        guard let bot = selectedBot else { return [] }
        return session.agents(forBot: bot.id)
    }

    public var selectedAgent: AgentRecord? {
        guard let selectedAgentID else { return nil }
        return lanes.first { $0.id == selectedAgentID }
    }

    public var messages: [MessageRecord] {
        guard let bot = selectedBot else { return [] }
        let all = session.messages(forBot: bot.id)
        guard let selectedAgent else { return all }
        return all.filter { $0.agent_id == selectedAgent.id }
    }

    public var streamingText: String {
        guard let bot = selectedBot else { return "" }
        if let selectedAgent {
            return session.streaming[selectedAgent.id] ?? ""
        }
        return session.streamingText(forBot: bot.id)
    }

    public var pendingCards: [PendingRecord] {
        guard let bot = selectedBot else { return [] }
        return session.pending(forBot: bot.id)
    }

    public var questionCards: [FleetWaiting] {
        guard let bot = selectedBot else { return [] }
        let agentIDs = Set(lanes.map(\.id))
        return session.waitingQuestions.filter { item in
            item.bot_id == bot.id && (agentIDs.isEmpty || agentIDs.contains(item.agent_id))
        }
    }

    public func questionOptions(for pending: PendingRecord) -> [(id: String, label: String)] {
        if let waiting = session.waitingQuestions.first(where: { $0.id == pending.id }) {
            return waiting.options.map { ($0.id, $0.label) }
        }
        guard let raw = pending.args["options"]?.arrayValue else { return [] }
        return raw.compactMap { option in
            guard let object = option.objectValue,
                  let id = object["id"]?.stringValue,
                  let label = object["label"]?.stringValue else {
                return nil
            }
            return (id, label)
        }
    }

    @discardableResult
    public func createBot(named name: String? = nil) async -> BotRecord? {
        let chosen = (name ?? newBotName).trimmingCharacters(in: .whitespacesAndNewlines)
        guard !chosen.isEmpty else {
            errorMessage = "Enter a bot name"
            return nil
        }
        do {
            let bot = try await session.createBot(name: chosen)
            selectedBotID = bot.id
            newBotName = ""
            errorMessage = nil
            return bot
        } catch {
            errorMessage = String(describing: error)
            return nil
        }
    }

    public func send() async {
        guard let bot = selectedBot else { return }
        let text = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return }
        do {
            _ = try await session.sendMessage(
                botID: bot.id,
                text: text,
                agentID: selectedAgent?.id
            )
            draft = ""
            errorMessage = nil
        } catch {
            errorMessage = String(describing: error)
        }
    }

    @discardableResult
    public func reroute(
        messageID: String,
        agentID: String? = nil,
        new: Bool = false
    ) async -> MessagesRerouteResult? {
        do {
            let result = try await session.reroute(messageID: messageID, agentID: agentID, new: new)
            selectedAgentID = result.agent_id
            errorMessage = nil
            return result
        } catch {
            errorMessage = String(describing: error)
            return nil
        }
    }

    public func approve(pendingID: String) async {
        do {
            _ = try await session.answerPending(pendingID, decision: "approve")
            errorMessage = nil
        } catch {
            errorMessage = String(describing: error)
        }
    }

    public func deny(pendingID: String) async {
        do {
            _ = try await session.answerPending(pendingID, decision: "deny")
            errorMessage = nil
        } catch {
            errorMessage = String(describing: error)
        }
    }

    public func answerOption(pendingID: String, optionID: String) async {
        do {
            _ = try await session.answerPending(pendingID, optionID: optionID)
            errorMessage = nil
        } catch {
            errorMessage = String(describing: error)
        }
    }

    public func answerQuestion(
        pendingID: String,
        optionID: String? = nil,
        text: String? = nil
    ) async {
        do {
            _ = try await session.answerQuestion(
                pendingID: pendingID,
                optionID: optionID,
                text: text
            )
            errorMessage = nil
        } catch {
            errorMessage = String(describing: error)
        }
    }

    public func submitSecret(requestID: String, value: String) async {
        do {
            lastReceipt = try await session.submitSecret(requestID: requestID, value: value)
            errorMessage = nil
        } catch {
            errorMessage = String(describing: error)
        }
    }
}
