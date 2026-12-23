import Foundation
import Sparkle

/// D10: Sparkle 2 checks the configured feed with the operator's EdDSA key.
@MainActor
final class UpdateController: ObservableObject {
    private var controller: SPUStandardUpdaterController?

    func start() {
        guard controller == nil else { return }
        controller = SPUStandardUpdaterController(
            startingUpdater: true,
            updaterDelegate: nil,
            userDriverDelegate: nil
        )
    }

    func checkForUpdates() {
        start()
        controller?.updater.checkForUpdates()
    }
}
