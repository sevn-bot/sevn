import Foundation

#if canImport(ActivityKit)
import ActivityKit

/// Live Activity attributes shared by the app and its widget extension (plan 0090 D5).
@available(iOS 16.1, *)
public struct SevnActivityAttributes: ActivityAttributes {
    public typealias ContentState = LiveActivityState

    public var hostID: String
    public var deviceID: String

    public init(hostID: String, deviceID: String) {
        self.hostID = hostID
        self.deviceID = deviceID
    }
}
#endif
