import Foundation
import SevnContracts
import SevnKit

enum ConnectionConformance {
    struct Failure: Error, CustomStringConvertible {
        let description: String
    }

    /// Shared conformance suite (0068's LinkConnection runs the same checks).
    static func run(connection: any Connection) async throws {
        try await connection.connect()
        let status = await connection.status()
        guard status == .connected else {
            throw Failure(description: "connect should reach connected, got \(status)")
        }
        let info = try await connection.request(method: "system.info", params: [:])
        guard info["host_id"]?.stringValue != nil else {
            throw Failure(description: "system.info must return host_id")
        }
        let opID = "op_conformance_\(UUID().uuidString)"
        let first = try await connection.request(
            method: "system.ping",
            params: ["note": .string("conformance")],
            opId: opID
        )
        guard let firstSeq = first["seq"]?.intValue else {
            throw Failure(description: "system.ping must return seq")
        }
        let replay = try await connection.request(
            method: "system.ping",
            params: ["note": .string("conformance")],
            opId: opID
        )
        guard replay["seq"]?.intValue == firstSeq else {
            throw Failure(description: "same op_id must replay the stored result")
        }
        let updates = await connection.updates()
        var iterator = updates.makeAsyncIterator()
        // A sync.since replay delivers an evt frame through the connection.
        _ = try await connection.request(
            method: "sync.since",
            params: ["seq": .int(max(0, firstSeq - 1))],
            opId: nil
        )
        let deadline = Date().addingTimeInterval(2)
        var sawEvent = false
        while Date() < deadline {
            if let update = try? await iterator.next() {
                if case .frame(.evt) = update {
                    sawEvent = true
                    break
                }
            } else {
                break
            }
        }
        guard sawEvent else {
            throw Failure(description: "sync.since should replay an evt frame")
        }
        await connection.close()
    }
}
