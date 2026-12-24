import CoreVideo
import Foundation
import SevnContracts
import SevnKit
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

private struct LinkTestHost: @unchecked Sendable {
    let websocketURL: URL
    let token: String
    let stop: @Sendable () async -> Void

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

    private func openLink(
        _ host: LinkTestHost,
        video: LinkVideo? = nil,
        handshakeTimeout: Duration = .seconds(10),
        requestTimeout: Duration = .seconds(30)
    ) async throws -> (WebSocketConnection, LinkConnection) {
        let signaling = WebSocketConnection(url: host.websocketURL, token: host.token)
        try await signaling.connect()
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

        try await link.connect()
        let reconnected = await link.status()
        XCTAssertEqual(reconnected, .connected)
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

    func testConnectsAndPingsOverDataChannel() async throws {
        try redGate("W4")
        try await exerciseConnectPingAndReplay()
    }

    func testSameOnIOSSimulator() async throws {
        try redGate("W4")
        try await exerciseConnectPingAndReplay()
    }

    func testConnectionProtocolConformance() async throws {
        try redGate("W4")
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
        try redGate("W4")
        let fixture = try videoFixture()
        let decoded = expectation(description: "decoded fixture frames")
        let lock = NSLock()
        var frames: [LinkVideoFrame] = []
        let video = LinkVideo { frame in
            lock.lock()
            frames.append(frame)
            let count = frames.count
            lock.unlock()
            if count == fixture.frames.count {
                decoded.fulfill()
            }
        }
        defer { video.close() }
        var timestamp: UInt64 = 0
        for frame in fixture.frames {
            let data = try Data(base64Encoded: try XCTUnwrap(frame.nal_units))
            video.onFrame(nalUnits: data, timestampUs: timestamp, keyframe: frame.keyframe)
            timestamp += 1_000_000 / UInt64(fixture.fps)
        }
        await fulfillment(of: [decoded], timeout: 15)
        lock.lock()
        let output = frames
        lock.unlock()
        XCTAssertEqual(output.count, fixture.frames.count)
        let first = try XCTUnwrap(output.first)
        XCTAssertEqual(CVPixelBufferGetWidth(first.pixelBuffer), fixture.width)
        XCTAssertEqual(CVPixelBufferGetHeight(first.pixelBuffer), fixture.height)
        XCTAssertEqual(first.timestampUs, 0)
        XCTAssertTrue(first.keyframe)
    }

    func testVideoDecodesThirtySecondsAt25FPS() async throws {
        try redGate("W4")
        let fixture = try videoFixture()
        let totalFrames = fixture.fps * 30
        let decoded = expectation(description: "decoded 30 seconds of video")
        let lock = NSLock()
        var decodedCount = 0
        var width = 0
        var height = 0
        let video = LinkVideo { frame in
            lock.lock()
            decodedCount += 1
            let count = decodedCount
            width = CVPixelBufferGetWidth(frame.pixelBuffer)
            height = CVPixelBufferGetHeight(frame.pixelBuffer)
            lock.unlock()
            if count == totalFrames {
                decoded.fulfill()
            }
        }
        defer { video.close() }
        let encoded = try fixture.frames.map { frame in
            (try Data(base64Encoded: try XCTUnwrap(frame.nal_units)), frame.keyframe)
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
        lock.lock()
        let finalCount = decodedCount
        let finalWidth = width
        let finalHeight = height
        lock.unlock()
        XCTAssertEqual(finalCount, totalFrames)
        XCTAssertEqual(finalWidth, fixture.width)
        XCTAssertEqual(finalHeight, fixture.height)
        XCTAssertGreaterThanOrEqual(rate, 25, String(format: "decode rate %.1f fps < 25 fps", rate))
    }

    func testCallbacksHopToActor() async throws {
        try redGate("W4")
        let fixture = try videoFixture()
        let firstFrame = try XCTUnwrap(fixture.frames.first)
        let data = try Data(base64Encoded: try XCTUnwrap(firstFrame.nal_units))

        let decoded = expectation(description: "video decoded off caller thread")
        let callbackLock = NSLock()
        var callbackThread: Thread?
        let video = LinkVideo { _ in
            callbackLock.lock()
            callbackThread = Thread.current
            callbackLock.unlock()
            decoded.fulfill()
        }
        defer { video.close() }
        let returned = DispatchSemaphore(value: 0)
        var enqueueElapsed: TimeInterval = 0
        let enqueueLock = NSLock()
        DispatchQueue.global(qos: .userInitiated).async {
            let start = Date()
            video.onFrame(nalUnits: data, timestampUs: 0, keyframe: true)
            enqueueLock.lock()
            enqueueElapsed = Date().timeIntervalSince(start)
            enqueueLock.unlock()
            returned.signal()
        }
        XCTAssertEqual(returned.wait(timeout: .now() + 2), .success)
        enqueueLock.lock()
        let elapsed = enqueueElapsed
        enqueueLock.unlock()
        XCTAssertLessThan(elapsed, 0.05, "onFrame must return without decoding on the Rust callback")
        await fulfillment(of: [decoded], timeout: 10)
        XCTAssertNotNil(callbackThread)

        let host = try await LinkTestHost.start()
        let (signaling, link) = try await openLink(host)
        defer {
            Task {
                await link.close()
                await signaling.close()
                await host.stop()
            }
        }
        try await link.connect()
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
}
