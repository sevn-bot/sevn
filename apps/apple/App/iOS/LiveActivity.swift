import Foundation
import SevnKit

/// The app model talks to Live Activities through this seam (tests and background
/// disconnects exercise it without ActivityKit).
@MainActor
public protocol IOSLiveActivityControlling: AnyObject {
    func update(
        hostID: String,
        deviceID: String,
        runningCount: Int,
        botName: String,
        status: String
    ) async throws -> LiveActivityTransition?
    func hostOffline(hostID: String, deviceID: String) async throws -> LiveActivityTransition?
}

#if canImport(ActivityKit)
import ActivityKit

/// iOS Live Activity lifecycle (plan 0090 D5): one activity per host while an agent runs,
/// carrying only `running_count`, `bot_name` and `status`.
@MainActor
public final class IOSLiveActivityController: IOSLiveActivityControlling {
    private var activities: [String: Activity<SevnActivityAttributes>] = [:]
    private var coordinators: [String: LiveActivityCoordinator] = [:]
    private let tokenRegistration: LiveActivityTokenRegistration

    public init(
        registerToken: @escaping @Sendable (String, String) async throws -> Void
    ) {
        self.tokenRegistration = LiveActivityTokenRegistration(register: registerToken)
    }

    @discardableResult
    public func update(
        hostID: String,
        deviceID: String,
        runningCount: Int,
        botName: String,
        status: String
    ) async throws -> LiveActivityTransition? {
        var coordinator = coordinators[hostID] ?? LiveActivityCoordinator(hostID: hostID)
        let transition = try coordinator.agentsChanged(
            runningCount: runningCount,
            botName: botName,
            status: status
        )
        coordinators[hostID] = coordinator
        guard let transition else { return nil }
        try await apply(transition, deviceID: deviceID)
        return transition
    }

    @discardableResult
    public func hostOffline(hostID: String, deviceID: String) async throws -> LiveActivityTransition? {
        guard var coordinator = coordinators[hostID] else { return nil }
        let transition = coordinator.hostOffline()
        coordinators[hostID] = coordinator
        guard let transition else { return nil }
        try await apply(transition, deviceID: deviceID)
        return transition
    }

    private func apply(
        _ transition: LiveActivityTransition,
        deviceID: String
    ) async throws {
        let content = ActivityContent(
            state: transition.state,
            staleDate: Date().addingTimeInterval(900)
        )
        switch transition.event {
        case .start:
            let attributes = SevnActivityAttributes(
                hostID: transition.hostID,
                deviceID: deviceID
            )
            let activity = try Activity.request(
                attributes: attributes,
                content: content,
                pushType: .token
            )
            activities[transition.hostID] = activity
            let registration = tokenRegistration
            Task { [weak activity] in
                guard let activity else { return }
                for await tokenData in activity.pushTokenUpdates {
                    let token = tokenData.map { String(format: "%02x", $0) }.joined()
                    try? await registration.registerToken(token, deviceID: deviceID)
                }
            }
        case .update:
            guard let activity = activities[transition.hostID] else { return }
            nonisolated(unsafe) let target = activity
            await target.update(content)
        case .end:
            tokenRegistration.forget(deviceID: deviceID)
            guard let activity = activities.removeValue(forKey: transition.hostID) else {
                return
            }
            nonisolated(unsafe) let target = activity
            await target.end(content, dismissalPolicy: .after(Date().addingTimeInterval(300)))
        }
    }
}
#endif
