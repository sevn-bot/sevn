import SevnKit
import UserNotifications

/// Notification Service Extension (plan 0090 D4): opens the sealed envelope on device and
/// shows `bot — text`; on any failure it shows "New message" and never the raw payload.
public final class NotificationService: UNNotificationServiceExtension {
    private var contentHandler: ((UNNotificationContent) -> Void)?
    private var bestAttemptContent: UNMutableNotificationContent?

    override public func didReceive(
        _ request: UNNotificationRequest,
        withContentHandler contentHandler: @escaping (UNNotificationContent) -> Void
    ) {
        self.contentHandler = contentHandler
        let mutable = (request.content.mutableCopy() as? UNMutableNotificationContent)
            ?? UNMutableNotificationContent()
        bestAttemptContent = mutable
        let presentation = NotificationContentBuilder.prepare(
            userInfo: request.content.userInfo,
            keyStore: DeviceKeyStore(),
            profileStore: AppGroupProfileStore(),
            replayStore: PushReplayStore()
        )
        mutable.title = presentation.title
        mutable.body = presentation.body
        mutable.sound = .default
        mutable.userInfo = NotificationContentBuilder.notificationUserInfo(
            base: mutable.userInfo,
            presentation: presentation
        )
        contentHandler(mutable)
        self.contentHandler = nil
    }

    override public func serviceExtensionTimeWillExpire() {
        if let contentHandler, let bestAttemptContent {
            bestAttemptContent.title = NotificationContentBuilder.fallback.title
            bestAttemptContent.body = NotificationContentBuilder.fallback.body
            contentHandler(bestAttemptContent)
            self.contentHandler = nil
        }
    }
}
