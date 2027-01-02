import Foundation

extension LinkRelayCredentials: CustomStringConvertible, CustomDebugStringConvertible {
    public var description: String {
        "LinkRelayCredentials(hostId: \(hostId), deviceId: \(deviceId), urls: \(urls), ttl: \(ttl), username: <redacted>, credential: <redacted>)"
    }

    public var debugDescription: String { description }
}
