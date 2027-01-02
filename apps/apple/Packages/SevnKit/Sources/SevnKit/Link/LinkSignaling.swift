import Foundation
import SevnContracts
import SevnLink

private enum LinkSignalEvent: Sendable {
    case offer(String)
    case localCandidate(String)
    case remoteCandidate(String)
}

protocol LinkSignalingClient: AnyObject, Sendable {
    func onAnswer(sdp: String, candidates: [String])
    func onCandidate(candidate: String)
}

extension LinkClient: LinkSignalingClient {}

final class LinkClientSignalingAdapter: LinkSignalingClient, @unchecked Sendable {
    private let client: any LinkClientProtocol

    init(client: any LinkClientProtocol) {
        self.client = client
    }

    func onAnswer(sdp: String, candidates: [String]) {
        client.onAnswer(sdp: sdp, candidates: candidates)
    }

    func onCandidate(candidate: String) {
        client.onCandidate(candidate: candidate)
    }
}

/// `SevnLink.Signaling` over an existing authenticated `Connection` (plan 0068 D7).
///
/// FFI callback methods are invoked on Rust-owned threads. They only enqueue onto a
/// serial stream so no Swift callback ever blocks the Rust worker; the pump task
/// awaits the signalling RPCs in order on the connection actor.
public final class LinkSignaling: Signaling, @unchecked Sendable {
    private let connection: any Connection
    private weak var client: (any LinkSignalingClient)?
    private let onFailure: @Sendable (ConnectionError) -> Void
    private let continuation: AsyncStream<LinkSignalEvent>.Continuation
    private var pumpTask: Task<Void, Never>?
    private let observerLock = NSLock()
    private var candidateObserver: (source: any HostCandidateDelivering, id: UUID)?
    private var answerDelivered = false
    private var pendingRemoteCandidates: [String] = []

    init(
        connection: any Connection,
        client: any LinkSignalingClient,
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
        if let source = connection as? any HostCandidateDelivering {
            let continuation = self.continuation
            Task { [weak self] in
                let id = await source.addHostCandidateObserver { candidate in
                    continuation.yield(.remoteCandidate(candidate))
                }
                guard let self else {
                    await source.removeHostCandidateObserver(id)
                    return
                }
                self.observerLock.withLock {
                    self.candidateObserver = (source, id)
                }
            }
        }
    }

    deinit {
        continuation.finish()
        pumpTask?.cancel()
        let observer = observerLock.withLock { candidateObserver }
        if let observer {
            Task { await observer.source.removeHostCandidateObserver(observer.id) }
        }
    }

    public func sendOffer(sdp: String) {
        continuation.yield(.offer(sdp))
    }

    public func sendCandidate(candidate: String) {
        continuation.yield(.localCandidate(candidate))
    }

    func sendClose() async {
        guard await connection.status() == .connected else { return }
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
                answerDelivered = true
                let pending = pendingRemoteCandidates
                pendingRemoteCandidates.removeAll()
                for candidate in pending {
                    client.onCandidate(candidate: candidate)
                }
            } catch {
                onFailure(ConnectionError.mapped(from: error))
            }
        case .localCandidate(let candidate):
            _ = try? await connection.request(
                method: "link.candidate",
                params: ["candidate": .string(candidate)],
                opId: nil
            )
        case .remoteCandidate(let candidate):
            guard let client else { return }
            if answerDelivered {
                client.onCandidate(candidate: candidate)
            } else {
                pendingRemoteCandidates.append(candidate)
            }
        }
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
