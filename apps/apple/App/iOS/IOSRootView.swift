import Combine
import SevnKit
import SevnUI
import SwiftUI

struct IOSRootView: View {
    @ObservedObject var app: IOSAppModel
    @State private var showPairing = false
    @State private var pairingModel = PairingModel()
    @State private var navigationPath: [String] = []

    var body: some View {
        NavigationStack(path: $navigationPath) {
            List {
                Section("Hosts") {
                    ForEach(app.profiles) { profile in
                        Button {
                            Task { await app.openProfile(profile) }
                        } label: {
                            VStack(alignment: .leading, spacing: 2) {
                                Text(profile.name).font(.headline)
                                Text(profile.hostID).font(.caption).foregroundStyle(.secondary)
                            }
                        }
                    }
                    Button("Pair a host") {
                        pairingModel = PairingModel()
                        showPairing = true
                    }
                    .accessibilityIdentifier("pair-host")
                }
                if let profile = app.activeProfile, app.session(for: profile.hostID) != nil {
                    Section("Active host") {
                        // Navigate by host id, never by display name (two hosts may share a name).
                        NavigationLink(value: profile.hostID) {
                            Text(profile.name)
                        }
                        .accessibilityIdentifier("active-host-link")
                    }
                }
                if let error = app.errorMessage {
                    Section {
                        Text(error).foregroundStyle(.red)
                    }
                }
            }
            .navigationTitle("sevn")
            .navigationDestination(for: String.self) { hostID in
                if let session = app.session(for: hostID) {
                    IOSSessionView(
                        session: session,
                        connectionPhase: app.connectionPhase,
                        pendingAgentLink: app.pendingAgentLink,
                        onAgentOpened: { agentID in
                            app.finishAgentNotification(agentID: agentID)
                        },
                        onAgentNotFound: { _ in
                            app.clearPendingAgentLink()
                        },
                        onRetry: {
                            Task { await app.retryActiveProfile() }
                        }
                    )
                    .id(session.instanceID)
                } else if let profile = app.profiles.first(where: { $0.hostID == hostID }) {
                    if app.activeProfile?.hostID == hostID,
                       case .offline(let message) = app.connectionPhase {
                        IOSHostOfflineView(message: message) {
                            Task { await app.openProfile(profile) }
                        }
                    } else {
                        ProgressView("Opening host…")
                            .task {
                                if app.activeProfile?.hostID != hostID
                                    || app.session(for: hostID) == nil {
                                    await app.openProfile(profile)
                                }
                            }
                    }
                } else {
                    Text("This host is no longer paired.")
                        .foregroundStyle(SevnBrand.mutedText)
                }
            }
            .sheet(isPresented: $showPairing) {
                PairingView(model: pairingModel, app: app)
                    .onAppear {
                        if let link = app.takePairingLink() {
                            pairingModel.prefill(link)
                        }
                    }
            }
            .onOpenURL { url in
                app.handleIncomingURL(url)
                if let link = app.takePairingLink() {
                    pairingModel = PairingModel()
                    pairingModel.prefill(link)
                    showPairing = true
                }
            }
            .onChange(of: app.pairingLink) { _, link in
                guard let link else { return }
                pairingModel = PairingModel()
                pairingModel.prefill(link)
                showPairing = true
                _ = app.takePairingLink()
            }
            .onChange(of: app.pendingAgentLink) { _, link in
                guard let link else { return }
                if navigationPath.last != link.hostID {
                    navigationPath = [link.hostID]
                }
            }
            .onChange(of: app.session?.instanceID) { _, _ in
                guard let link = app.pendingAgentLink else { return }
                if navigationPath.last != link.hostID {
                    navigationPath = [link.hostID]
                }
            }
        }
    }
}

struct IOSHostOfflineView: View {
    let message: String
    let onRetry: () -> Void

    var body: some View {
        VStack(spacing: SevnBrand.Spacing.md) {
            Text("Host offline")
                .font(.headline)
                .foregroundStyle(SevnBrand.bodyText)
                .accessibilityIdentifier("host-offline-title")
            if !message.isEmpty {
                Text(message)
                    .font(.caption)
                    .foregroundStyle(SevnBrand.mutedText)
                    .multilineTextAlignment(.center)
            }
            Button("Retry", action: onRetry)
                .buttonStyle(.borderedProminent)
                .accessibilityIdentifier("host-offline-retry")
        }
        .padding(SevnBrand.Spacing.lg)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(SevnBrand.page)
    }
}

struct IOSSessionView: View {
    private enum SessionTab {
        case chat
        case bot
    }

    private struct BannerState {
        let text: String
        let detail: String?
        let reconnecting: Bool
    }

    @ObservedObject var session: Session
    @StateObject private var chat: ChatModel
    @State private var tab: SessionTab = .chat
    let connectionPhase: IOSSessionConnectionPhase
    let pendingAgentLink: AgentDeepLink?
    let onAgentOpened: (String) -> Void
    let onAgentNotFound: (String) -> Void
    let onRetry: () -> Void

    init(
        session: Session,
        connectionPhase: IOSSessionConnectionPhase = .online,
        pendingAgentLink: AgentDeepLink? = nil,
        onAgentOpened: @escaping (String) -> Void = { _ in },
        onAgentNotFound: @escaping (String) -> Void = { _ in },
        onRetry: @escaping () -> Void = {}
    ) {
        self.session = session
        self.connectionPhase = connectionPhase
        self.pendingAgentLink = pendingAgentLink
        self.onAgentOpened = onAgentOpened
        self.onAgentNotFound = onAgentNotFound
        self.onRetry = onRetry
        _chat = StateObject(wrappedValue: ChatModel(session: session))
    }

    init(session: Session, pendingAgentID: String?) {
        self.init(
            session: session,
            pendingAgentLink: pendingAgentID.map { AgentDeepLink(hostID: "", agentID: $0) }
        )
    }

    var body: some View {
        VStack(spacing: 0) {
            if let banner = bannerState {
                HStack(spacing: SevnBrand.Spacing.sm) {
                    if banner.reconnecting {
                        ProgressView()
                            .controlSize(.small)
                    }
                    VStack(alignment: .leading, spacing: 2) {
                        Text(banner.text)
                            .font(.subheadline.weight(.semibold))
                            .foregroundStyle(SevnBrand.bodyText)
                        if let detail = banner.detail, !detail.isEmpty {
                            Text(detail)
                                .font(.caption)
                                .foregroundStyle(SevnBrand.mutedText)
                                .lineLimit(2)
                        }
                    }
                    Spacer(minLength: 0)
                    Button("Retry") { onRetry() }
                        .accessibilityIdentifier("session-retry")
                }
                .padding(.horizontal, SevnBrand.Spacing.md)
                .padding(.vertical, SevnBrand.Spacing.sm)
                .background(SevnBrand.surfaceRaised)
            }
            Group {
                switch tab {
                case .chat:
                    ChatView(session: session, model: chat)
                case .bot:
                    IOSBotPanel(session: session, chat: chat)
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            Divider()
            HStack(spacing: 0) {
                tabButton(.chat, title: "Chat", systemImage: "bubble.left", identifier: "session-tab-chat")
                tabButton(.bot, title: "Bot", systemImage: "slider.horizontal.3", identifier: "session-tab-bot")
            }
            .padding(.top, 6)
            .padding(.bottom, 4)
            .background(SevnBrand.surface)
        }
        .background(SevnBrand.page)
        .task(id: pendingAgentLink?.agentID) {
            guard let link = pendingAgentLink else { return }
            let found = await Self.applyPendingAgent(
                link: link,
                session: session,
                chat: chat,
                timeout: .seconds(5)
            )
            guard !Task.isCancelled else { return }
            if found {
                onAgentOpened(link.agentID)
            } else {
                onAgentNotFound(link.agentID)
            }
        }
    }

    private var bannerState: BannerState? {
        if case .offline(let message) = connectionPhase {
            return BannerState(text: "Host offline", detail: message, reconnecting: false)
        }
        if connectionPhase == .connecting
            || session.status == .connecting
            || session.status == .reconnecting {
            return BannerState(text: "Reconnecting…", detail: nil, reconnecting: true)
        }
        if connectionPhase == .online && session.status == .closed {
            return BannerState(text: "Host offline", detail: nil, reconnecting: false)
        }
        return nil
    }

    private func tabButton(
        _ value: SessionTab,
        title: String,
        systemImage: String,
        identifier: String
    ) -> some View {
        Button {
            tab = value
        } label: {
            VStack(spacing: 3) {
                Image(systemName: systemImage)
                    .font(.system(size: 18, weight: .medium))
                Text(title)
                    .font(.caption.weight(tab == value ? .semibold : .regular))
            }
            .foregroundStyle(tab == value ? SevnBrand.primary : SevnBrand.mutedText)
            .frame(maxWidth: .infinity)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier(identifier)
    }

    /// Resolve a pending notification link onto the chat, reporting a missing agent
    /// instead of polling forever.
    @MainActor
    static func applyPendingAgent(
        link: AgentDeepLink,
        session: Session,
        chat: ChatModel,
        timeout: Duration = .seconds(5)
    ) async -> Bool {
        let bot = await waitForAgent(
            agentID: link.agentID,
            session: session,
            timeout: timeout
        ) {
            session.agentsByBot.first(where: { _, agents in
                agents.contains(where: { $0.id == link.agentID })
            })?.key
        }
        guard !Task.isCancelled else { return false }
        if let bot {
            chat.selectedBotID = bot
            chat.selectedAgentID = link.agentID
            return true
        }
        chat.errorMessage = "Agent wasn't found on this host."
        return false
    }

    /// Observe the session's published agent map until the pushed agent appears or the
    /// lookup times out, instead of polling forever.
    @MainActor
    static func waitForAgent(
        agentID: String,
        session: Session,
        timeout: Duration = .seconds(5),
        botProvider: @escaping @MainActor () -> String?
    ) async -> String? {
        if let bot = botProvider() { return bot }
        let state = AgentWaitState()
        return await withTaskCancellationHandler {
            await withCheckedContinuation { continuation in
                state.install(continuation)
                state.cancellable = session.agentsPublisher.sink { _ in
                    Task { @MainActor in
                        // objectWillChange/publisher fires before the mutation lands.
                        await Task.yield()
                        if let bot = botProvider() {
                            state.finish(bot)
                        }
                    }
                }
                state.timer = Task { @MainActor in
                    try? await Task.sleep(for: timeout)
                    if !Task.isCancelled {
                        state.finish(nil)
                    }
                }
            }
        } onCancel: {
            Task { @MainActor in state.finish(nil) }
        }
    }
}

struct IOSBotPanel: View {
    @ObservedObject var session: Session
    @ObservedObject var chat: ChatModel

    var body: some View {
        if let bot = chat.selectedBot {
            // `SettingsView` owns the bot's ComputerModel (including its Computer tab). Keying
            // the whole view by the selected bot id recreates that model on every bot switch.
            SettingsView(session: session, bot: bot)
                .id(bot.id)
        } else {
            Text("Create or choose a bot to see its details.")
                .foregroundStyle(SevnBrand.mutedText)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .background(SevnBrand.page)
        }
    }
}

@MainActor
private final class AgentWaitState {
    private var continuation: CheckedContinuation<String?, Never>?
    private var finished = false
    var cancellable: AnyCancellable?
    var timer: Task<Void, Never>?

    func install(_ continuation: CheckedContinuation<String?, Never>) {
        if finished {
            continuation.resume(returning: nil)
        } else {
            self.continuation = continuation
        }
    }

    func finish(_ value: String?) {
        guard !finished else { return }
        finished = true
        timer?.cancel()
        timer = nil
        cancellable?.cancel()
        cancellable = nil
        continuation?.resume(returning: value)
        continuation = nil
    }
}
