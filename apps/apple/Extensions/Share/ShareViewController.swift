import SevnContracts
import SevnKit
import SwiftUI
import UIKit
@preconcurrency import UniformTypeIdentifiers

struct ShareEntry: Identifiable, Equatable, Sendable {
    let id: UUID
    let item: ShareItem

    init(id: UUID = UUID(), item: ShareItem) {
        self.id = id
        self.item = item
    }
}

@MainActor
final class ShareModel: ObservableObject {
    @Published var profiles: [RemoteHostProfile] = []
    @Published var selectedHostID: String = ""
    @Published var bots: [BotRecord] = []
    @Published var botID = ""
    @Published var caption = ""
    @Published var entries: [ShareEntry] = []
    @Published var tooLarge: [String] = []
    @Published var loadErrors: [String] = []
    @Published var status: String?
    @Published var sending = false

    var items: [ShareItem] { entries.map(\.item) }

    let profileStore = AppGroupProfileStore()
    let keyStore = DeviceKeyStore()
    let extensionContext: NSExtensionContext?
    private let connectionFactory: @Sendable (RemoteHostProfile, DeviceKeyStore) throws -> any Connection

    init(
        extensionContext: NSExtensionContext?,
        connectionFactory: @escaping @Sendable (RemoteHostProfile, DeviceKeyStore) throws -> any Connection = { profile, keyStore in
            try RemoteConnectionFactory.makeConnection(profile: profile, keyStore: keyStore)
        }
    ) {
        self.extensionContext = extensionContext
        self.connectionFactory = connectionFactory
        profiles = (try? profileStore.load()) ?? []
        selectedHostID = profiles.first?.hostID ?? ""
    }

    func load() async {
        guard let inputItems = extensionContext?.inputItems as? [NSExtensionItem] else { return }
        var providers: [NSItemProvider] = []
        for input in inputItems {
            providers.append(contentsOf: input.attachments ?? [])
        }
        let loaded = await ShareItemLoader.load(providers: providers)
        entries = loaded.items.map { ShareEntry(item: $0) }
        tooLarge = loaded.tooLarge
        loadErrors = loaded.errors
        var problems: [String] = []
        if !loaded.errors.isEmpty {
            problems.append(loaded.errors.joined(separator: "\n"))
        }
        if !tooLarge.isEmpty {
            problems.append("Too large (not sent): \(tooLarge.joined(separator: ", "))")
        }
        if !problems.isEmpty {
            status = problems.joined(separator: "\n")
        } else if entries.isEmpty {
            status = "Nothing to share"
        }
        await loadBots()
    }

    func loadBots() async {
        guard let profile = profiles.first(where: { $0.hostID == selectedHostID }) else {
            bots = []
            botID = ""
            return
        }
        do {
            let connection = try connectionFactory(profile, keyStore)
            try await connection.connect()
            defer { Task { await connection.close() } }
            let listed = try await Calls(connection: connection).botsList()
            guard selectedHostID == profile.hostID else { return }
            bots = listed
            if !listed.contains(where: { $0.id == botID }) {
                botID = listed.first?.id ?? ""
            }
            if let current = status, current.hasPrefix("Could not load bots") {
                status = nil
            }
        } catch {
            if selectedHostID == profile.hostID {
                bots = []
                botID = ""
                status = "Could not load bots: \(error.localizedDescription)"
            }
        }
    }

    func submit() async {
        guard let profile = profiles.first(where: { $0.hostID == selectedHostID }) else {
            status = "Choose a host"
            return
        }
        guard !entries.isEmpty else {
            status = "Nothing to share"
            return
        }
        guard !botID.isEmpty else {
            status = "Choose a bot"
            return
        }
        sending = true
        defer { sending = false }
        do {
            let connection = try connectionFactory(profile, keyStore)
            try await connection.connect()
            defer { Task { await connection.close() } }
            let transport = ConnectionShareTransport(connection: connection)
            let service = ShareExtensionService(transport: transport)
            // Remove each item as soon as the host accepts it, so a retry after a partial
            // failure can never send a finished item twice (including after caption/bot edits).
            while let entry = entries.first {
                _ = try await service.submit(
                    entry.item,
                    botID: botID,
                    caption: caption,
                    operationID: entry.id.uuidString.lowercased()
                )
                removeTemporaryFile(for: entry)
                entries.removeAll { $0.id == entry.id }
            }
            if tooLarge.isEmpty {
                status = "Sent"
            } else {
                status = "Sent; too large (not sent): \(tooLarge.joined(separator: ", "))"
            }
            cleanupTemporaryFiles()
            extensionContext?.completeRequest(returningItems: nil)
        } catch {
            status = error.localizedDescription
        }
    }

    private func removeTemporaryFile(for entry: ShareEntry) {
        if case .fileURL(_, _, let url, _) = entry.item {
            try? FileManager.default.removeItem(at: url)
        }
    }

    func cancel() {
        cleanupTemporaryFiles()
        extensionContext?.cancelRequest(withError: NSError(
            domain: "bot.sevn.share",
            code: 1,
            userInfo: [NSLocalizedDescriptionKey: "cancelled"]
        ))
    }

    private func cleanupTemporaryFiles() {
        for entry in entries {
            if case .fileURL(_, _, let url, _) = entry.item {
                try? FileManager.default.removeItem(at: url)
            }
        }
    }
}

struct ShareView: View {
    @ObservedObject var model: ShareModel

    var body: some View {
        NavigationStack {
            Form {
                Picker("Host", selection: $model.selectedHostID) {
                    ForEach(model.profiles) { profile in
                        Text(profile.name).tag(profile.hostID)
                    }
                }
                .onChange(of: model.selectedHostID) { _, _ in
                    model.botID = ""
                    Task { await model.loadBots() }
                }
                if model.bots.isEmpty {
                    Text("No bots available for this host.")
                        .foregroundStyle(.secondary)
                } else {
                    Picker("Bot", selection: $model.botID) {
                        ForEach(model.bots, id: \.id) { bot in
                            Text(bot.name.isEmpty ? bot.id : bot.name).tag(bot.id)
                        }
                    }
                    .accessibilityIdentifier("share-bot-picker")
                }
                TextField("Message or caption", text: $model.caption)
                Section("Items") {
                    ForEach(model.entries) { entry in
                        Text(describe(entry.item))
                    }
                    ForEach(model.tooLarge, id: \.self) { name in
                        Text("\(name): too large (over 25 MiB), not sent")
                            .foregroundStyle(.red)
                    }
                    ForEach(model.loadErrors, id: \.self) { message in
                        Text(message)
                            .foregroundStyle(.red)
                    }
                }
                if let status = model.status {
                    Text(status).foregroundStyle(.secondary)
                }
            }
            .navigationTitle("Share to sevn")
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { model.cancel() }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Send") { Task { await model.submit() } }
                        .disabled(model.sending || model.botID.isEmpty || model.entries.isEmpty)
                }
            }
        }
    }

    private func describe(_ item: ShareItem) -> String {
        item.displayName
    }
}

final class ShareViewController: UIViewController {
    private var model: ShareModel?

    override func viewDidLoad() {
        super.viewDidLoad()
        let model = ShareModel(extensionContext: extensionContext)
        self.model = model
        let host = UIHostingController(rootView: ShareView(model: model))
        addChild(host)
        view.addSubview(host.view)
        host.view.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            host.view.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            host.view.trailingAnchor.constraint(equalTo: view.trailingAnchor),
            host.view.topAnchor.constraint(equalTo: view.topAnchor),
            host.view.bottomAnchor.constraint(equalTo: view.bottomAnchor),
        ])
        host.didMove(toParent: self)
        Task { await model.load() }
    }
}
