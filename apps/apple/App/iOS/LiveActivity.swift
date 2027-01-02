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
    /// Adopt activities left on screen by a previous app process (one per host).
    func adoptActiveActivities() async
    /// End and forget any activity bound to this host before re-pairing replaces its device id.
    func forgetHost(hostID: String) async
}

public extension IOSLiveActivityControlling {
    func adoptActiveActivities() async {}
    func forgetHost(hostID: String) async {}
}

/// The lifecycle state of one ActivityKit activity as reported by `Activity.activities`.
public enum LiveActivityHandleState: Equatable, Sendable {
    case active
    case stale
    case ended
}

/// A single Live Activity on screen. ActivityKit's `Activity` is wrapped so tests can
/// exercise adoption, duplicate cleanup, token observation and retry logic.
@MainActor
public protocol LiveActivityHandle: AnyObject {
    var hostID: String { get }
    var deviceID: String { get }
    var activityState: LiveActivityHandleState { get }
    var currentState: LiveActivityState { get }
    func pushTokenUpdates() -> AsyncStream<String>
    func update(state: LiveActivityState, staleDate: Date) async
    func end(state: LiveActivityState, staleDate: Date, dismissalDate: Date?) async
}

@MainActor
public protocol LiveActivityProviding: AnyObject {
    func activeActivities() -> [any LiveActivityHandle]
    func request(
        hostID: String,
        deviceID: String,
        state: LiveActivityState,
        staleDate: Date
    ) throws -> any LiveActivityHandle
}

#if canImport(ActivityKit)
import ActivityKit

/// The real ActivityKit provider. `Activity.activities` includes activities that outlived
/// a previous app process so launch can adopt them instead of starting duplicates.
@MainActor
public final class ActivityKitLiveActivityProvider: LiveActivityProviding {
    public init() {}

    public func activeActivities() -> [any LiveActivityHandle] {
        Activity<SevnActivityAttributes>.activities.map {
            ActivityKitLiveActivityHandle(activity: $0)
        }
    }

    public func request(
        hostID: String,
        deviceID: String,
        state: LiveActivityState,
        staleDate: Date
    ) throws -> any LiveActivityHandle {
        let attributes = SevnActivityAttributes(hostID: hostID, deviceID: deviceID)
        let content = ActivityContent(state: state, staleDate: staleDate)
        let activity = try Activity.request(
            attributes: attributes,
            content: content,
            pushType: .token
        )
        return ActivityKitLiveActivityHandle(activity: activity)
    }
}

@MainActor
final class ActivityKitLiveActivityHandle: LiveActivityHandle {
    private let activity: Activity<SevnActivityAttributes>

    init(activity: Activity<SevnActivityAttributes>) {
        self.activity = activity
    }

    var hostID: String { activity.attributes.hostID }
    var deviceID: String { activity.attributes.deviceID }
    var activityState: LiveActivityHandleState {
        switch activity.activityState {
        case .active: return .active
        case .stale: return .stale
        case .ended, .dismissed: return .ended
        @unknown default: return .ended
        }
    }
    var currentState: LiveActivityState { activity.content.state }

    func pushTokenUpdates() -> AsyncStream<String> {
        nonisolated(unsafe) let target = activity
        return AsyncStream { continuation in
            let task = Task {
                for await tokenData in target.pushTokenUpdates {
                    let token = tokenData.map { String(format: "%02x", $0) }.joined()
                    continuation.yield(token)
                }
                continuation.finish()
            }
            continuation.onTermination = { @Sendable _ in task.cancel() }
        }
    }

    func update(state: LiveActivityState, staleDate: Date) async {
        nonisolated(unsafe) let target = activity
        await target.update(ActivityContent(state: state, staleDate: staleDate))
    }

    func end(state: LiveActivityState, staleDate: Date, dismissalDate: Date?) async {
        let content = ActivityContent(state: state, staleDate: staleDate)
        nonisolated(unsafe) let target = activity
        if let dismissalDate {
            await target.end(content, dismissalPolicy: .after(dismissalDate))
        } else {
            await target.end(content, dismissalPolicy: .immediate)
        }
    }
}

/// iOS Live Activity lifecycle (plan 0090 D5): one activity per host while an agent runs,
/// carrying only `running_count`, `bot_name` and `status`.
@MainActor
public final class IOSLiveActivityController: IOSLiveActivityControlling {
    private var activities: [String: any LiveActivityHandle] = [:]
    private var tokenTasks: [String: Task<Void, Never>] = [:]
    private var coordinators: [String: LiveActivityCoordinator] = [:]
    private var adoptionRefreshNeeded: Set<String> = []
    private let provider: any LiveActivityProviding
    private let tokenRegistration: LiveActivityTokenRegistration

    public convenience init(
        registerToken: @escaping @Sendable (String, String) async throws -> Void
    ) {
        self.init(
            provider: ActivityKitLiveActivityProvider(),
            registerToken: registerToken
        )
    }

    public init(
        provider: any LiveActivityProviding,
        registerToken: @escaping @Sendable (String, String) async throws -> Void
    ) {
        self.provider = provider
        self.tokenRegistration = LiveActivityTokenRegistration(register: registerToken)
    }

    public func adoptActiveActivities() async {
        // Activity.activities also includes ended activities still visible on the lock
        // screen (up to 5 minutes); only live ones can still receive updates.
        let adoptable = provider.activeActivities().filter {
            $0.activityState == .active || $0.activityState == .stale
        }
        let grouped = Dictionary(
            grouping: adoptable,
            by: { $0.hostID }
        )
        for (hostID, handles) in grouped {
            guard !handles.isEmpty else { continue }
            let kept: any LiveActivityHandle
            if let existing = activities[hostID],
               let same = handles.first(where: { ($0 as AnyObject) === (existing as AnyObject) }) {
                kept = same
            } else {
                // Prefer an active activity over a stale one when a host has both.
                kept = handles.first(where: { $0.activityState == .active }) ?? handles[0]
            }
            for handle in handles where (handle as AnyObject) !== (kept as AnyObject) {
                await handle.end(
                    state: handle.currentState,
                    staleDate: Date(),
                    dismissalDate: nil
                )
            }
            let alreadyAdopted = activities[hostID].map {
                ($0 as AnyObject) === (kept as AnyObject)
            } ?? false
            guard !alreadyAdopted else { continue }
            activities[hostID] = kept
            if coordinators[hostID] == nil {
                coordinators[hostID] = LiveActivityCoordinator(
                    hostID: hostID,
                    active: kept.currentState
                )
            }
            adoptionRefreshNeeded.insert(hostID)
            observeTokens(for: kept)
        }
    }

    @discardableResult
    public func update(
        hostID: String,
        deviceID: String,
        runningCount: Int,
        botName: String,
        status: String
    ) async throws -> LiveActivityTransition? {
        var candidate = coordinators[hostID] ?? LiveActivityCoordinator(hostID: hostID)
        let changed = try candidate.agentsChanged(
            runningCount: runningCount,
            botName: botName,
            status: status
        )
        let transition: LiveActivityTransition?
        if let changed {
            transition = changed
        } else if adoptionRefreshNeeded.contains(hostID), let active = candidate.active {
            // Adopted activities can be stale and already show the same state; still refresh
            // their content and stale date on the first connected update.
            transition = LiveActivityTransition(hostID: hostID, event: .update, state: active)
        } else {
            transition = nil
        }
        guard let transition else { return nil }
        // Commit the coordinator only after ActivityKit accepts the change; a failed
        // Activity.request must be retried by the next update instead of being dropped.
        try await apply(transition, deviceID: deviceID)
        coordinators[hostID] = candidate
        adoptionRefreshNeeded.remove(hostID)
        return transition
    }

    @discardableResult
    public func hostOffline(hostID: String, deviceID: String) async throws -> LiveActivityTransition? {
        guard var candidate = coordinators[hostID] else { return nil }
        let transition = candidate.hostOffline()
        guard let transition else { return nil }
        try await apply(transition, deviceID: deviceID)
        coordinators[hostID] = candidate
        adoptionRefreshNeeded.remove(hostID)
        return transition
    }

    public func forgetHost(hostID: String) async {
        adoptionRefreshNeeded.remove(hostID)
        coordinators.removeValue(forKey: hostID)
        tokenTasks.removeValue(forKey: hostID)?.cancel()
        let tracked = activities.removeValue(forKey: hostID)
        if let tracked {
            tokenRegistration.forget(deviceID: tracked.deviceID)
            await tracked.end(
                state: tracked.currentState,
                staleDate: Date(),
                dismissalDate: Date().addingTimeInterval(300)
            )
        }
        for handle in provider.activeActivities() {
            guard handle.hostID == hostID, handle.activityState != .ended else { continue }
            if let tracked, (handle as AnyObject) === (tracked as AnyObject) { continue }
            tokenRegistration.forget(deviceID: handle.deviceID)
            await handle.end(
                state: handle.currentState,
                staleDate: Date(),
                dismissalDate: Date().addingTimeInterval(300)
            )
        }
    }

    private func apply(
        _ transition: LiveActivityTransition,
        deviceID: String
    ) async throws {
        let staleDate = Date().addingTimeInterval(900)
        switch transition.event {
        case .start:
            if let previous = activities[transition.hostID] {
                tokenTasks.removeValue(forKey: transition.hostID)?.cancel()
                await previous.end(
                    state: transition.state,
                    staleDate: staleDate,
                    dismissalDate: Date().addingTimeInterval(300)
                )
                activities.removeValue(forKey: transition.hostID)
            }
            let handle = try provider.request(
                hostID: transition.hostID,
                deviceID: deviceID,
                state: transition.state,
                staleDate: staleDate
            )
            activities[transition.hostID] = handle
            observeTokens(for: handle)
        case .update:
            guard let handle = activities[transition.hostID] else {
                throw ConnectionError.notConnected
            }
            await handle.update(state: transition.state, staleDate: staleDate)
        case .end:
            tokenTasks.removeValue(forKey: transition.hostID)?.cancel()
            tokenRegistration.forget(deviceID: deviceID)
            guard let handle = activities.removeValue(forKey: transition.hostID) else {
                return
            }
            await handle.end(
                state: transition.state,
                staleDate: staleDate,
                dismissalDate: Date().addingTimeInterval(300)
            )
            tokenRegistration.forget(deviceID: handle.deviceID)
        }
    }

    private func observeTokens(for handle: any LiveActivityHandle) {
        tokenTasks[handle.hostID]?.cancel()
        let registration = tokenRegistration
        let deviceID = handle.deviceID
        let stream = handle.pushTokenUpdates()
        tokenTasks[handle.hostID] = Task {
            for await token in stream {
                if Task.isCancelled { break }
                try? await registration.registerToken(token, deviceID: deviceID)
            }
        }
    }
}
#endif
