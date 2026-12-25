import CoreVideo
import Foundation
import SevnLink

/// One decoded screen video frame delivered to the Computer panel (plan 0075 D2/D7).
public struct ScreenVideoFrame: @unchecked Sendable {
    public let pixelBuffer: CVPixelBuffer
    public let timestampUs: UInt64
    public let keyframe: Bool

    public init(pixelBuffer: CVPixelBuffer, timestampUs: UInt64, keyframe: Bool) {
        self.pixelBuffer = pixelBuffer
        self.timestampUs = timestampUs
        self.keyframe = keyframe
    }

    public init(_ frame: LinkVideoFrame) {
        self.init(
            pixelBuffer: frame.pixelBuffer,
            timestampUs: frame.timestampUs,
            keyframe: frame.keyframe
        )
    }
}

/// The media receiver abstraction used by the Computer panel; tests inject a mock.
public protocol ScreenVideoMedia: AnyObject, Sendable {
    func start(onFrame: @escaping @Sendable (ScreenVideoFrame) -> Void)
    func stop()
}

/// The existing 0068 `LinkVideo` VideoToolbox decoder presented to the panel (D2).
public final class LinkScreenMedia: ScreenVideoMedia, @unchecked Sendable {
    public let video: LinkVideo
    private let lock = NSLock()
    private var task: Task<Void, Never>?
    private var streamID: UUID?

    public init(video: LinkVideo = LinkVideo()) {
        self.video = video
    }

    public func start(onFrame: @escaping @Sendable (ScreenVideoFrame) -> Void) {
        stop()
        let (stream, id) = video.newFrameStream()
        let task = Task {
            for await frame in stream {
                if Task.isCancelled { break }
                onFrame(ScreenVideoFrame(frame))
            }
        }
        lock.lock()
        self.task = task
        self.streamID = id
        lock.unlock()
    }

    public func stop() {
        lock.lock()
        let running = task
        let id = streamID
        task = nil
        streamID = nil
        lock.unlock()
        running?.cancel()
        if let id {
            video.finishFrameStream(id)
        }
    }

    deinit {
        let running = task
        let id = streamID
        running?.cancel()
        if let id {
            video.finishFrameStream(id)
        }
    }
}
