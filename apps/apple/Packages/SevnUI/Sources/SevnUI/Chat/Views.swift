import SevnContracts
import SevnKit
import SwiftUI

public struct BotListView: View {
    @ObservedObject public var session: Session
    @ObservedObject public var model: ChatModel

    public init(session: Session, model: ChatModel) {
        self.session = session
        self.model = model
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: SevnBrand.Spacing.md) {
            Text("Bots")
                .font(.headline)
                .foregroundStyle(SevnBrand.bodyText)
            List(selection: $model.selectedBotID) {
                ForEach(session.bots, id: \.id) { bot in
                    HStack {
                        Text(bot.name)
                        Spacer()
                        if waitingCount(bot) > 0 {
                            Text("\(waitingCount(bot))")
                                .font(.caption)
                                .foregroundStyle(SevnBrand.accent)
                        }
                    }
                    .tag(bot.id)
                }
            }
            .accessibilityIdentifier("bot-list")
            HStack(spacing: SevnBrand.Spacing.sm) {
                TextField("New bot name", text: $model.newBotName)
                    .accessibilityIdentifier("new-bot-name")
                Button("Create bot") {
                    Task { await model.createBot() }
                }
                .accessibilityIdentifier("create-bot")
            }
        }
        .padding(SevnBrand.Spacing.lg)
        .background(SevnBrand.surface)
    }

    private func waitingCount(_ bot: BotRecord) -> Int {
        session.agents(forBot: bot.id).filter { $0.status == .waiting }.count
    }
}

public struct MessageBubbleView: View {
    public let message: MessageRecord
    public let isStreaming: Bool

    public init(message: MessageRecord, isStreaming: Bool = false) {
        self.message = message
        self.isStreaming = isStreaming
    }

    public init(text: String, role: String, isStreaming: Bool = false) {
        self.message = MessageRecord(
            agent_id: "",
            author: role,
            created_at: "",
            id: "streaming",
            parts: [["type": "text", "text": text]],
            role: role,
            thread_id: "",
            turn_id: ""
        )
        self.isStreaming = isStreaming
    }

    public var body: some View {
        HStack {
            if message.role == "user" { Spacer(minLength: SevnBrand.Spacing.xl) }
            VStack(alignment: .leading, spacing: SevnBrand.Spacing.xs) {
                ForEach(Array(textParts.enumerated()), id: \.offset) { _, part in
                    Text(part)
                        .foregroundStyle(SevnBrand.bodyText)
                }
                if isStreaming {
                    Text("Streaming…")
                        .font(.caption2)
                        .foregroundStyle(SevnBrand.mutedText)
                }
            }
            .padding(SevnBrand.Spacing.md)
            .background(message.role == "user" ? SevnBrand.primaryDark : SevnBrand.surfaceRaised)
            .clipShape(RoundedRectangle(cornerRadius: SevnBrand.Radius.lg))
            .accessibilityIdentifier(isStreaming ? "streaming-bubble" : "message-bubble")
            if message.role != "user" { Spacer(minLength: SevnBrand.Spacing.xl) }
        }
    }

    public var textParts: [String] {
        message.parts.compactMap { part in
            part["type"] == "text" || part["type"] == nil ? part["text"] : nil
        }
    }
}

public struct ChatThreadView: View {
    @ObservedObject public var session: Session
    @ObservedObject public var model: ChatModel

    public init(session: Session, model: ChatModel) {
        self.session = session
        self.model = model
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: SevnBrand.Spacing.md) {
            if let bot = model.selectedBot {
                HStack {
                    Text(bot.name)
                        .font(.title3)
                        .foregroundStyle(SevnBrand.bodyText)
                    if !bot.paused {
                        Text(bot.runtime)
                            .font(.caption)
                            .foregroundStyle(SevnBrand.mutedText)
                    }
                }
                LaneListView(
                    agents: model.lanes,
                    selectedAgentID: model.selectedAgentID,
                    onSelect: { model.selectedAgentID = $0 }
                )
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: SevnBrand.Spacing.sm) {
                        ForEach(model.messages, id: \.id) { message in
                            MessageBubbleView(message: message)
                            ForEach(surfaceIDs(in: message), id: \.self) { surfaceID in
                                SurfaceMessageView(surfaceID: surfaceID, session: session)
                            }
                            if message.role == "user" {
                                RoutingChipView(
                                    messageID: message.id,
                                    lanes: model.lanes.filter { $0.id != message.agent_id },
                                    onReroute: { agentID, new in
                                        Task { await model.reroute(messageID: message.id, agentID: agentID, new: new) }
                                    }
                                )
                            }
                        }
                        if !model.streamingText.isEmpty {
                            MessageBubbleView(
                                text: model.streamingText,
                                role: "assistant",
                                isStreaming: true
                            )
                        }
                        ForEach(model.pendingCards, id: \.id) { item in
                            if item.kind == "question" {
                                QuestionCardView(
                                    pending: item,
                                    options: model.questionOptions(for: item),
                                    onAnswer: { optionID, text in
                                        Task {
                                            await model.answerQuestion(
                                                pendingID: item.id,
                                                optionID: optionID,
                                                text: text
                                            )
                                        }
                                    }
                                )
                            } else {
                                ApprovalCardView(
                                    pending: item,
                                    onApprove: { Task { await model.approve(pendingID: item.id) } },
                                    onDeny: { Task { await model.deny(pendingID: item.id) } },
                                    onOption: { optionID in
                                        Task {
                                            await model.answerOption(
                                                pendingID: item.id,
                                                optionID: optionID
                                            )
                                        }
                                    }
                                )
                            }
                        }
                        ForEach(model.questionCards, id: \.id) { item in
                            QuestionCardView(
                                questionID: item.id,
                                text: item.text,
                                options: item.options.map { ($0.id, $0.label) },
                                onAnswer: { optionID, text in
                                    Task {
                                        await model.answerQuestion(
                                            pendingID: item.id,
                                            optionID: optionID,
                                            text: text
                                        )
                                    }
                                }
                            )
                        }
                    }
                    .padding(.vertical, SevnBrand.Spacing.sm)
                }
                HStack(spacing: SevnBrand.Spacing.sm) {
                    TextField("Message \(bot.name)", text: $model.draft)
                        .textFieldStyle(.roundedBorder)
                        .accessibilityIdentifier("composer")
                    Button("Send") {
                        Task { await model.send() }
                    }
                    .accessibilityIdentifier("send-message")
                }
            } else {
                Text("Create a bot to get started")
                    .foregroundStyle(SevnBrand.mutedText)
            }
            if let error = model.errorMessage {
                Text(error)
                    .font(.caption)
                    .foregroundStyle(SevnBrand.accent)
            }
            if let error = session.lastError, error != model.errorMessage {
                Text(error)
                    .font(.caption)
                    .foregroundStyle(SevnBrand.accent)
            }
        }
        .padding(SevnBrand.Spacing.lg)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .background(SevnBrand.page)
    }
}

public struct ChatView: View {
    @ObservedObject public var session: Session
    @ObservedObject public var model: ChatModel

    public init(session: Session, model: ChatModel) {
        self.session = session
        self.model = model
    }

    public var body: some View {
        #if os(macOS)
            HSplitView {
                BotListView(session: session, model: model)
                    .frame(minWidth: 220, idealWidth: 260)
                ChatThreadView(session: session, model: model)
                    .frame(minWidth: 520, maxWidth: .infinity, maxHeight: .infinity)
            }
        #else
            VStack(spacing: 0) {
                BotListView(session: session, model: model)
                    .frame(height: 170)
                Divider()
                ChatThreadView(session: session, model: model)
            }
        #endif
    }
}

private func surfaceIDs(in message: MessageRecord) -> [String] {
    message.parts.compactMap { part in
        part["type"] == "ui_surface" ? part["surface_id"] : nil
    }
}
