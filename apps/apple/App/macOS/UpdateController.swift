import Foundation
import Sparkle

/// D10: Sparkle 2 checks the operator's feed with the operator's EdDSA public key.
/// Local/ad-hoc builds without update configuration do not start the updater.
@MainActor
final class UpdateController: ObservableObject {
    let feedURL: URL?
    let publicKeyPresent: Bool
    private var controller: SPUStandardUpdaterController?
    private(set) var message: String?

    var isConfigured: Bool {
        feedURL != nil && publicKeyPresent
    }

    init(bundle: Bundle = .main) {
        let rawFeed = (bundle.object(forInfoDictionaryKey: "SUFeedURL") as? String ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let rawKey = (bundle.object(forInfoDictionaryKey: "SUPublicEDKey") as? String ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        if let url = URL(string: rawFeed),
           url.scheme == "https",
           url.host != nil,
           !rawFeed.contains("$(") {
            feedURL = url
        } else {
            feedURL = nil
        }
        publicKeyPresent = !rawKey.isEmpty && !rawKey.contains("$(")
    }

    func start() {
        guard isConfigured else {
            message = "Updates are not configured in this build."
            return
        }
        guard controller == nil else { return }
        message = nil
        controller = SPUStandardUpdaterController(
            startingUpdater: true,
            updaterDelegate: nil,
            userDriverDelegate: nil
        )
    }

    func checkForUpdates() {
        guard isConfigured else {
            message = "Updates are not configured in this build."
            return
        }
        start()
        controller?.updater.checkForUpdates()
    }
}
