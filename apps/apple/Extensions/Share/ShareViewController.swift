import SevnKit
import SwiftUI
import UIKit
@preconcurrency import UniformTypeIdentifiers

@MainActor
final class ShareModel: ObservableObject {
    @Published var profiles: [RemoteHostProfile] = []
    @Published var selectedHostID: String = ""
    @Published var botID = ""
    @Published var caption = ""
    @Published var items: [ShareItem] = []
    @Published var status: String?
    @Published var sending = false

    let profileStore = AppGroupProfileStore()
    let keyStore = DeviceKeyStore()
    let extensionContext: NSExtensionContext?

    init(extensionContext: NSExtensionContext?) {
        self.extensionContext = extensionContext
        profiles = (try? profileStore.load()) ?? []
        selectedHostID = profiles.first?.hostID ?? ""
    }

    func load() async {
        guard let inputItems = extensionContext?.inputItems as? [NSExtensionItem] else { return }
        for input in inputItems {
            for provider in input.attachments ?? [] {
                if provider.hasItemConformingToTypeIdentifier(UTType.url.identifier),
                   let loaded = await Self.loadValue(provider, type: UTType.url.identifier) {
                    switch loaded {
                    case .url(let url):
                        items.append(.url(url))
                    case .text(let text):
                        items.append(.text(text))
                    case .data(let data, let type):
                        items.append(.file(name: "file", mime: type, data: data))
                    }
                } else if provider.hasItemConformingToTypeIdentifier(UTType.plainText.identifier),
                          let loaded = await Self.loadValue(provider, type: UTType.plainText.identifier),
                          case .text(let text) = loaded {
                    items.append(.text(text))
                } else if provider.hasItemConformingToTypeIdentifier(UTType.image.identifier),
                          let data = await Self.loadData(provider, type: UTType.image.identifier) {
                    items.append(.file(name: "image.png", mime: "image/png", data: data))
                }
            }
        }
    }

    private enum LoadedValue: Sendable {
        case url(URL)
        case text(String)
        case data(Data, String)
    }

    private static func loadValue(
        _ provider: NSItemProvider,
        type: String
    ) async -> LoadedValue? {
        await withCheckedContinuation { continuation in
            provider.loadItem(forTypeIdentifier: type, options: nil) { item, _ in
                if let url = item as? URL {
                    if url.isFileURL {
                        let mime = UTType(filenameExtension: url.pathExtension)?
                            .preferredMIMEType ?? "application/octet-stream"
                        let size = (try? FileManager.default
                            .attributesOfItem(atPath: url.path)[.size] as? NSNumber)?
                            .intValue ?? Int.max
                        if size <= ShareExtensionService.maxFileBytes,
                           let data = try? Data(contentsOf: url) {
                            continuation.resume(returning: .data(data, mime))
                            return
                        }
                        continuation.resume(returning: nil)
                    } else {
                        continuation.resume(returning: .url(url))
                    }
                } else if let text = item as? String {
                    continuation.resume(returning: .text(text))
                } else {
                    continuation.resume(returning: nil)
                }
            }
        }
    }

    private static func loadData(
        _ provider: NSItemProvider,
        type: String
    ) async -> Data? {
        await withCheckedContinuation { continuation in
            provider.loadDataRepresentation(forTypeIdentifier: type) { data, _ in
                continuation.resume(returning: data)
            }
        }
    }

    func submit() async {
        guard let profile = profiles.first(where: { $0.hostID == selectedHostID }) else {
            status = "Choose a host"
            return
        }
        guard !items.isEmpty else {
            status = "Nothing to share"
            return
        }
        sending = true
        defer { sending = false }
        do {
            let connection = try RemoteConnectionFactory.makeConnection(
                profile: profile,
                keyStore: keyStore
            )
            try await connection.connect()
            defer { Task { await connection.close() } }
            let service = ConnectionShareTransport(connection: connection).makeService()
            for item in items {
                _ = try await service.submit(item, botID: botID, caption: caption)
            }
            status = "Sent"
            extensionContext?.completeRequest(returningItems: nil)
        } catch {
            status = error.localizedDescription
        }
    }

    func cancel() {
        extensionContext?.cancelRequest(withError: NSError(
            domain: "bot.sevn.share",
            code: 1,
            userInfo: [NSLocalizedDescriptionKey: "cancelled"]
        ))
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
                TextField("Bot ID", text: $model.botID)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                TextField("Message or caption", text: $model.caption)
                Section("Items") {
                    ForEach(Array(model.items.enumerated()), id: \.offset) { _, item in
                        Text(describe(item))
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
                        .disabled(model.sending || model.botID.isEmpty)
                }
            }
        }
    }

    private func describe(_ item: ShareItem) -> String {
        switch item {
        case .text(let value): return "Text: \(value.prefix(80))"
        case .url(let url): return "Link: \(url.absoluteString.prefix(80))"
        case .file(let name, _, let data): return "\(name) (\(data.count) bytes)"
        }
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
