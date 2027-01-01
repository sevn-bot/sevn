import SevnKit
import SevnUI
import SwiftUI

struct IOSRootView: View {
    @ObservedObject var app: IOSAppModel
    @State private var showPairing = false
    @State private var pairingModel = PairingModel()

    var body: some View {
        NavigationStack {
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
                        NavigationLink(session.hostName) {
                            IOSSessionView(
                                session: session,
                                pendingAgentID: app.pendingAgentLink?.agentID
                            )
                            .id(app.pendingAgentLink?.agentID ?? "")
                        }
                    }
                }
                if let error = app.errorMessage {
                    Section {
                        Text(error).foregroundStyle(.red)
                    }
                }
            }
            .navigationTitle("sevn")
            .sheet(isPresented: $showPairing) {
                PairingView(model: pairingModel, app: app)
            }
            .onOpenURL { url in
                app.handleIncomingURL(url)
                if app.pairingLink != nil {
                    showPairing = true
                }
            }
        }
    }
}

struct IOSSessionView: View {
    @ObservedObject var session: Session
    @StateObject private var chat: ChatModel
    let pendingAgentID: String?

    init(session: Session, pendingAgentID: String? = nil) {
        self.session = session
        self.pendingAgentID = pendingAgentID
        _chat = StateObject(wrappedValue: ChatModel(session: session))
    }

    var body: some View {
        TabView {
            ChatView(session: session, model: chat)
                .tabItem { Label("Chat", systemImage: "bubble.left") }
            IOSBotPanel(session: session, chat: chat)
                .tabItem { Label("Bot", systemImage: "slider.horizontal.3") }
        }
        .task(id: pendingAgentID) {
            guard let agentID = pendingAgentID,
                  let bot = session.agentsByBot.first(where: { _, agents in
                      agents.contains(where: { $0.id == agentID })
                  })?.key else {
                return
            }
            chat.selectedBotID = bot
            chat.selectedAgentID = agentID
        }
    }
}

struct IOSBotPanel: View {
    @ObservedObject var session: Session
    @ObservedObject var chat: ChatModel
    @StateObject private var computer: ComputerModel

    init(session: Session, chat: ChatModel) {
        self.session = session
        self.chat = chat
        let botID = chat.selectedBot?.id ?? ""
        _computer = StateObject(wrappedValue: ComputerModel(session: session, botID: botID))
    }

    var body: some View {
        if let bot = chat.selectedBot {
            TabView {
                SettingsView(session: session, bot: bot)
                ComputerPanelView(model: computer)
                    .tabItem { Label("Computer", systemImage: "display") }
            }
        } else {
            Text("Create or choose a bot to see its details.")
        }
    }
}
