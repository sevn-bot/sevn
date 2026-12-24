import Foundation
import SevnContracts
import SevnLink

private enum LinkSignalEvent: Sendable {
    case offer(String)
    case candidate(String)
    case close
}

/// `SevnLink.Signaling` over an existing authenticated `Connection` (plan 0068 D7).
///
/// FFI callback methods are invoked on Rust-owned threads. They only enqueue onto a
/// serial stream so no Swift callback ever blocks the Rust worker; the pump task
/// awaits the signalling RPCs in order on the connection actor.
public final class LinkSignaling: Signaling, @unchecked Sendable {
    private let connection: any Connection
    private weak var client: LinkClient?
    private let onFailure: @Sendable (ConnectionError) -> Void
    private let continuation: AsyncStream<LinkSignalEvent>.Continuation
    private var pumpTask: Task<Void, Never>?

    init(
        connection: any Connection,
        client: LinkClient,
        onFailure: @escaping @Sendable (ConnectionError) -> Void
    ) {
        self.connection = connection
        self.client = client
        self.onFailure = onFailure
        let (stream, continuation) = AsyncStream.makeStream(of: LinkSignalEvent.self)
        self.continuation = continuation
        self.pumpTask = Task { [weak self] in
            for await event in stream {
                guard let self, !Task.isCancelled else { break }
                await self.handle(event)
            }
        }
    }

    deinit {
        continuation.finish()
        pumpTask?.cancel()
    }

    public func sendOffer(sdp: String) {
        continuation.yield(.offer(sdp))
    }

    public func sendCandidate(candidate: String) {
        continuation.yield(.candidate(candidate))
    }

    func sendClose() async {
        let status = await connection.status()
        guard status == .connected else { return }
        _ = try? await connection.request(method: "link.close", params: [:], opId: nil)
    }

    private func handle(_ event: LinkSignalEvent) async {
        switch event {
        case .offer(let sdp):
            do {
                let result = try await connection.request(
                    method: "link.offer",
                    params: ["sdp": .string(sdp)],
                    opId: nil
                )
                guard let client else { return }
                let answer = result["answer_sdp"]?.stringValue ?? ""
                let candidates = (result["candidates"]?.arrayValue ?? []).compactMap(\.stringValue)
                guard !answer.isEmpty else {
                    onFailure(.transport("link.offer returned no answer"))
                    return
                }
                client.onAnswer(sdp: answer, candidates: candidates)
            } catch {
                onFailure(Self.mapError(error))
            }
        case .candidate(let candidate):
            _ = try? await connection.request(
                method: "link.candidate",
                params: ["candidate": .string(candidate)],
                opId: nil
            )
        case .close:
            _ = try? await connection.request(method: "link.close", params: [:], opId: nil)
        }
    }

    private static func mapError(_ error: Error) -> ConnectionError {
        if let connectionError = error as? ConnectionError {
            return connectionError
        }
        if let closed = error as? TransportClosed {
            if closed.code == 4002 { return .incompatible }
            if closed.code == 4001 || closed.code == 4003 { return .unauthorized }
            if closed.reason == "connection timed out" { return .timeout }
            return .transport(closed.reason.isEmpty ? "connection closed" : closed.reason)
        }
        if let rpc = error as? ProtocolRPCError {
            return .transport(rpc.message)
        }
        return .transport(error.localizedDescription)
    }
}

final class UnusedHandshakeSigner: HandshakeSigner, @unchecked Sendable {
    func sign(payload: Data) -> Data {
        Data()
    }

    func verifyHost(payload: Data, sig: Data) -> Bool {
        false
    }
}
