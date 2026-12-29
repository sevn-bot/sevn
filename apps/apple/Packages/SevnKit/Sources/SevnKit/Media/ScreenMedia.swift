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
    func start(owner: UUID, onFrame: @escaping @Sendable (ScreenVideoFrame) -> Void)
    func stop(owner: UUID)
}

/// The existing 0068 `LinkVideo` VideoToolbox decoder presented to the panel (D2).
public final class LinkScreenMedia: ScreenVideoMedia, @unchecked Sendable {
    private struct ActiveSession {
        let task: Task<Void, Never>
        let streamID: UUID
    }

    public let video: LinkVideo
    private let lock = NSLock()
    private var sessions: [UUID: ActiveSession] = [:]

    public init(video: LinkVideo = LinkVideo()) {
        self.video = video
    }

    public func start(owner: UUID, onFrame: @escaping @Sendable (ScreenVideoFrame) -> Void) {
        stop(owner: owner)
        let (stream, id) = video.newFrameStream()
        let task = Task {
            for await frame in stream {
                if Task.isCancelled { break }
                onFrame(ScreenVideoFrame(frame))
            }
        }
        lock.lock()
        sessions[owner] = ActiveSession(task: task, streamID: id)
        lock.unlock()
    }

    public func stop(owner: UUID) {
        lock.lock()
        let session = sessions.removeValue(forKey: owner)
        lock.unlock()
        guard let session else { return }
        session.task.cancel()
        video.finishFrameStream(session.streamID)
    }

    public func stopAll() {
        lock.lock()
        let active = Array(sessions.values)
        sessions.removeAll()
        lock.unlock()
        for session in active {
            session.task.cancel()
            video.finishFrameStream(session.streamID)
        }
    }

    deinit {
        let active = Array(sessions.values)
        sessions.removeAll()
        for session in active {
            session.task.cancel()
            video.finishFrameStream(session.streamID)
        }
    }
}
