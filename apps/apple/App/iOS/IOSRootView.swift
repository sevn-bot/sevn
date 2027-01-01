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
                if let session = app.session {
                    Section("Active host") {
                        NavigationLink(value: session.hostName) {
                            Text(session.hostName)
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
            .navigationDestination(for: String.self) { _ in
                if let session = app.session {
                    IOSSessionView(
                        session: session,
                        pendingAgentLink: app.pendingAgentLink,
                        onAgentOpened: { agentID in
                            app.finishAgentNotification(agentID: agentID)
                        }
                    )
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
                guard let link, app.activeProfile?.hostID == link.hostID,
                      let session = app.session else { return }
                if navigationPath.last != session.hostName {
                    navigationPath = [session.hostName]
                }
            }
            .onChange(of: app.session?.hostName) { _, name in
                guard let name, let link = app.pendingAgentLink,
                      app.activeProfile?.hostID == link.hostID else { return }
                if navigationPath.last != name {
                    navigationPath = [name]
                }
            }
        }
    }
}

struct IOSSessionView: View {
    @ObservedObject var session: Session
    @StateObject private var chat: ChatModel
    let pendingAgentLink: AgentDeepLink?
    let onAgentOpened: (String) -> Void

    init(
        session: Session,
        pendingAgentLink: AgentDeepLink? = nil,
        onAgentOpened: @escaping (String) -> Void = { _ in }
    ) {
        self.session = session
        self.pendingAgentLink = pendingAgentLink
        self.onAgentOpened = onAgentOpened
        _chat = StateObject(wrappedValue: ChatModel(session: session))
    }

    init(session: Session, pendingAgentID: String?) {
        self.init(
            session: session,
            pendingAgentLink: pendingAgentID.map { AgentDeepLink(hostID: "", agentID: $0) }
        )
    }

    var body: some View {
        TabView {
            ChatView(session: session, model: chat)
                .tabItem { Label("Chat", systemImage: "bubble.left") }
            IOSBotPanel(session: session, chat: chat)
                .tabItem { Label("Bot", systemImage: "slider.horizontal.3") }
        }
        .task(id: pendingAgentLink?.agentID) {
            guard let link = pendingAgentLink else { return }
            guard let bot = await Self.waitForAgent(agentID: link.agentID, botProvider: {
                session.agentsByBot.first(where: { _, agents in
                    agents.contains(where: { $0.id == link.agentID })
                })?.key
            }) else { return }
            chat.selectedBotID = bot
            chat.selectedAgentID = link.agentID
            onAgentOpened(link.agentID)
        }
    }

    /// Poll until the pushed agent id appears in the host's agents so cold-start taps work
    /// before the snapshot has arrived.
    @MainActor
    static func waitForAgent(
        agentID: String,
        pollInterval: Duration = .milliseconds(50),
        botProvider: @MainActor () -> String?
    ) async -> String? {
        while !Task.isCancelled {
            if let bot = botProvider() { return bot }
            try? await Task.sleep(for: pollInterval)
        }
        return nil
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
        }
    }
}
