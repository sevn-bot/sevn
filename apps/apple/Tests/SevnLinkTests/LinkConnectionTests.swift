import CoreVideo
import Foundation
import SevnContracts
@testable import SevnKit
import SevnLink
import XCTest

private struct VideoFixture: Decodable {
    struct Frame: Decodable {
        let keyframe: Bool
        let nal_units: String
    }

    let width: Int
    let height: Int
    let fps: Int
    let frames: [Frame]
}

/// Logs how long a step took, also when it throws, so a CI timeout names the step that failed.
private func timed(_ label: String, _ step: () async throws -> Void) async rethrows {
    let clock = ContinuousClock()
    let began = clock.now
    defer { print("LinkConnectionTests: \(label) took \(clock.now - began)") }
    try await step()
}

private struct LinkTestHost: @unchecked Sendable {
    let websocketURL: URL
    let token: String
    let stop: @Sendable () async -> Void

    // A hosted simulator can stall beyond the production 10 s during either handshake.
    #if targetEnvironment(simulator)
    static let setupTimeout: Duration = .seconds(60)
    #else
    static let setupTimeout: Duration = .seconds(10)
    #endif

    func connectSignaling() async throws -> WebSocketConnection {
        let signaling = WebSocketConnection(
            url: websocketURL, token: token, handshakeTimeout: Self.setupTimeout
        )
        try await timed("signaling connect") { try await signaling.connect() }
        return signaling
    }

    static func start() async throws -> LinkTestHost {
        #if os(macOS)
        let host = try await TestHost.start(link: true)
        let token = try host.token
        let url = host.websocketURL
        return LinkTestHost(
            websocketURL: url,
            token: token,
            stop: { await host.stop() }
        )
        #else
        let environment = ProcessInfo.processInfo.environment
        let rawURL = environment["SEVN_LINK_TEST_HOST_URL"]
            ?? environment["TEST_RUNNER_SEVN_LINK_TEST_HOST_URL"]
        let token = environment["SEVN_LINK_TEST_HOST_TOKEN"]
            ?? environment["TEST_RUNNER_SEVN_LINK_TEST_HOST_TOKEN"]
        guard let rawURL, let url = URL(string: rawURL), let token, !token.isEmpty else {
            throw NSError(
                domain: "LinkTestHost",
                code: 1,
                userInfo: [
                    NSLocalizedDescriptionKey:
                        "SEVN_LINK_TEST_HOST_URL and SEVN_LINK_TEST_HOST_TOKEN are required on iOS Simulator"
                ]
            )
        }
        return LinkTestHost(websocketURL: url, token: token, stop: {})
        #endif
    }
}


private final class TestBox<Value>: @unchecked Sendable {
    private let lock = NSLock()
    private var value: Value

    init(_ value: Value) {
        self.value = value
    }

    func withLock<Result>(_ body: (inout Value) -> Result) -> Result {
        lock.lock()
        defer { lock.unlock() }
        return body(&value)
    }
}

final class LinkConnectionTests: XCTestCase {
    private func videoFixture() throws -> VideoFixture {
        let bundle = Bundle(for: LinkConnectionTests.self)
        let url = bundle.url(forResource: "pattern-1280x720", withExtension: "json")
            ?? bundle.url(
                forResource: "pattern-1280x720",
                withExtension: "json",
                subdirectory: "Fixtures"
            )
        let fixtureURL = try XCTUnwrap(url, "pattern-1280x720.json fixture missing from test bundle")
        return try JSONDecoder().decode(VideoFixture.self, from: Data(contentsOf: fixtureURL))
    }

    private func waitForCondition(
        timeout: Duration = .seconds(2),
        _ condition: @escaping @Sendable () async -> Bool
    ) async -> Bool {
        let deadline = ContinuousClock.now + timeout
        while ContinuousClock.now < deadline {
            if await condition() { return true }
            try? await Task.sleep(for: .milliseconds(5))
        }
        return await condition()
    }

    private func openLink(
        _ host: LinkTestHost,
        video: LinkVideo? = nil,
        handshakeTimeout: Duration = LinkTestHost.setupTimeout,
        requestTimeout: Duration = .seconds(30)
    ) async throws -> (WebSocketConnection, LinkConnection) {
        let signaling = try await host.connectSignaling()
        let link = LinkConnection(
            signaling: signaling,
            video: video,
            handshakeTimeout: handshakeTimeout,
            requestTimeout: requestTimeout
        )
        return (signaling, link)
    }

    private func exerciseConnectPingAndReplay() async throws {
        let host = try await LinkTestHost.start()
        let (signaling, link) = try await openLink(host)
        defer {
            Task {
                await link.close()
                await signaling.close()
                await host.stop()
            }
        }
        let updates = await link.updates()
        var iterator = updates.makeAsyncIterator()
        try await link.connect()
        let status = await link.status()
        XCTAssertEqual(status, .connected)
        var welcome: Welcome?
        while let update = await iterator.next() {
            if case .frame(.welcome(let frame)) = update {
                welcome = frame
                break
            }
        }
        let welcomeFrame = try XCTUnwrap(welcome, "LinkConnection must emit a welcome")
        XCTAssertFalse(
            welcomeFrame.caps.contains("agui_events"),
            "LinkConnection must not advertise agui_events; Session reads raw evt/tick frames"
        )
        XCTAssertTrue(welcomeFrame.caps.contains("files"), "expected files cap, got \(welcomeFrame.caps)")

        let info = try await link.request(method: "system.info", params: [:], opId: nil)
        XCTAssertNotNil(info["host_id"]?.stringValue)

        let ping = try await link.request(
            method: "system.ping",
            params: ["note": .string("over-link")],
            opId: nil
        )
        let seq = try XCTUnwrap(ping["seq"]?.intValue, "system.ping must return seq")
        let replayUpdates = await link.updates()
        var replayIterator = replayUpdates.makeAsyncIterator()
        let replay = try await link.request(
            method: "sync.since",
            params: ["seq": .int(max(0, seq - 1))],
            opId: nil
        )
        XCTAssertEqual(replay["next_seq"]?.intValue, seq)
        var sawReplayedEvent = false
        while let update = await replayIterator.next() {
            if case .frame(.evt) = update {
                sawReplayedEvent = true
                break
            }
        }
        XCTAssertTrue(sawReplayedEvent, "sync.since replay must deliver an evt frame")

        await link.close()
        let closed = await link.status()
        XCTAssertEqual(closed, .closed)

        let reconnectUpdates = await link.updates()
        var reconnectIterator = reconnectUpdates.makeAsyncIterator()
        try await link.connect()
        let reconnected = await link.status()
        XCTAssertEqual(reconnected, .connected)
        var reconnectWelcome: Welcome?
        while let update = await reconnectIterator.next() {
            if case .frame(.welcome(let frame)) = update {
                reconnectWelcome = frame
                break
            }
        }
        XCTAssertEqual(
            reconnectWelcome?.host_seq,
            seq,
            "welcome must start at the host head learned over the link"
        )
        let secondPing = try await link.request(
            method: "system.ping",
            params: ["note": .string("after-reconnect")],
            opId: nil
        )
        XCTAssertNotNil(secondPing["seq"]?.intValue, "reconnect must reach the host again")
        await link.close()
        await signaling.close()
        await host.stop()
    }

    func testChunkedUploadOf25MiBOverRealLink() async throws {
        let host = try await LinkTestHost.start()
        let (signaling, link) = try await openLink(host, requestTimeout: .seconds(120))
        defer {
            Task {
                await link.close()
                await signaling.close()
                await host.stop()
            }
        }
        try await link.connect()
        let created = try await link.request(
            method: "bots.create",
            params: ["name": .string("Shared"), "op_id": .string("op_link_bot")],
            opId: "op_link_bot"
        )
        let botID = try XCTUnwrap(created["id"]?.stringValue)
        let total = 25 * 1024 * 1024
        let begin = try await link.request(
            method: "files.upload_begin",
            params: [
                "bot_id": .string(botID),
                "name": .string("large.bin"),
                "mime": .string("application/octet-stream"),
                "size": .int(total),
                "op_id": .string("op_link_begin"),
            ],
            opId: "op_link_begin"
        )
        let uploadID = try XCTUnwrap(begin["upload_id"]?.stringValue)
        let chunkSize = try XCTUnwrap(begin["chunk_size"]?.intValue)
        XCTAssertGreaterThan(chunkSize, 0)
        XCTAssertLessThanOrEqual(chunkSize, ShareExtensionService.chunkBytes)
        XCTAssertEqual(total % chunkSize, 0, "the test chunks must divide 25 MiB evenly")
        let chunk = Data((0..<chunkSize).map { UInt8(($0 * 31 + 7) % 251) })
        let encoded = chunk.base64EncodedString()
        let chunkCount = total / chunkSize
        var received = 0
        for index in 0..<chunkCount {
            let op = "op_link_chunk_\(index)"
            let result = try await link.request(
                method: "files.upload_append",
                params: [
                    "upload_id": .string(uploadID),
                    "data": .string(encoded),
                    "op_id": .string(op),
                ],
                opId: op
            )
            received = try XCTUnwrap(result["received"]?.intValue)
        }
        XCTAssertEqual(received, total)
        let finished = try await link.request(
            method: "files.upload_finish",
            params: ["upload_id": .string(uploadID), "op_id": .string("op_link_finish")],
            opId: "op_link_finish"
        )
        XCTAssertEqual(finished["size"]?.intValue, total)
        XCTAssertEqual(finished["path"]?.stringValue?.hasSuffix("large.bin"), true)
    }

    func testConnectsAndPingsOverDataChannel() async throws {
        try await exerciseConnectPingAndReplay()
    }

    func testSameOnIOSSimulator() async throws {
        try await exerciseConnectPingAndReplay()
    }

    func testConnectionProtocolConformance() async throws {
        let host = try await LinkTestHost.start()
        let (signaling, link) = try await openLink(host)
        defer {
            Task {
                await link.close()
                await signaling.close()
                await host.stop()
            }
        }
        try await ConnectionConformance.run(connection: link)
        await link.close()
        await signaling.close()
        await host.stop()
    }

    func testVideoFramesDecodeWithVideoToolbox() async throws {
        let fixture = try videoFixture()
        let decoded = expectation(description: "decoded fixture frames")
        let frames = TestBox<[LinkVideoFrame]>([])
        let video = LinkVideo { frame in
            let count = frames.withLock { list -> Int in
                list.append(frame)
                return list.count
            }
            if count == fixture.frames.count {
                decoded.fulfill()
            }
        }
        defer { video.close() }
        var timestamp: UInt64 = 0
        for frame in fixture.frames {
            let data = try XCTUnwrap(Data(base64Encoded: frame.nal_units))
            video.onFrame(nalUnits: data, timestampUs: timestamp, keyframe: frame.keyframe)
            timestamp += 1_000_000 / UInt64(fixture.fps)
        }
        await fulfillment(of: [decoded], timeout: 15)
        let output = frames.withLock { $0 }
        XCTAssertEqual(output.count, fixture.frames.count)
        let first = try XCTUnwrap(output.first)
        XCTAssertEqual(CVPixelBufferGetWidth(first.pixelBuffer), fixture.width)
        XCTAssertEqual(CVPixelBufferGetHeight(first.pixelBuffer), fixture.height)
        XCTAssertEqual(first.timestampUs, 0)
        XCTAssertTrue(first.keyframe)
    }

    func testScreenMediaDeliversFramesOnEveryStart() async throws {
        let fixture = try videoFixture()
        let video = LinkVideo()
        defer { video.close() }
        let media = LinkScreenMedia(video: video)
        let frameDuration = 1_000_000 / UInt64(fixture.fps)

        for pass in 0..<2 {
            let received = expectation(description: "decoded frame on start \(pass)")
            let count = TestBox(0)
            let owner = UUID()
            media.start(owner: owner) { _ in
                let seen = count.withLock { value -> Int in
                    value += 1
                    return value
                }
                if seen == 1 { received.fulfill() }
            }
            var timestamp: UInt64 = 0
            for frame in fixture.frames {
                let data = try XCTUnwrap(Data(base64Encoded: frame.nal_units))
                video.onFrame(nalUnits: data, timestampUs: timestamp, keyframe: frame.keyframe)
                timestamp += frameDuration
            }
            await fulfillment(of: [received], timeout: 15)
            media.stop(owner: owner)
        }
    }

    func testScreenMediaStopKeepsAnotherOwnersStream() async throws {
        let fixture = try videoFixture()
        let video = LinkVideo()
        defer { video.close() }
        let media = LinkScreenMedia(video: video)
        let firstOwner = UUID()
        let secondOwner = UUID()
        let firstFrame = try XCTUnwrap(fixture.frames.first)
        let firstData = try XCTUnwrap(Data(base64Encoded: firstFrame.nal_units))
        let firstSeen = expectation(description: "first owner frame")
        let secondStarted = expectation(description: "second owner frame")
        let secondAfterStop = expectation(description: "second owner frame after first stops")
        let firstCount = TestBox(0)
        let secondCount = TestBox(0)
        media.start(owner: firstOwner) { _ in
            let seen = firstCount.withLock { value -> Int in
                value += 1
                return value
            }
            if seen == 1 { firstSeen.fulfill() }
        }
        video.onFrame(nalUnits: firstData, timestampUs: 0, keyframe: firstFrame.keyframe)
        await fulfillment(of: [firstSeen], timeout: 15)
        media.start(owner: secondOwner) { _ in
            let seen = secondCount.withLock { value -> Int in
                value += 1
                return value
            }
            if seen == 1 { secondStarted.fulfill() }
            if seen == 2 { secondAfterStop.fulfill() }
        }
        video.onFrame(nalUnits: firstData, timestampUs: 33_333, keyframe: firstFrame.keyframe)
        await fulfillment(of: [secondStarted], timeout: 15)
        media.stop(owner: firstOwner)
        video.onFrame(nalUnits: firstData, timestampUs: 66_666, keyframe: firstFrame.keyframe)
        await fulfillment(of: [secondAfterStop], timeout: 15)
        XCTAssertGreaterThanOrEqual(secondCount.withLock { $0 }, 2)
    }

    private struct DecodeStats {
        var count = 0
        var width = 0
        var height = 0
    }

    func testVideoDecodesThirtySecondsAt25FPS() async throws {
        let fixture = try videoFixture()
        let totalFrames = fixture.fps * 30
        let decoded = expectation(description: "decoded 30 seconds of video")
        let stats = TestBox(DecodeStats())
        let video = LinkVideo { frame in
            let count = stats.withLock { state -> Int in
                state.count += 1
                state.width = CVPixelBufferGetWidth(frame.pixelBuffer)
                state.height = CVPixelBufferGetHeight(frame.pixelBuffer)
                return state.count
            }
            if count == totalFrames {
                decoded.fulfill()
            }
        }
        defer { video.close() }
        let encoded = try fixture.frames.map { frame in
            (try XCTUnwrap(Data(base64Encoded: frame.nal_units)), frame.keyframe)
        }
        let start = Date()
        let frameDuration = 1_000_000 / UInt64(fixture.fps)
        for index in 0..<totalFrames {
            let item = encoded[index % encoded.count]
            video.onFrame(
                nalUnits: item.0,
                timestampUs: UInt64(index) * frameDuration,
                keyframe: item.1
            )
        }
        await fulfillment(of: [decoded], timeout: 60)
        let elapsed = Date().timeIntervalSince(start)
        let rate = Double(totalFrames) / max(elapsed, 0.001)
        let final = stats.withLock { $0 }
        XCTAssertEqual(final.count, totalFrames)
        XCTAssertEqual(final.width, fixture.width)
        XCTAssertEqual(final.height, fixture.height)
        XCTAssertGreaterThanOrEqual(rate, 25, String(format: "decode rate %.1f fps < 25 fps", rate))
    }

    func testCallbacksHopToActor() async throws {
        let fixture = try videoFixture()
        let firstFrame = try XCTUnwrap(fixture.frames.first)
        let data = try XCTUnwrap(Data(base64Encoded: firstFrame.nal_units))

        let decoded = expectation(description: "video decoded off caller thread")
        let callbackThread = TestBox<Thread?>(nil)
        let video = LinkVideo { _ in
            callbackThread.withLock { $0 = Thread.current }
            decoded.fulfill()
        }
        defer { video.close() }
        let returned = DispatchSemaphore(value: 0)
        let enqueueElapsed = TestBox<TimeInterval>(0)
        DispatchQueue.global(qos: .userInitiated).async {
            let start = Date()
            video.onFrame(nalUnits: data, timestampUs: 0, keyframe: true)
            enqueueElapsed.withLock { $0 = Date().timeIntervalSince(start) }
            returned.signal()
        }
        XCTAssertEqual(returned.wait(timeout: .now() + 2), .success)
        let elapsed = enqueueElapsed.withLock { $0 }
        XCTAssertLessThan(elapsed, 0.05, "onFrame must return without decoding on the Rust callback")
        await fulfillment(of: [decoded], timeout: 10)
        XCTAssertNotNil(callbackThread.withLock { $0 })

        let host = try await LinkTestHost.start()
        let (signaling, link) = try await openLink(host)
        defer {
            Task {
                await link.close()
                await signaling.close()
                await host.stop()
            }
        }
        try await timed("link connect") { try await link.connect() }
        let updates = await link.updates()
        let consumer = Task {
            var events = 0
            for await update in updates {
                if case .status(.closed) = update { break }
                if case .frame(.welcome) = update { events += 1 }
            }
            return events
        }
        let outcomes = await withTaskGroup(of: Bool.self) { group in
            for index in 0..<4 {
                group.addTask {
                    do {
                        let result = try await link.request(
                            method: "system.ping",
                            params: ["note": .string("concurrent-\(index)")],
                            opId: nil
                        )
                        return result["seq"]?.intValue != nil
                    } catch {
                        return false
                    }
                }
            }
            var results: [Bool] = []
            for await result in group { results.append(result) }
            return results
        }
        XCTAssertEqual(outcomes.count, 4)
        XCTAssertTrue(outcomes.allSatisfy { $0 }, "concurrent callbacks/requests must remain safe")
        await link.close()
        await signaling.close()
        await host.stop()
        consumer.cancel()
    }

    func testSessionStartsAndStopsRepeatedly() async throws {
        let host = try await LinkTestHost.start()
        let signaling = try await host.connectSignaling()
        // Hosted simulators can stall for longer than the 10 s product default.
        let link = LinkConnection(signaling: signaling, handshakeTimeout: .seconds(60))
        let (log, directory) = try temporaryEventLog()
        defer {
            try? FileManager.default.removeItem(at: directory)
            Task {
                await link.close()
                await signaling.close()
                await host.stop()
            }
        }
        let session = await MainActor.run { Session(connection: link, eventLog: log) }
        try await timed("first start") { try await session.start() }
        let connected = await waitUntil { session.status == .connected }
        XCTAssertTrue(connected, "Session must start over LinkConnection")
        await session.stop()
        let stopped = await MainActor.run { session.status == .closed }
        XCTAssertTrue(stopped)
        try await timed("restart") { try await session.start() }
        let restarted = await waitUntil { session.status == .connected }
        XCTAssertTrue(restarted, "Session must restart over the same LinkConnection")
        await session.stop()
        await link.close()
        await signaling.close()
        await host.stop()
    }

    func testOwnedSignalingClosesAndReconnectsAfterClose() async throws {
        let host = try await LinkTestHost.start()
        let signaling = try await host.connectSignaling()
        let link = LinkConnection(
            signaling: signaling,
            ownsSignaling: true,
            handshakeTimeout: LinkTestHost.setupTimeout
        )
        defer { Task { await link.close(); await host.stop() } }
        try await link.connect()
        let connected = await link.status()
        XCTAssertEqual(connected, .connected)
        await link.close()
        let signalingClosed = await signaling.status()
        XCTAssertEqual(signalingClosed, .closed, "close must close the owned signaling socket")
        let linkClosed = await link.status()
        XCTAssertEqual(linkClosed, .closed)

        try await link.connect()
        let reconnected = await link.status()
        XCTAssertEqual(reconnected, .connected, "the link must connect again after close")
        let ping = try await link.request(
            method: "system.ping",
            params: ["note": .string("after-close")],
            opId: nil
        )
        XCTAssertNotNil(ping["seq"]?.intValue)
        await link.close()
        await host.stop()
    }

    func testOwnedSignalingFallbackClosesAndReconnectsAfterClose() async throws {
        let host = try await LinkTestHost.start()
        let primarySignaling = try await host.connectSignaling()
        let primary = LinkConnection(
            signaling: primarySignaling,
            ownsSignaling: true,
            handshakeTimeout: LinkTestHost.setupTimeout
        )
        let fallbackSignaling = RecordingSignalingConnection()
        let fallback = LinkConnection(signaling: fallbackSignaling, ownsSignaling: true)
        let connection = FallbackConnection(
            primary: primary,
            fallback: fallback,
            retryBaseMillis: 1_000,
            retryMaxMillis: 1_000
        )
        defer { Task { await connection.close(); await host.stop() } }
        try await connection.connect()
        let connected = await connection.status()
        XCTAssertEqual(connected, .connected)
        await connection.close()
        let primarySignalingClosed = await primarySignaling.status()
        XCTAssertEqual(primarySignalingClosed, .closed)
        XCTAssertEqual(fallbackSignaling.closeCount, 1)

        try await connection.connect()
        let reconnected = await connection.status()
        XCTAssertEqual(reconnected, .connected, "the fallback connection must connect again after close")
        let ping = try await connection.request(
            method: "system.ping",
            params: ["note": .string("after-close-fallback")],
            opId: nil
        )
        XCTAssertNotNil(ping["seq"]?.intValue)
        await connection.close()
        await host.stop()
    }

    func testTerminalAndHandshakeTimeoutErrors() async throws {
        let unauthorizedSignaling = FakeConnection()
        await unauthorizedSignaling.failNextConnect(ConnectionError.unauthorized)
        let unauthorizedLink = LinkConnection(signaling: unauthorizedSignaling)
        do {
            try await unauthorizedLink.connect()
            XCTFail("expected unauthorized")
        } catch let error as ConnectionError {
            XCTAssertEqual(error, .unauthorized)
        }
        let unauthorizedStatus = await unauthorizedLink.status()
        XCTAssertEqual(unauthorizedStatus, .unauthorized)
        let terminal = await unauthorizedLink.lastTerminalError()
        XCTAssertEqual(terminal, .unauthorized)
        await unauthorizedLink.close()
        let closedStatus = await unauthorizedLink.status()
        XCTAssertEqual(closedStatus, .closed)

        let hangingSignaling = FakeConnection(handler: { method, params in
            if method == "link.offer" {
                try? await Task.sleep(for: .seconds(1))
                return [:]
            }
            return [:]
        })
        let timedLink = LinkConnection(
            signaling: hangingSignaling,
            handshakeTimeout: .milliseconds(120),
            reconnectBaseMillis: 10,
            reconnectMaxMillis: 20
        )
        let started = Date()
        do {
            try await timedLink.connect()
            XCTFail("expected handshake timeout")
        } catch let error as ConnectionError {
            XCTAssertEqual(error, .timeout)
        }
        XCTAssertLessThan(Date().timeIntervalSince(started), 2)
        let timeoutStatus = await timedLink.status()
        XCTAssertEqual(timeoutStatus, .closed)
        await timedLink.close()

        let failingSignaling = FakeConnection(handler: { method, _ in
            if method == "link.offer" {
                throw ProtocolRPCError(code: "link_unavailable", message: "sevn-link is not running")
            }
            return [:]
        })
        let failingLink = LinkConnection(
            signaling: failingSignaling,
            handshakeTimeout: .milliseconds(120),
            reconnectBaseMillis: 5,
            reconnectMaxMillis: 10
        )
        let failingStarted = Date()
        do {
            try await failingLink.connect()
            XCTFail("expected quick link.offer failures to end in a handshake timeout")
        } catch let error as ConnectionError {
            XCTAssertEqual(error, .timeout)
        }
        XCTAssertLessThan(Date().timeIntervalSince(failingStarted), 2)
        let failingStatus = await failingLink.status()
        XCTAssertEqual(failingStatus, .closed)
        await failingLink.close()

        let cancellingLink = LinkConnection(signaling: hangingSignaling, handshakeTimeout: .seconds(10))
        let connectTask = Task { try await cancellingLink.connect() }
        try await Task.sleep(for: .milliseconds(60))
        connectTask.cancel()
        do {
            try await connectTask.value
            XCTFail("expected cancelled connect")
        } catch is CancellationError {
            // cancelled waiter unwinds without leaving the handshake wedged
        }
        await cancellingLink.close()
    }

    func testFailedProbeFailsAllHandshakeWaiters() async throws {
        let host = try await LinkTestHost.start()
        let signaling = try await host.connectSignaling()
        defer {
            Task {
                await signaling.close()
                await host.stop()
            }
        }
        let link = LinkConnection(
            signaling: signaling,
            handshakeTimeout: .seconds(5),
            requestTimeout: .zero,
            reconnectBaseMillis: 10,
            reconnectMaxMillis: 20
        )
        defer {
            Task { await link.close() }
        }
        let outcomes = await withTaskGroup(of: Result<Void, Error>.self) { group in
            for _ in 0..<2 {
                group.addTask {
                    do {
                        try await link.connect()
                        return .success(())
                    } catch {
                        return .failure(error)
                    }
                }
            }
            var results: [Result<Void, Error>] = []
            for await result in group { results.append(result) }
            return results
        }
        XCTAssertEqual(outcomes.count, 2)
        for outcome in outcomes {
            switch outcome {
            case .success:
                XCTFail("a probe timeout must not complete the handshake")
            case .failure(let error as ConnectionError):
                XCTAssertEqual(error, .timeout)
            case .failure(let error):
                XCTFail("expected timeout, got \(error)")
            }
        }
        let status = await link.status()
        XCTAssertEqual(status, .closed)
        await link.close()
        await signaling.close()
        await host.stop()
    }

    func testSignalingConnectTimeoutIsBounded() async throws {
        let signaling = WebSocketConnection(
            url: URL(string: "ws://127.0.0.1:1/ws")!,
            token: "unused",
            reconnectBaseMillis: 10,
            reconnectMaxMillis: 20,
            handshakeTimeout: .seconds(5),
            requestTimeout: .seconds(1)
        )
        let link = LinkConnection(
            signaling: signaling,
            handshakeTimeout: .milliseconds(150),
            reconnectBaseMillis: 10,
            reconnectMaxMillis: 20
        )
        let started = Date()
        do {
            try await link.connect()
            XCTFail("expected signaling handshake to time out")
        } catch let error as ConnectionError {
            XCTAssertEqual(error, .timeout)
        }
        XCTAssertLessThan(Date().timeIntervalSince(started), 2)
        let status = await link.status()
        XCTAssertEqual(status, .closed)
        let closeStarted = Date()
        await link.close()
        XCTAssertLessThan(Date().timeIntervalSince(closeStarted), 2)
        await signaling.close()
    }

    func testFallbackConnectWaitsForDelayedPrimaryConnectedStatus() async throws {
        let primary = FakeConnection()
        let fallback = FakeConnection()
        await primary.delayNextConnectStatus()
        let connection = FallbackConnection(
            primary: primary,
            fallback: fallback,
            retryBaseMillis: 1_000,
            retryMaxMillis: 1_000
        )
        defer { Task { await connection.close() } }
        let recorder = TestBox<[String]>([])
        let updates = await connection.updates()
        let pump = Task {
            for await update in updates {
                recorder.withLock { seen in
                    switch update {
                    case .status(let status):
                        seen.append("status:\(status.rawValue)")
                    case .frame(.welcome):
                        seen.append("welcome")
                    case .frame(.evt(let event)):
                        seen.append("evt:\(event.s)")
                    default:
                        break
                    }
                }
            }
        }
        defer { pump.cancel() }
        let returned = TestBox(false)
        let connecting = Task {
            try await connection.connect()
            returned.withLock { $0 = true }
        }
        let primaryConnected = await waitForCondition { await primary.connectCompleted == 1 }
        XCTAssertTrue(primaryConnected, "primary.connect must have returned")
        try await Task.sleep(for: .milliseconds(100))
        XCTAssertFalse(
            returned.withLock { $0 },
            "connect() must not return before the fallback connection is connected"
        )
        let earlyStatus = await connection.status()
        XCTAssertNotEqual(earlyStatus, .connected)
        await primary.releaseConnectStatus()
        try await connecting.value
        let status = await connection.status()
        XCTAssertEqual(status, .connected)
        XCTAssertTrue(returned.withLock { $0 })
        await primary.emitEvent(
            seq: 1,
            kind: "bot.updated",
            data: ["bot_id": .string("bot_1")]
        )
        let delivered = await waitForCondition {
            recorder.withLock { $0.contains("evt:1") }
        }
        XCTAssertTrue(delivered, "events after connect must still arrive")
        let seen = recorder.withLock { $0 }
        XCTAssertEqual(seen.filter { $0 == "welcome" }.count, 1, "welcome must not repeat: \(seen)")
        XCTAssertLessThan(
            try XCTUnwrap(seen.firstIndex(of: "welcome")),
            try XCTUnwrap(seen.firstIndex(of: "evt:1")),
            "welcome must come before later events: \(seen)"
        )
        let connectedStatuses = seen.filter { $0 == "status:connected" }.count
        XCTAssertEqual(connectedStatuses, 1, "connected must be reported once: \(seen)")
    }

    func testFallbackConnectWaitsForDelayedFallbackConnectedStatus() async throws {
        let primary = FakeConnection()
        await primary.failNextConnect(ConnectionError.transport("primary down"))
        let fallback = FakeConnection()
        await fallback.delayNextConnectStatus()
        let connection = FallbackConnection(
            primary: primary,
            fallback: fallback,
            retryBaseMillis: 1_000,
            retryMaxMillis: 1_000
        )
        defer { Task { await connection.close() } }
        let returned = TestBox(false)
        let connecting = Task {
            try await connection.connect()
            returned.withLock { $0 = true }
        }
        let fallbackConnected = await waitForCondition { await fallback.connectCompleted == 1 }
        XCTAssertTrue(fallbackConnected, "fallback.connect must have returned")
        try await Task.sleep(for: .milliseconds(100))
        XCTAssertFalse(
            returned.withLock { $0 },
            "connect() must not return before the fallback status update is handled"
        )
        let earlyStatus = await connection.status()
        XCTAssertNotEqual(earlyStatus, .connected)
        await fallback.releaseConnectStatus()
        try await connecting.value
        let status = await connection.status()
        XCTAssertEqual(status, .connected)
        let reason = await connection.liveVideoUnavailableReason()
        XCTAssertNotNil(reason)
    }

    func testFallbackConnectFallsBackWhenPrimaryDropsBeforeDelayedStatus() async throws {
        let primary = FakeConnection()
        let fallback = FakeConnection()
        await primary.delayNextConnectStatus()
        let connection = FallbackConnection(
            primary: primary,
            fallback: fallback,
            retryBaseMillis: 1_000,
            retryMaxMillis: 1_000
        )
        defer { Task { await connection.close() } }
        let returned = TestBox(false)
        let connecting = Task {
            try await connection.connect()
            returned.withLock { $0 = true }
        }
        let primaryConnected = await waitForCondition { await primary.connectCompleted == 1 }
        XCTAssertTrue(primaryConnected)
        await primary.emitStatus(.reconnecting)
        try await connecting.value
        let status = await connection.status()
        XCTAssertEqual(status, .connected)
        XCTAssertTrue(returned.withLock { $0 })
        let reason = await connection.liveVideoUnavailableReason()
        XCTAssertNotNil(reason)
    }

    func testFallbackConnectClosedWhileWaitingForDelayedStatusThrowsClosed() async throws {
        let primary = FakeConnection()
        let fallback = FakeConnection()
        await primary.delayNextConnectStatus()
        let connection = FallbackConnection(primary: primary, fallback: fallback)
        let connecting = Task { try await connection.connect() }
        let primaryConnected = await waitForCondition { await primary.connectCompleted == 1 }
        XCTAssertTrue(primaryConnected)
        let clock = ContinuousClock()
        let started = clock.now
        await connection.close()
        XCTAssertLessThan(clock.now - started, .seconds(1), "close must not wait for a delayed status")
        await primary.releaseConnectStatus()
        do {
            try await connecting.value
            XCTFail("connect must fail when closed while waiting for status")
        } catch let error as ConnectionError {
            XCTAssertEqual(error, .closed)
        }
        let status = await connection.status()
        XCTAssertEqual(status, .closed)
    }
    func testLinkConnectionGatesWireFramesUntilLinkConnectedAndDropsWireWelcome() async throws {
        let signaling = RecordingSignalingConnection()
        let fake = FakeLinkClient()
        let link = LinkConnection(
            signaling: signaling,
            handshakeTimeout: .seconds(2),
            reconnectBaseMillis: 10,
            reconnectMaxMillis: 10,
            clientFactory: { _ in fake }
        )
        let recorder = LinkUpdateRecorder()
        let updates = await link.updates()
        let pump = Task {
            for await update in updates {
                recorder.append(update)
            }
        }
        defer { pump.cancel() }
        let connecting = Task { try await link.connect() }
        let attemptReady = await waitForCondition {
            await link.hasCurrentAttempt && fake.connectCount == 1
        }
        XCTAssertTrue(attemptReady, "the attempt must start before connect returns")

        let fakeEvt = """
        {"t":"evt","s":99,"k":"turn.delta","d":{"agent_id":"agent_evil","text":"injected"}}
        """
        let fakeWelcome = """
        {"t":"welcome","caps":[],"host_seq":999,"proto":1}
        """
        fake.emitText(channel: .events, text: fakeEvt)
        fake.emitText(channel: .events, text: fakeWelcome)
        fake.emitText(channel: .rpc, text: fakeWelcome)
        fake.emitText(channel: .files, text: fakeEvt)
        fake.emitBinary(channel: .files, bytes: Data([0xde, 0xad, 0xbe, 0xef]))
        fake.emitState(.connected)
        try await connecting.value

        let connected = await link.status()
        XCTAssertEqual(connected, .connected)
        let delivered = await waitForCondition {
            recorder.welcomeSeqs.contains(42)
        }
        XCTAssertTrue(delivered, "the link's own welcome must be emitted")

        fake.emitText(channel: .rpc, text: fakeWelcome)
        fake.emitText(
            channel: .events,
            text: "{\"t\":\"evt\",\"s\":5,\"k\":\"turn.delta\",\"d\":{\"agent_id\":\"agent_1\",\"text\":\"live\"}}"
        )
        let sawLive = await waitForCondition {
            recorder.evtSeqs.contains(5)
        }
        XCTAssertTrue(sawLive, "events after the link is connected must still arrive")
        let welcomeSeqs = recorder.welcomeSeqs
        XCTAssertEqual(welcomeSeqs, [42], "wire welcome frames must never be forwarded: \(welcomeSeqs)")
        XCTAssertFalse(
            recorder.evtSeqs.contains(99),
            "pre-connect evt frames must never be emitted: \(recorder.evtSeqs)"
        )
        await link.close()
    }

    func testLinkConnectionPassesRemainingBudgetToClientAllocation() async throws {
        let credentials = EdgeRelayCredentials(
            hostID: "host_budget",
            deviceID: "dev_budget",
            urls: ["turn:relay.example:3478?transport=udp"],
            username: "budget-user",
            credential: "budget-pass",
            ttl: 3600
        )
        let signaling = RecordingRelayCredentialsSignalingConnection(results: [.success(credentials)])
        let fake = FakeLinkClient()
        let captured = TestBox<LinkConfig?>(nil)
        let link = LinkConnection(
            signaling: signaling,
            handshakeTimeout: .seconds(2),
            reconnectBaseMillis: 10,
            reconnectMaxMillis: 10,
            clientFactory: { config in
                captured.withLock { $0 = config }
                return fake
            }
        )
        let connecting = Task { try await link.connect() }
        let attemptReady = await waitForCondition {
            await link.hasCurrentAttempt && fake.connectCount == 1
        }
        XCTAssertTrue(attemptReady)
        fake.emitState(.connected)
        try await connecting.value
        let config = try XCTUnwrap(captured.withLock { $0 })
        let timeout = try XCTUnwrap(config.connectTimeoutMs)
        XCTAssertGreaterThan(timeout, 1_500, "short remaining budget must be passed down")
        XCTAssertLessThanOrEqual(timeout, 2_000, "allocation must stay inside the attempt deadline")
        await link.close()
    }

    func testLinkConnectionCapsAllocationBudgetAtEightSeconds() async throws {
        let credentials = EdgeRelayCredentials(
            hostID: "host_cap",
            deviceID: "dev_cap",
            urls: ["turn:relay.example:3478?transport=udp"],
            username: "cap-user",
            credential: "cap-pass",
            ttl: 3600
        )
        let signaling = RecordingRelayCredentialsSignalingConnection(results: [.success(credentials)])
        let fake = FakeLinkClient()
        let captured = TestBox<LinkConfig?>(nil)
        let link = LinkConnection(
            signaling: signaling,
            handshakeTimeout: .seconds(60),
            reconnectBaseMillis: 10,
            reconnectMaxMillis: 10,
            clientFactory: { config in
                captured.withLock { $0 = config }
                return fake
            }
        )
        let connecting = Task { try await link.connect() }
        let attemptReady = await waitForCondition {
            await link.hasCurrentAttempt && fake.connectCount == 1
        }
        XCTAssertTrue(attemptReady)
        fake.emitState(.connected)
        try await connecting.value
        let config = try XCTUnwrap(captured.withLock { $0 })
        XCTAssertEqual(
            config.connectTimeoutMs,
            8_000,
            "an edge attempt must cap stalled TURN allocation at 8 seconds"
        )
        await link.close()
    }

    func testLinkConnectionRetriesStalledAllocationWithFreshCredentials() async throws {
        let firstCredentials = EdgeRelayCredentials(
            hostID: "host_retry",
            deviceID: "dev_retry",
            urls: ["turn:first.example:3478?transport=udp"],
            username: "first-user",
            credential: "first-pass",
            ttl: 3600
        )
        let secondCredentials = EdgeRelayCredentials(
            hostID: "host_retry",
            deviceID: "dev_retry",
            urls: ["turn:second.example:3478?transport=udp"],
            username: "second-user",
            credential: "second-pass",
            ttl: 3600
        )
        let signaling = RecordingRelayCredentialsSignalingConnection(
            results: [.success(firstCredentials), .success(secondCredentials)]
        )
        let firstClient = FakeLinkClient()
        firstClient.failConnect(
            after: 0.25,
            error: LinkError.ConnectFailed("relay allocation failed")
        )
        let secondClient = FakeLinkClient()
        let clients = TestBox<[FakeLinkClient]>([firstClient, secondClient])
        let configs = TestBox<[LinkConfig]>([])
        let link = LinkConnection(
            signaling: signaling,
            handshakeTimeout: .seconds(3),
            reconnectBaseMillis: 10,
            reconnectMaxMillis: 10,
            clientFactory: { config in
                configs.withLock { $0.append(config) }
                return clients.withLock { list in list.removeFirst() }
            }
        )
        let clock = ContinuousClock()
        let started = clock.now
        let connecting = Task { try await link.connect() }
        let secondStarted = await waitForCondition {
            await secondClient.connectCount == 1
        }
        XCTAssertTrue(secondStarted, "a failed allocation must retry within the attempt deadline")
        secondClient.emitState(.connected)
        try await connecting.value
        XCTAssertLessThan(clock.now - started, .seconds(3))
        let captured = configs.withLock { $0 }
        XCTAssertEqual(captured.count, 2)
        XCTAssertEqual(captured[0].relay?.urls, firstCredentials.urls)
        XCTAssertEqual(captured[1].relay?.urls, secondCredentials.urls)
        XCTAssertEqual(captured[0].relay?.username, "first-user")
        XCTAssertEqual(captured[1].relay?.username, "second-user")
        let fetches = await signaling.relayCallCount
        XCTAssertEqual(fetches, 2, "the retry must fetch fresh TURN credentials")
        await link.close()
    }

}


private final class LinkUpdateRecorder: @unchecked Sendable {
    private let lock = NSLock()
    private var updates: [ConnectionUpdate] = []

    func append(_ update: ConnectionUpdate) {
        lock.withLock { updates.append(update) }
    }

    var welcomeSeqs: [Int] {
        lock.withLock {
            updates.compactMap { update in
                if case .frame(.welcome(let welcome)) = update { return welcome.host_seq }
                return nil
            }
        }
    }

    var evtSeqs: [Int] {
        lock.withLock {
            updates.compactMap { update in
                if case .frame(.evt(let event)) = update { return event.s }
                return nil
            }
        }
    }
}

private final class FakeLinkClient: LinkClientProtocol, @unchecked Sendable {
    private let lock = NSLock()
    private var listener: LinkListener?
    private var signaling: Signaling?
    private var signer: HandshakeSigner?
    private var texts: [(Channel, String)] = []
    private var binaries = 0
    private var connectCalls = 0
    private var closeCalls = 0
    private var connectDelay: TimeInterval = 0
    private var connectFailure: Error?

    var connectCount: Int { lock.withLock { connectCalls } }
    var closeCount: Int { lock.withLock { closeCalls } }
    var sentTexts: [(Channel, String)] { lock.withLock { texts } }

    private func currentListener() -> LinkListener? {
        lock.withLock { listener }
    }

    func failConnect(after delay: TimeInterval, error: Error) {
        lock.withLock {
            connectDelay = delay
            connectFailure = error
        }
    }

    func connect(signaling: Signaling, signer: HandshakeSigner) throws {
        let outcome: (TimeInterval, Error?) = lock.withLock {
            self.signaling = signaling
            self.signer = signer
            connectCalls += 1
            return (connectDelay, connectFailure)
        }
        if outcome.0 > 0 {
            Thread.sleep(forTimeInterval: outcome.0)
        }
        if let error = outcome.1 {
            throw error
        }
    }

    func close() {
        lock.withLock { closeCalls += 1 }
    }

    func onAnswer(sdp: String, candidates: [String]) {}

    func onCandidate(candidate: String) {}

    func openStream(id: String) -> StreamHandle {
        StreamHandle(id: id)
    }

    func sendBinary(channel: Channel, bytes: Data) {
        lock.withLock { binaries += 1 }
    }

    func sendText(channel: Channel, text: String) {
        lock.withLock { texts.append((channel, text)) }
        guard
            let data = text.data(using: .utf8),
            let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
            object["t"] as? String == "req",
            object["m"] as? String == "sync.since",
            let id = object["id"] as? String,
            let response = try? JSONSerialization.data(
                withJSONObject: [
                    "t": "res",
                    "id": id,
                    "r": ["host_seq": 42, "more": false, "next_seq": 42],
                ]
            ),
            let encoded = String(data: response, encoding: .utf8)
        else {
            return
        }
        currentListener()?.onText(channel: .rpc, text: encoded)
    }

    func setListener(listener: LinkListener) {
        lock.withLock { self.listener = listener }
    }

    func startVideo(listener: VideoListener) {}

    func emitText(channel: Channel, text: String) {
        currentListener()?.onText(channel: channel, text: text)
    }

    func emitBinary(channel: Channel, bytes: Data) {
        currentListener()?.onBinary(channel: channel, bytes: bytes)
    }

    func emitState(_ state: LinkState) {
        currentListener()?.onState(state: state)
    }
}

private final class RecordingRelayCredentialsSignalingConnection: RecordingSignalingConnection, RelayCredentialsDelivering, @unchecked Sendable {
    private let results: [Result<EdgeRelayCredentials, ConnectionError>]
    private let relayLock = NSLock()
    private var calls = 0

    init(results: [Result<EdgeRelayCredentials, ConnectionError>]) {
        self.results = results
        super.init()
    }

    var relayCallCount: Int { relayLock.withLock { calls } }

    func relayCredentials() async throws -> EdgeRelayCredentials {
        let result = relayLock.withLock {
            let current = results[min(calls, results.count - 1)]
            calls += 1
            return current
        }
        return try result.get()
    }
}
