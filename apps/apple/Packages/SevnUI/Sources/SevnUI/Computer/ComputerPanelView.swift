import SevnContracts
import SevnKit
import SwiftUI

func sourceTitle(_ source: ScreenSourceName) -> String {
    switch source {
    case .host: return "Host"
    case .browser: return "Browser"
    case .desktop: return "Desktop"
    }
}

/// The right panel's Computer tab (plan 0075 D7, D8).
public struct ComputerPanelView: View {
    @ObservedObject public var model: ComputerModel
    @StateObject private var presenter = ComputerWindowPresenter()

    public init(model: ComputerModel) {
        self.model = model
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: SevnBrand.Spacing.sm) {
            HStack(spacing: SevnBrand.Spacing.sm) {
                ForEach(model.sources, id: \.source) { item in
                    Button(sourceTitle(item.source)) {
                        Task { await model.select(item.source) }
                    }
                    .buttonStyle(.bordered)
                    .tint(model.selectedSource == item.source ? SevnBrand.primary : SevnBrand.bodyText)
                    .accessibilityIdentifier("computer-source-\(item.source.rawValue)")
                }
            }
            if let permission = model.permissionMessage {
                VStack(alignment: .leading, spacing: 4) {
                    Text(permission)
                        .accessibilityIdentifier("computer-permissions")
                }
            } else if model.selectedSource == .browser {
                Text("The bot's browser source is shown in the web Computer panel.")
                    .foregroundStyle(SevnBrand.mutedText)
            } else {
                HStack {
                    Button(model.expanded ? "Collapse" : "Expand") {
                        Task {
                            if model.expanded {
                                await model.collapse()
                            } else {
                                await model.expand()
                                if model.expanded {
                                    presenter.show(model: model)
                                }
                            }
                        }
                    }
                    .accessibilityIdentifier("computer-expand")
                    if model.expanded, model.currentSource?.control == true {
                        Button(model.controlOn ? "Release control" : "Take control") {
                            Task { await model.toggleControl() }
                        }
                        .accessibilityIdentifier("computer-control")
                    }
                }
                if let reason = model.liveVideoUnavailableMessage {
                    Text(reason)
                        .font(.caption)
                        .foregroundStyle(SevnBrand.accent)
                        .accessibilityIdentifier("computer-live-video-unavailable")
                }
                if model.expanded {
                    #if os(iOS)
                    IOSTouchComputerView(model: model)
                    #else
                    ScreenVideoSurface(model: model)
                    Text("Use the separate Computer window to send input.")
                        .font(.caption)
                        .foregroundStyle(SevnBrand.mutedText)
                    #endif
                } else if let data = model.thumbnail, let image = thumbnailImage(data) {
                    image
                        .resizable()
                        .scaledToFit()
                        .frame(maxWidth: .infinity, maxHeight: 180)
                        .accessibilityIdentifier("computer-thumbnail")
                } else if model.errorMessage == nil {
                    ProgressView()
                }
            }
            if let activity = model.activity {
                VStack(alignment: .leading, spacing: 4) {
                    Text("Bot activity")
                        .font(.headline)
                    Text("\(activity.tool) · \(activity.targetApp) · \(activity.targetWindow)")
                        .font(.caption)
                    Button("Stop bot") {
                        Task { await model.stopBot() }
                    }
                    .accessibilityIdentifier("computer-stop-bot")
                }
            }
            if let error = model.errorMessage,
               error != model.liveVideoUnavailableMessage {
                Text(error)
                    .font(.caption)
                    .foregroundStyle(SevnBrand.accent)
                    .accessibilityIdentifier("computer-error")
            }
        }
        .task {
            await model.loadSources()
            await model.refreshSnapshot()
            model.updateActivity(model.session.computerActivity[model.botID])
        }
        .task(id: snapshotPollID) {
            await model.refreshSnapshot()
            while !Task.isCancelled {
                do {
                    try await Task.sleep(for: .seconds(1))
                } catch {
                    break
                }
                if Task.isCancelled { break }
                await model.refreshSnapshot()
            }
        }
        .onReceive(model.session.computerActivityPublisher) { activity in
            model.updateActivity(activity[model.botID])
        }
        .onDisappear {
            Task { @MainActor in
                _ = await model.collapse()
            }
        }
    }

    private var snapshotPollID: String {
        "\(model.selectedSource.rawValue)-\(model.expanded)-\(model.sources.count)"
    }

    private func thumbnailImage(_ data: Data) -> Image? {
        #if os(macOS)
        guard let image = NSImage(data: data) else { return nil }
        return Image(nsImage: image)
        #else
        guard let image = UIImage(data: data) else { return nil }
        return Image(uiImage: image)
        #endif
    }
}
