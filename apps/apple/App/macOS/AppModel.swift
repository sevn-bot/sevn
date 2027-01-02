import AppKit
import Combine
import Foundation
import SevnContracts
import SevnKit
import SevnUI
import SwiftUI
import UserNotifications

enum MacSection: String, CaseIterable, Identifiable {
    case chat
    case settings
    case permissions

    var id: String { rawValue }

    var title: String {
        switch self {
        case .chat: return "Chat"
        case .settings: return "Settings"
        case .permissions: return "Permissions"
        }
    }
}

@MainActor
final class MacAppModel: ObservableObject, HostMessageSending {
    @Published var hostManager: HostManager
    @Published var permissions: PermissionsModel
    @Published var session: Session?
    @Published var chat: ChatModel?
    @Published var quickPrompt: QuickPromptModel
    let hotKeySettings: HotKeySettingsModel
    @Published var profiles: [HostProfile] = []
    @Published var selectedSection: MacSection = .chat
    @Published var errorMessage: String?
    @Published var runningAgents = 0
    @Published var showCLIChoice = false
    @Published var updatesConfigured = false
    @Published var updateMessage: String?

    private var cancellables = Set<AnyCancellable>()
    private var sessionCancellables = Set<AnyCancellable>()
    private var bootstrapGate = BootstrapGate()
    private var selectedSessionProfile: HostProfile?
    private var sessionStartInFlight = false
    private var sessionIsResetting = false
    private let hotKey = GlobalHotKey()
    private let updates = UpdateController()
    private let screenIndicator = ScreenIndicatorController()
    private var quickPromptWindow: NSWindow?
    var screenMedia: LinkScreenMedia?

    init() {
        let manager = HostManager()
        self.hostManager = manager
        self.permissions = PermissionsModel()
        self.quickPrompt = QuickPromptModel(sender: QuickPromptProxy())
        let hotKeySettings = HotKeySettingsModel()
        self.hotKeySettings = hotKeySettings
        self.updatesConfigured = updates.isConfigured
        (quickPrompt.sender as? QuickPromptProxy)?.model = self
        hotKeySettings.onUpdate = { [weak self] config in
            self?.updateHotKey(config)
        }
        registerHotKey(hotKeySettings.config)
        if let warning = hotKeySettings.errorMessage, quickPrompt.hotKeyError == nil {
            quickPrompt.hotKeyError = warning
        }
        hostManager.objectWillChange.sink { [weak self] _ in
            self?.objectWillChange.send()
        }
        .store(in: &cancellables)
        hostManager.$status
            .removeDuplicates()
            .receive(on: RunLoop.main)
            .sink { [weak self] next in
                guard next == .running else { return }
                Task { @MainActor [weak self] in
                    await self?.startSessionIfNeeded()
                }
            }
            .store(in: &cancellables)
        permissions.objectWillChange.sink { [weak self] _ in
            self?.objectWillChange.send()
        }
        .store(in: &cancellables)
        NotificationCenter.default.publisher(for: .sevnQuickPrompt)
            .receive(on: RunLoop.main)
            .sink { [weak self] _ in
                self?.openQuickPrompt()
            }
            .store(in: &cancellables)
        NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)
            .receive(on: RunLoop.main)
            .sink { [weak self] _ in
                self?.permissions.refresh()
            }
            .store(in: &cancellables)
        NotificationCenter.default.publisher(for: NSApplication.willTerminateNotification)
            .sink { [weak self] _ in
                MainActor.assumeIsolated {
                    self?.hostManager.handleQuitSync()
                }
            }
            .store(in: &cancellables)
        configureSession()
    }

    private func configureSession() {
        do {
            let profiles = try HostProfiles.load()
            let managedLocal = HostManager.managedHostProfile(
                persistedProfiles: profiles,
                localProfile: hostManager.localProfile
            )
            self.profiles = profiles.isEmpty ? [managedLocal] : profiles
            if profiles.isEmpty {
                try? HostProfiles.save(self.profiles)
            }
            let local = selectedSessionProfile ?? managedLocal
            let eventLog = try EventLog(directory: EventLog.defaultDirectory(), hostID: local.hostID)
            screenMedia?.stopAll()
            screenMedia?.video.close()
            let video = LinkVideo()
            let media = LinkScreenMedia(video: video)
            screenMedia = media
            let connection = FallbackConnection(profile: local, video: video)
            let session = Session(connection: connection, eventLog: eventLog, hostName: local.name)
            session.onNotification = { [weak self] notification in
                self?.postNotification(notification)
            }
            self.session = session
            let chat = ChatModel(session: session)
            self.chat = chat
            sessionCancellables.removeAll()
            session.$bots
                .receive(on: RunLoop.main)
                .sink { [weak self] bots in
                    guard let self else { return }
                    if self.quickPrompt.lastBotID == nil {
                        self.quickPrompt.rememberBot(chat.selectedBot?.id ?? bots.first?.id ?? "")
                    }
                    self.updateRunningAgents()
                }
                .store(in: &sessionCancellables)
            session.$agentsByBot
                .receive(on: RunLoop.main)
                .sink { [weak self] _ in
                    self?.updateRunningAgents()
                }
                .store(in: &sessionCancellables)
            session.$screenSessions
                .receive(on: RunLoop.main)
                .sink { [weak self, weak session] sessions in
                    guard let self, let session else { return }
                    self.screenIndicator.update(sessions: sessions, session: session)
                }
                .store(in: &sessionCancellables)
            chat.$selectedBotID
                .receive(on: RunLoop.main)
                .sink { [weak self] botID in
                    if let botID { self?.quickPrompt.rememberBot(botID) }
                }
                .store(in: &sessionCancellables)
        } catch {
            errorMessage = String(describing: error)
        }
    }

    private func resetSession(profile: HostProfile? = nil) async {
        sessionIsResetting = true
        defer { sessionIsResetting = false }
        if let session {
            await session.stop()
        }
        selectedSessionProfile = profile
        configureSession()
    }

    func bootstrap() async {
        guard bootstrapGate.claim() else { return }
        await BootstrapGate.run { [weak self] in
            guard let self else { return }
            await self.performBootstrap()
        }
    }

    private func performBootstrap() async {
        if updatesConfigured {
            updates.start()
        }
        requestNotificationPermission()
        if await hostManager.startUnlessCLIConflict() {
            await startSessionIfNeeded()
        } else if hostManager.cliHostRunning {
            showCLIChoice = true
        } else {
            errorMessage = hostManager.lastError ?? hostManager.status.title
        }
    }

    private func startSessionIfNeeded() async {
        guard let session else { return }
        guard !sessionIsResetting, !sessionStartInFlight else { return }
        guard session.status == .idle || session.status == .closed else { return }
        sessionStartInFlight = true
        defer { sessionStartInFlight = false }
        if hostManager.managesAgent && hostManager.status != .running {
            let ready = await hostManager.waitForRunning()
            guard ready else {
                if hostManager.status == .requiresApproval {
                    errorMessage = nil
                } else {
                    errorMessage = hostManager.lastError
                        ?? "Host is not ready: \(hostManager.status.title)"
                }
                return
            }
        }
        guard session.status == .idle || session.status == .closed else { return }
        do {
            try await session.start()
            errorMessage = nil
            if let first = session.bots.first, chat?.selectedBotID == nil {
                chat?.selectedBotID = first.id
                quickPrompt.rememberBot(first.id)
            }
        } catch {
            errorMessage = SyncAbortedError.startErrorMessage(for: error)
        }
    }

    func send(text: String, botID: String) async throws {
        guard let session else {
            throw ConnectionError.notConnected
        }
        _ = try await session.sendMessage(botID: botID, text: text)
    }

    func openQuickPrompt() {
        if quickPromptWindow == nil {
            let hosting = NSHostingController(rootView: QuickPromptView(model: quickPrompt))
            let window = NSWindow(contentViewController: hosting)
            window.title = "Quick Prompt"
            window.styleMask = [.titled, .closable]
            window.isReleasedWhenClosed = false
            window.center()
            quickPromptWindow = window
        }
        NSApp.activate(ignoringOtherApps: true)
        quickPromptWindow?.makeKeyAndOrderFront(nil)
    }

    @discardableResult
    func updateHotKey(_ config: HotKeyConfig) -> String? {
        registerHotKey(config)
        return quickPrompt.hotKeyError
    }

    private func registerHotKey(_ requested: HotKeyConfig) {
        let candidates = [requested] + HotKeyConfig.quickPromptFallbacks.filter { $0 != requested }
        var lastStatus: OSStatus = noErr
        for candidate in candidates {
            let status = hotKey.register(candidate)
            if status == noErr {
                quickPrompt.hotKey = candidate
                quickPrompt.hotKeyError = candidate == requested
                    ? nil
                    : "\(requested.label) is unavailable; using \(candidate.label)."
                return
            }
            lastStatus = status
        }
        quickPrompt.hotKey = requested
        quickPrompt.hotKeyError = "Could not register \(requested.label) (error \(lastStatus))."
    }

    func useAppHost() async {
        guard await hostManager.useAppHost() else {
            errorMessage = hostManager.lastError
            return
        }
        showCLIChoice = false
        await resetSession()
        await startSessionIfNeeded()
    }

    func stopHost() async {
        if await hostManager.stop() {
            await session?.stop()
        } else {
            errorMessage = hostManager.lastError ?? hostManager.status.title
        }
    }

    func startHost() async {
        if await hostManager.startUnlessCLIConflict() {
            if selectedSessionProfile != nil {
                await resetSession(profile: nil)
            }
            await startSessionIfNeeded()
        } else if hostManager.cliHostRunning {
            showCLIChoice = true
        } else {
            errorMessage = hostManager.lastError ?? hostManager.status.title
        }
    }

    func connectToRunningHost() {
        showCLIChoice = false
        guard let profile = hostManager.connectToRunningHost() else {
            errorMessage = hostManager.lastError
            return
        }
        sessionIsResetting = true
        Task {
            await resetSession(profile: profile)
            await startSessionIfNeeded()
        }
    }

    private func updateRunningAgents() {
        guard let session else {
            runningAgents = 0
            return
        }
        runningAgents = session.agentsByBot.values.flatMap { $0 }.filter { $0.status == .running }.count
    }

    private func requestNotificationPermission() {
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound]) { _, _ in }
    }

    private func postNotification(_ notification: SevnNotification) {
        guard notification.priority != "silent" else { return }
        let content = UNMutableNotificationContent()
        content.title = notification.title
        content.body = notification.body
        content.sound = .default
        let request = UNNotificationRequest(
            identifier: UUID().uuidString,
            content: content,
            trigger: nil
        )
        UNUserNotificationCenter.current().add(request)
    }

    func revealLogs() {
        hostManager.revealLogs()
    }

    func checkForUpdates() {
        updates.checkForUpdates()
        updateMessage = updates.message
    }
}

/// Breaks the init-time reference cycle between the model and its quick prompt sender.
@MainActor
private final class QuickPromptProxy: HostMessageSending {
    weak var model: MacAppModel?

    func send(text: String, botID: String) async throws {
        guard let model else { throw ConnectionError.notConnected }
        try await model.send(text: text, botID: botID)
    }
}

struct MacRootView: View {
    @ObservedObject var model: MacAppModel

    var body: some View {
        NavigationSplitView {
            VStack(alignment: .leading, spacing: SevnBrand.Spacing.md) {
                Text("sevn")
                    .font(.title2.bold())
                    .foregroundStyle(SevnBrand.bodyText)
                ForEach(MacSection.allCases) { section in
                    Button(section.title) {
                        model.selectedSection = section
                    }
                    .buttonStyle(.plain)
                    .padding(.vertical, 4)
                    .foregroundStyle(
                        model.selectedSection == section ? SevnBrand.primary : SevnBrand.bodyText
                    )
                }
                Divider()
                HostStatusBadge(model: model)
                Spacer()
            }
            .padding(SevnBrand.Spacing.lg)
            .frame(minWidth: 180, maxHeight: .infinity, alignment: .topLeading)
            .background(SevnBrand.surface)
        } detail: {
            detail
        }
        .alert("A sevn host is already running", isPresented: $model.showCLIChoice) {
            Button("Use the app's host") { Task { await model.useAppHost() } }
            if model.hostManager.cliProfile != nil {
                Button("Connect to the running host") { model.connectToRunningHost() }
            }
            Button("Cancel", role: .cancel) {}
        } message: {
            if case .failed(let reason) = model.hostManager.status {
                Text(reason)
            } else {
                Text(model.hostManager.cliConflictMessage)
            }
        }
    }

    @ViewBuilder
    private var detail: some View {
        switch model.selectedSection {
        case .chat:
            if let session = model.session, let chat = model.chat {
                VStack(spacing: 0) {
                    if let error = model.errorMessage {
                        Text(error)
                            .font(.caption)
                            .foregroundStyle(SevnBrand.accent)
                            .padding(.horizontal, SevnBrand.Spacing.lg)
                            .padding(.top, SevnBrand.Spacing.sm)
                    }
                    ChatView(session: session, model: chat)
                }
            } else {
                Text(model.errorMessage ?? "Starting…")
                    .foregroundStyle(SevnBrand.mutedText)
            }
        case .settings:
            VStack(spacing: 0) {
                HotKeySettingsView(model: model.hotKeySettings)
                Divider()
                if let session = model.session, let bot = model.chat?.selectedBot {
                    SettingsView(session: session, bot: bot, media: model.screenMedia)
                        .id("\(bot.id)-\(ObjectIdentifier(session).hashValue)")
                } else {
                    Text("Select a bot first")
                        .foregroundStyle(SevnBrand.mutedText)
                        .padding()
                }
            }
        case .permissions:
            PermissionsGuideView(model: model.permissions)
        }
    }
}

struct HostStatusBadge: View {
    @ObservedObject var model: MacAppModel

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 6) {
                Circle()
                    .fill(color)
                    .frame(width: 8, height: 8)
                Text(model.hostManager.status.title)
                    .font(.caption)
                    .foregroundStyle(SevnBrand.bodyText)
            }
            if model.hostManager.status == .crashLoop {
                Text(model.hostManager.crashLogTail)
                    .font(.system(.caption2, design: .monospaced))
                    .lineLimit(6)
                    .foregroundStyle(SevnBrand.mutedText)
                HStack {
                    Button("Restart") { Task { await model.hostManager.restart() } }
                    Button("Reveal logs") { model.revealLogs() }
                }
                .font(.caption)
            }
            if model.hostManager.status == .requiresApproval {
                Text("Allow sevn in Login Items & Extensions")
                    .font(.caption2)
                    .foregroundStyle(SevnBrand.warning)
            }
        }
    }

    private var color: Color {
        switch model.hostManager.status {
        case .running: return SevnBrand.success
        case .starting, .stopping: return SevnBrand.primary
        case .unhealthy, .crashLoop, .failed: return SevnBrand.accent
        case .requiresApproval: return SevnBrand.warning
        case .stopped: return SevnBrand.mutedText
        }
    }
}

struct MacMenuBarView: View {
    @ObservedObject var model: MacAppModel
    @Environment(\.openWindow) private var openWindow

    var body: some View {
        VStack(alignment: .leading, spacing: SevnBrand.Spacing.md) {
            HStack {
                Text("Host")
                    .font(.headline)
                Spacer()
                Text(model.hostManager.status.title)
                    .font(.caption)
            }
            Text("Running agents: \(model.runningAgents)")
                .font(.caption)
                .foregroundStyle(SevnBrand.mutedText)
            QuickPromptView(model: model.quickPrompt)
            Divider()
            Button("Open") {
                openWindow(id: "main")
                NSApp.activate(ignoringOtherApps: true)
            }
            Toggle(
                "Keep host running in background",
                isOn: Binding(
                    get: { model.hostManager.keepRunningInBackground },
                    set: { model.hostManager.keepRunningInBackground = $0 }
                )
            )
            Button("Stop host") { Task { await model.stopHost() } }
            Button("Start host") { Task { await model.startHost() } }
            Button("Reveal logs") { model.revealLogs() }
            Button("Check for Updates…") { model.checkForUpdates() }
                .disabled(!model.updatesConfigured)
            if let message = model.updateMessage {
                Text(message)
                    .font(.caption2)
                    .foregroundStyle(SevnBrand.mutedText)
            }
        }
        .padding(SevnBrand.Spacing.lg)
        .frame(width: 360)
    }
}
