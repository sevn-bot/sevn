import Foundation

public enum HostHealth: String, Equatable, Sendable {
    case unknown
    case starting
    case running
    case down
}

public protocol HealthChecking: AnyObject, Sendable {
    func check(port: Int) async -> Bool
}

/// Polls `http://127.0.0.1:<port>/health` (200 means ready).
public final class HTTPHealthChecker: HealthChecking, @unchecked Sendable {
    public init() {}

    public func check(port: Int) async -> Bool {
        guard let url = URL(string: "http://127.0.0.1:\(port)/health") else { return false }
        var request = URLRequest(url: url)
        request.timeoutInterval = 1
        request.httpMethod = "GET"
        do {
            let (_, response) = try await URLSession.shared.data(for: request)
            return (response as? HTTPURLResponse)?.statusCode == 200
        } catch {
            return false
        }
    }
}
