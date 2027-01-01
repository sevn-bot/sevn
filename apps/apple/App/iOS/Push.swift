import Foundation
import SevnKit
import UIKit
import UserNotifications

/// UIKit APNs bridge for the iOS app (plan 0090 D4).
public final class IOSPushDelegate: NSObject, UIApplicationDelegate, UNUserNotificationCenterDelegate {
    public weak var model: IOSAppModel?

    public func application(
        _ application: UIApplication,
        didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]? = nil
    ) -> Bool {
        UNUserNotificationCenter.current().delegate = self
        return true
    }

    public func application(
        _ application: UIApplication,
        didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data
    ) {
        let token = deviceToken.map { String(format: "%02x", $0) }.joined()
        Task { @MainActor [weak self] in
            self?.model?.registerAPNsToken(deviceToken)
            _ = token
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
        let hostID = userInfo["host_id"] as? String
        let agentID = userInfo["agent_id"] as? String
        await MainActor.run {
            if let hostID, let agentID, !hostID.isEmpty, !agentID.isEmpty {
                model?.openAgentNotification(hostID: hostID, agentID: agentID)
            }
        }
    }
}

/// Registers the Live Activity token whenever ActivityKit yields a fresh one (D5).
public final class IOSActivityTokenRegistrar: @unchecked Sendable {
    private let lock = NSLock()
    private var token: String?

    public init() {}

    public func update(_ token: String) {
        lock.lock()
        self.token = token
        lock.unlock()
    }

    public var current: String? {
        lock.lock()
        defer { lock.unlock() }
        return token
    }

    public func register(
        deviceID: String,
        connection: any Connection
    ) async {
        guard let token = current else { return }
        let registrar = PushRegistrar(connection: connection)
        _ = try? await registrar.registerActivityToken(
            deviceID: deviceID,
            activityToken: token
        )
    }
}
