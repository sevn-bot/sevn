import CoreMedia
import CoreVideo
import Foundation
import SevnLink
import VideoToolbox

/// One decoded H.264 frame from the sevn-link video track (plan 0068 D4).
public struct LinkVideoFrame: @unchecked Sendable {
    public let pixelBuffer: CVPixelBuffer
    public let timestampUs: UInt64
    public let keyframe: Bool

    public init(pixelBuffer: CVPixelBuffer, timestampUs: UInt64, keyframe: Bool) {
        self.pixelBuffer = pixelBuffer
        self.timestampUs = timestampUs
        self.keyframe = keyframe
    }
}

/// Decodes Annex-B H.264 access units from `SevnLink.VideoListener` with VideoToolbox.
///
/// `onFrame` is called on the Rust-owned thread and only enqueues the access unit; all
/// parsing and `VTDecompressionSession` calls run in order on a private serial queue.
/// `onDecodedFrame` and each stream from `newFrameStream()` deliver decoded pixel buffers on that queue.
public final class LinkVideo: VideoListener, @unchecked Sendable {
    public typealias FrameHandler = @Sendable (LinkVideoFrame) -> Void

    private final class DecoderState: @unchecked Sendable {
        var parameterSets: [Data] = []
        var formatDescription: CMVideoFormatDescription?
        var session: VTDecompressionSession?
        var closed = false

        func invalidate() {
            closed = true
            if let session {
                VTDecompressionSessionInvalidate(session)
            }
            session = nil
            formatDescription = nil
            parameterSets = []
        }
    }

    private let queue = DispatchQueue(label: "bot.sevn.link.video")
    private let state = DecoderState()
    private let handler: FrameHandler?
    private let streamLock = NSLock()
    private var streams: [UUID: AsyncStream<LinkVideoFrame>.Continuation] = [:]

    public init(onDecodedFrame: FrameHandler? = nil) {
        self.handler = onDecodedFrame
    }

    deinit {
        Self.shutdown(queue: queue, state: state)
        finishAllStreams()
    }

    public func close() {
        Self.shutdown(queue: queue, state: state)
        finishAllStreams()
    }

    /// A fresh decoded-frame stream for one screen-video start. Finish it with
    /// ``finishFrameStream(_:)`` when that consumer stops.
    public func newFrameStream() -> (stream: AsyncStream<LinkVideoFrame>, id: UUID) {
        let id = UUID()
        let (stream, continuation) = AsyncStream.makeStream(
            of: LinkVideoFrame.self,
            bufferingPolicy: .bufferingNewest(1)
        )
        streamLock.lock()
        streams[id] = continuation
        streamLock.unlock()
        return (stream, id)
    }

    public func finishFrameStream(_ id: UUID) {
        streamLock.lock()
        let continuation = streams.removeValue(forKey: id)
        streamLock.unlock()
        continuation?.finish()
    }

    private func finishAllStreams() {
        streamLock.lock()
        let active = Array(streams.values)
        streams.removeAll()
        streamLock.unlock()
        for continuation in active {
            continuation.finish()
        }
    }

    private func activeStreams() -> [AsyncStream<LinkVideoFrame>.Continuation] {
        streamLock.lock()
        defer { streamLock.unlock() }
        return Array(streams.values)
    }

    private static func shutdown(queue: DispatchQueue, state: DecoderState) {
        queue.async {
            state.invalidate()
        }
    }

    public func onFrame(nalUnits: Data, timestampUs: UInt64, keyframe: Bool) {
        let bytes = [UInt8](nalUnits)
        queue.async { [weak self] in
            guard let self else { return }
            self.decode(bytes: bytes, timestampUs: timestampUs, keyframe: keyframe)
        }
    }

    private func decode(bytes: [UInt8], timestampUs: UInt64, keyframe: Bool) {
        guard !state.closed else { return }
        let nalUnits = Self.annexBUnits(bytes)
        guard !nalUnits.isEmpty else { return }

        let sps = nalUnits.first { ($0.first ?? 0) & 0x1f == 7 }
        let pps = nalUnits.first { ($0.first ?? 0) & 0x1f == 8 }
        if let sps, let pps {
            let parameterSets = [Data(sps), Data(pps)]
            if parameterSets != state.parameterSets {
                prepareDecoder(sps: sps, pps: pps, parameterSets: parameterSets)
            }
        }
        guard let format = state.formatDescription, let session = state.session else {
            return
        }

        var avcc = Data()
        for nal in nalUnits {
            let type = (nal.first ?? 0) & 0x1f
            guard type != 7, type != 8, type != 9 else { continue }
            var length = UInt32(nal.count).bigEndian
            withUnsafeBytes(of: &length) { avcc.append(contentsOf: $0) }
            avcc.append(contentsOf: nal)
        }
        guard !avcc.isEmpty else { return }

        var blockBuffer: CMBlockBuffer?
        let blockStatus = CMBlockBufferCreateWithMemoryBlock(
            allocator: kCFAllocatorDefault,
            memoryBlock: nil,
            blockLength: avcc.count,
            blockAllocator: kCFAllocatorDefault,
            customBlockSource: nil,
            offsetToData: 0,
            dataLength: avcc.count,
            flags: 0,
            blockBufferOut: &blockBuffer
        )
        guard blockStatus == kCMBlockBufferNoErr, let blockBuffer else { return }
        let replaceStatus = avcc.withUnsafeBytes { raw -> OSStatus in
            guard let base = raw.baseAddress else { return -1 }
            return CMBlockBufferReplaceDataBytes(
                with: base,
                blockBuffer: blockBuffer,
                offsetIntoDestination: 0,
                dataLength: avcc.count
            )
        }
        guard replaceStatus == kCMBlockBufferNoErr else { return }

        var timing = CMSampleTimingInfo(
            duration: CMTime(value: 1, timescale: 30),
            presentationTimeStamp: CMTime(value: Int64(timestampUs), timescale: 1_000_000),
            decodeTimeStamp: .invalid
        )
        var sampleSize = avcc.count
        var sampleBuffer: CMSampleBuffer?
        let sampleStatus = CMSampleBufferCreateReady(
            allocator: kCFAllocatorDefault,
            dataBuffer: blockBuffer,
            formatDescription: format,
            sampleCount: 1,
            sampleTimingEntryCount: 1,
            sampleTimingArray: &timing,
            sampleSizeEntryCount: 1,
            sampleSizeArray: &sampleSize,
            sampleBufferOut: &sampleBuffer
        )
        guard sampleStatus == noErr, let sampleBuffer else { return }

        let decodeStatus = VTDecompressionSessionDecodeFrame(
            session,
            sampleBuffer: sampleBuffer,
            flags: [],
            infoFlagsOut: nil
        ) { [weak self] status, _, imageBuffer, _, _ in
            guard status == noErr, let imageBuffer else { return }
            self?.deliver(imageBuffer, timestampUs: timestampUs, keyframe: keyframe)
        }
        _ = decodeStatus
    }

    private func prepareDecoder(sps: [UInt8], pps: [UInt8], parameterSets: [Data]) {
        var format: CMVideoFormatDescription?
        let spsData = Data(sps)
        let ppsData = Data(pps)
        let status: OSStatus = spsData.withUnsafeBytes { spsRaw in
            ppsData.withUnsafeBytes { ppsRaw in
                guard let spsBase = spsRaw.bindMemory(to: UInt8.self).baseAddress,
                      let ppsBase = ppsRaw.bindMemory(to: UInt8.self).baseAddress else {
                    return -1
                }
                let pointers: [UnsafePointer<UInt8>] = [spsBase, ppsBase]
                let sizes: [Int] = [spsData.count, ppsData.count]
                return pointers.withUnsafeBufferPointer { pointerBuffer in
                    sizes.withUnsafeBufferPointer { sizeBuffer in
                        guard let pointerBase = pointerBuffer.baseAddress,
                              let sizeBase = sizeBuffer.baseAddress else { return -1 }
                        return CMVideoFormatDescriptionCreateFromH264ParameterSets(
                            allocator: nil,
                            parameterSetCount: pointers.count,
                            parameterSetPointers: pointerBase,
                            parameterSetSizes: sizeBase,
                            nalUnitHeaderLength: 4,
                            formatDescriptionOut: &format
                        )
                    }
                }
            }
        }
        guard status == noErr, let format else { return }

        var session: VTDecompressionSession?
        let attributes: [String: Any] = [
            kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA
        ]
        let sessionStatus = VTDecompressionSessionCreate(
            allocator: kCFAllocatorDefault,
            formatDescription: format,
            decoderSpecification: nil,
            imageBufferAttributes: attributes as CFDictionary,
            outputCallback: nil,
            decompressionSessionOut: &session
        )
        guard sessionStatus == noErr, let session else { return }
        if let old = state.session {
            VTDecompressionSessionInvalidate(old)
        }
        state.parameterSets = parameterSets
        state.formatDescription = format
        state.session = session
    }

    private func deliver(_ pixelBuffer: CVPixelBuffer, timestampUs: UInt64, keyframe: Bool) {
        let frame = LinkVideoFrame(
            pixelBuffer: pixelBuffer,
            timestampUs: timestampUs,
            keyframe: keyframe
        )
        handler?(frame)
        for continuation in activeStreams() {
            continuation.yield(frame)
        }
    }

    private static func annexBUnits(_ data: [UInt8]) -> [[UInt8]] {
        var units: [[UInt8]] = []
        var start: Int?
        var index = 0
        while index + 3 <= data.count {
            if data[index] == 0, data[index + 1] == 0, data[index + 2] == 1 {
                let codeStart = index > 0 && data[index - 1] == 0 ? index - 1 : index
                if let start, codeStart > start {
                    units.append(Array(data[start..<codeStart]))
                }
                start = index + 3
                index += 3
            } else {
                index += 1
            }
        }
        if let start, data.count > start {
            units.append(Array(data[start..<data.count]))
        }
        return units.filter { !$0.isEmpty }
    }
}
