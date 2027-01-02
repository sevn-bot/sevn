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
            botList
            HStack(spacing: SevnBrand.Spacing.sm) {
                newBotField
                Button("Create bot") {
                    Task { await model.createBot() }
                }
                .accessibilityIdentifier("create-bot")
            }
        }
        .padding(SevnBrand.Spacing.lg)
        .background(SevnBrand.surface)
    }

    @ViewBuilder
    private var botList: some View {
        let list = List(selection: $model.selectedBotID) {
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
        #if os(iOS)
        list
            .scrollContentBackground(.hidden)
            .listStyle(.plain)
            .background(SevnBrand.surface)
        #else
        list
        #endif
    }

    @ViewBuilder
    private var newBotField: some View {
        let field = TextField("New bot name", text: $model.newBotName)
            .accessibilityIdentifier("new-bot-name")
        #if os(iOS)
        field.textFieldStyle(.roundedBorder)
        #else
        field
        #endif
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
                        .foregroundStyle(
                            message.role == "user" ? SevnBrand.onAccent : SevnBrand.bodyText
                        )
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

/// Scroll-follow state for the chat: follow new/streaming content only while the user
/// is already at the bottom; scrolling up leaves their viewport alone.
public struct ChatScrollFollowState: Equatable, Sendable {
    public private(set) var isAtBottom: Bool

    public init(isAtBottom: Bool = true) {
        self.isAtBottom = isAtBottom
    }

    public mutating func scrolled(isAtBottom: Bool) {
        self.isAtBottom = isAtBottom
    }

    /// Sending a message always returns the viewport to the newest content.
    public mutating func sentMessage() {
        isAtBottom = true
    }

    public func shouldFollowNewContent() -> Bool {
        isAtBottom
    }
}

/// Everything that can add content below the chat viewport. Pending approvals and fleet
/// questions are included so they scroll into view while the user is at the bottom.
public struct ChatScrollKey: Equatable, Sendable {
    public let selectedBotID: String?
    public let messageCount: Int
    public let lastMessageID: String?
    public let streamingText: String
    public let pendingCardIDs: [String]
    public let questionCardIDs: [String]

    public init(
        selectedBotID: String?,
        messageCount: Int,
        lastMessageID: String?,
        streamingText: String,
        pendingCardIDs: [String],
        questionCardIDs: [String]
    ) {
        self.selectedBotID = selectedBotID
        self.messageCount = messageCount
        self.lastMessageID = lastMessageID
        self.streamingText = streamingText
        self.pendingCardIDs = pendingCardIDs
        self.questionCardIDs = questionCardIDs
    }

    @MainActor
    public init(model: ChatModel) {
        self.init(
            selectedBotID: model.selectedBotID,
            messageCount: model.messages.count,
            lastMessageID: model.messages.last?.id,
            streamingText: model.streamingText,
            pendingCardIDs: model.pendingCards.map(\.id),
            questionCardIDs: model.questionCards.map(\.id)
        )
    }
}

public struct ChatThreadView: View {
    private static let bottomAnchorID = "chat-bottom-anchor"

    @ObservedObject public var session: Session
    @ObservedObject public var model: ChatModel
    @FocusState private var composerFocused: Bool
    @State private var scrollFollow = ChatScrollFollowState()
    @State private var scrollToBottomRequest = 0

    public init(session: Session, model: ChatModel) {
        self.session = session
        self.model = model
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: SevnBrand.Spacing.md) {
            #if os(iOS)
            IOSBotSwitcherView(session: session, model: model)
            #endif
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
                messageScrollView
                HStack(spacing: SevnBrand.Spacing.sm) {
                    TextField("Message \(bot.name)", text: $model.draft)
                        .textFieldStyle(.roundedBorder)
                        .focused($composerFocused)
                        .onSubmit { composerFocused = false }
                        .accessibilityIdentifier("composer")
                    Button("Send") {
                        scrollFollow.sentMessage()
                        scrollToBottomRequest += 1
                        Task {
                            await model.send()
                            if model.errorMessage == nil {
                                composerFocused = false
                            }
                        }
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
        .toolbar {
            #if os(iOS)
            ToolbarItemGroup(placement: .keyboard) {
                Spacer()
                Button("Done") { composerFocused = false }
                    .accessibilityIdentifier("keyboard-done")
            }
            #endif
        }
    }

    private var scrollKey: ChatScrollKey {
        ChatScrollKey(model: model)
    }

    @ViewBuilder
    private var messageScrollView: some View {
        #if os(iOS)
        ScrollViewReader { proxy in
            ScrollView {
                messagesStack
            }
            .defaultScrollAnchor(.bottom, for: .initialOffset)
            .onScrollPhaseChange { _, newPhase, context in
                // Evaluate the user's final scroll position only when their gesture
                // settles; doing this on every content size change fights the
                // programmatic scroll-to-bottom and can loop SwiftUI's layout.
                guard newPhase == .idle || newPhase == .decelerating else { return }
                let geometry = context.geometry
                let distance = geometry.contentSize.height
                    - (geometry.contentOffset.y + geometry.containerSize.height)
                let atBottom = distance <= 64
                if scrollFollow.isAtBottom != atBottom {
                    scrollFollow = ChatScrollFollowState(isAtBottom: atBottom)
                }
            }
            .onAppear {
                Task { @MainActor in
                    await Task.yield()
                    proxy.scrollTo(Self.bottomAnchorID, anchor: .bottom)
                }
            }
            .onChange(of: model.selectedBotID) { _, _ in
                scrollFollow = ChatScrollFollowState()
                Task { @MainActor in
                    await Task.yield()
                    proxy.scrollTo(Self.bottomAnchorID, anchor: .bottom)
                }
            }
            .onChange(of: scrollKey) { _, _ in
                guard scrollFollow.shouldFollowNewContent() else { return }
                proxy.scrollTo(Self.bottomAnchorID, anchor: .bottom)
            }
            .onChange(of: scrollToBottomRequest) { _, _ in
                scrollFollow = ChatScrollFollowState()
                proxy.scrollTo(Self.bottomAnchorID, anchor: .bottom)
            }
        }
        #else
        ScrollView {
            messagesStack
        }
        #endif
    }

    private var messagesStack: some View {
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
            #if os(iOS)
            Color.clear
                .frame(height: 1)
                .id(Self.bottomAnchorID)
            #endif
        }
        .padding(.vertical, SevnBrand.Spacing.sm)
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
        #elseif os(iOS)
            ChatThreadView(session: session, model: model)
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

#if os(iOS)
/// Phone chat layout: a compact bot picker and a full-height bot list/creation sheet,
/// instead of the Mac split view's short fixed-height BotListView.
struct IOSBotSwitcherView: View {
    @ObservedObject var session: Session
    @ObservedObject var model: ChatModel
    @State private var showBots = false

    var body: some View {
        HStack(spacing: SevnBrand.Spacing.sm) {
            Menu {
                if session.bots.isEmpty {
                    Text("No bots yet")
                } else {
                    ForEach(session.bots, id: \.id) { bot in
                        Button(bot.name) {
                            model.selectedBotID = bot.id
                        }
                    }
                }
            } label: {
                HStack(spacing: 4) {
                    Text(model.selectedBot?.name ?? "Choose a bot")
                        .font(.headline)
                        .foregroundStyle(SevnBrand.bodyText)
                    Image(systemName: "chevron.down")
                        .font(.caption)
                        .foregroundStyle(SevnBrand.mutedText)
                }
            }
            .accessibilityIdentifier("bot-picker")
            Spacer(minLength: 0)
            Button("Bots") { showBots = true }
                .accessibilityIdentifier("bot-list-button")
        }
        .padding(.horizontal, SevnBrand.Spacing.md)
        .padding(.vertical, SevnBrand.Spacing.sm)
        .background(SevnBrand.surface)
        .clipShape(RoundedRectangle(cornerRadius: SevnBrand.Radius.md))
        .sheet(isPresented: $showBots) {
            NavigationStack {
                BotListView(session: session, model: model)
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                    .navigationTitle("Bots")
                    .toolbar {
                        ToolbarItem(placement: .confirmationAction) {
                            Button("Done") { showBots = false }
                        }
                    }
            }
        }
    }
}
#endif
