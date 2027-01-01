import BackgroundTasks
import Foundation
import SevnKit
import UIKit
import UserNotifications

/// UIKit APNs bridge for the iOS app (plan 0090 D4).
public final class IOSPushDelegate: NSObject, UIApplicationDelegate, UNUserNotificationCenterDelegate {
    public weak var model: IOSAppModel? {
        didSet {
            flushPendingAgentOpen()
        }
    }

    private let pendingLock = NSLock()
    private var pendingAgentOpen: AgentDeepLink?
    /// Test seam for the BGTaskScheduler call in `didFinishLaunching`.
    var backgroundTaskRegistrar: ((String, @escaping (BGTask) -> Void) -> Bool)?

    public func application(
        _ application: UIApplication,
        didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]? = nil
    ) -> Bool {
        UNUserNotificationCenter.current().delegate = self
        // Register from the app delegate so a background launch installs the handler even
        // when no SwiftUI view body runs.
        let handler: (BGTask) -> Void = { [weak self] task in
            guard let appTask = task as? BGAppRefreshTask else {
                task.setTaskCompleted(success: false)
                return
            }
            Task { @MainActor [weak self] in
                let model: IOSAppModel
                if let existing = self?.model {
                    model = existing
                } else {
                    model = IOSAppModel()
                }
                await model.performBackgroundRefresh(appTask)
            }
        }
        if let registrar = backgroundTaskRegistrar {
            _ = registrar(BackgroundRefreshRunner.identifier, handler)
        } else {
            BGTaskScheduler.shared.register(
                forTaskWithIdentifier: BackgroundRefreshRunner.identifier,
                using: nil,
                launchHandler: handler
            )
        }
        return true
    }

    public func application(
        _ application: UIApplication,
        didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data
    ) {
        Task { @MainActor [weak self] in
            self?.model?.registerAPNsToken(deviceToken)
        }
    }

    public func application(
        _ application: UIApplication,
        didFailToRegisterForRemoteNotificationsWithError error: Error
    ) {
        Task { @MainActor [weak self] in
            self?.model?.errorMessage = "Push registration is unavailable on this device."
        }
    }

    nonisolated public func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification
    ) async -> UNNotificationPresentationOptions {
        [.banner, .sound]
    }

    nonisolated public func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse
    ) async {
        let userInfo = response.notification.request.content.userInfo
        // Only the Notification Service Extension's opened-envelope result may set these.
        guard userInfo["sevn_fallback"] as? String == "0",
              let hostID = userInfo["host_id"] as? String, !hostID.isEmpty,
              let agentID = userInfo["agent_id"] as? String, !agentID.isEmpty else {
            return
        }
        await MainActor.run {
            self.enqueueNotificationTap(hostID: hostID, agentID: agentID)
        }
    }

    /// Store a cold-start tap until the model exists, otherwise open it immediately.
    func enqueueNotificationTap(hostID: String, agentID: String) {
        let link = AgentDeepLink(hostID: hostID, agentID: agentID)
        if let model {
            model.openAgentNotification(hostID: link.hostID, agentID: link.agentID)
        } else {
            pendingLock.withLock {
                pendingAgentOpen = link
            }
        }
    }

    private func flushPendingAgentOpen() {
        let link: AgentDeepLink? = pendingLock.withLock {
            let value = pendingAgentOpen
            pendingAgentOpen = nil
            return value
        }
        guard let link, let model else { return }
        model.openAgentNotification(hostID: link.hostID, agentID: link.agentID)
    }
}
