import Foundation
@testable import SevnKit
import UniformTypeIdentifiers
import XCTest

private final class ShareRecorder: @unchecked Sendable {
    private let lock = NSLock()
    var uploads: [(String, String, String, Int)] = []
    var messages: [(String, String)] = []
    var failUpload: Error?

    func recordUpload(bot: String, name: String, mime: String, data: Data) throws -> (id: String, path: String?) {
        lock.lock()
        defer { lock.unlock() }
        if let failUpload { throw failUpload }
        uploads.append((bot, name, mime, data.count))
        return ("att_1", "shared/att_1/\(name)")
    }

    func recordMessage(bot: String, text: String) {
        lock.lock()
        messages.append((bot, text))
        lock.unlock()
    }
}

final class ShareTests: XCTestCase {
    func testShareUploadsAndSends() async throws {
        let recorder = ShareRecorder()
        let service = ShareExtensionService(
            upload: { bot, name, mime, data in
                try recorder.recordUpload(bot: bot, name: name, mime: mime, data: data)
            },
            send: { bot, text in
                recorder.recordMessage(bot: bot, text: text)
            }
        )
        let payload = Data([0x25, 0x50, 0x44, 0x46])
        let submission = try await service.submit(
            .file(name: "report.pdf", mime: "application/pdf", data: payload),
            botID: "bot_1",
            caption: "Here is the report"
        )
        XCTAssertEqual(submission.attachmentID, "att_1")
        XCTAssertEqual(submission.path, "shared/att_1/report.pdf")
        XCTAssertTrue(submission.messageText.contains("Here is the report"))
        XCTAssertTrue(submission.messageText.contains("shared/att_1/report.pdf"))
        XCTAssertEqual(recorder.uploads.count, 1)
        XCTAssertEqual(recorder.uploads.first?.0, "bot_1")
        XCTAssertEqual(recorder.uploads.first?.1, "report.pdf")
        XCTAssertEqual(recorder.uploads.first?.2, "application/pdf")
        XCTAssertEqual(recorder.uploads.first?.3, 4)
        XCTAssertEqual(recorder.messages.count, 1)
        XCTAssertEqual(recorder.messages.first?.0, "bot_1")
        XCTAssertTrue(recorder.messages[0].1.contains("Here is the report"))
        XCTAssertTrue(recorder.messages[0].1.contains("shared/att_1/report.pdf"))

        // Text and URL shares send directly without an upload.
        _ = try await service.submit(.text("hello there"), botID: "bot_1")
        _ = try await service.submit(
            .url(URL(string: "https://example.com/page")!),
            botID: "bot_2"
        )
        XCTAssertEqual(recorder.uploads.count, 1)
        XCTAssertEqual(recorder.messages.count, 3)
        XCTAssertEqual(recorder.messages[1].1, "hello there")
        XCTAssertEqual(recorder.messages[2].0, "bot_2")
        XCTAssertEqual(recorder.messages[2].1, "https://example.com/page")
        // Default file message names the file when there is no caption.
        _ = try await service.submit(
            .file(name: "notes.txt", mime: "text/plain", data: Data("hi".utf8)),
            botID: "bot_1"
        )
        XCTAssertTrue(recorder.messages.last?.1.contains("notes.txt") == true)
        XCTAssertTrue(recorder.messages.last?.1.contains("shared/att_1/notes.txt") == true)
        XCTAssertEqual(recorder.uploads.count, 2)
    }

    func testShareSizeLimit() async throws {
        let recorder = ShareRecorder()
        let service = ShareExtensionService(
            upload: { bot, name, mime, data in
                try recorder.recordUpload(bot: bot, name: name, mime: mime, data: data)
            },
            send: { bot, text in recorder.recordMessage(bot: bot, text: text) }
        )
        XCTAssertEqual(ShareExtensionService.maxFileBytes, 25 * 1024 * 1024)
        let tooBig = Data(count: ShareExtensionService.maxFileBytes + 1)
        do {
            _ = try await service.submit(
                .file(name: "big.bin", mime: "application/octet-stream", data: tooBig),
                botID: "bot_1"
            )
            XCTFail("expected size refusal")
        } catch let error as ShareExtensionError {
            XCTAssertEqual(error, .tooLarge(ShareExtensionService.maxFileBytes + 1))
            XCTAssertTrue(error.localizedDescription.contains("25 MiB"))
        }
        XCTAssertTrue(recorder.uploads.isEmpty)
        XCTAssertTrue(recorder.messages.isEmpty)

        // Untrusted fields are validated before upload or send.
        for bad in [
            ShareItem.file(name: "../evil", mime: "text/plain", data: Data()),
            ShareItem.file(name: "a\u{0}b", mime: "text/plain", data: Data()),
            ShareItem.file(name: "ok.txt", mime: "text/plain\r\nX: y", data: Data()),
            ShareItem.text("   "),
            ShareItem.url(URL(string: "file:///etc/passwd")!),
            ShareItem.url(URL(string: "javascript:alert(1)")!),
        ] {
            do {
                _ = try await service.submit(bad, botID: "bot_1")
                XCTFail("expected refusal for \(bad)")
            } catch is ShareExtensionError {
                // expected
            }
        }
        do {
            _ = try await service.submit(.text("hello"), botID: "  ")
            XCTFail("expected invalid bot")
        } catch let error as ShareExtensionError {
            XCTAssertEqual(error, .invalidField("bot"))
        }
        XCTAssertTrue(recorder.uploads.isEmpty)
        XCTAssertTrue(recorder.messages.isEmpty)
    }
}

private final class RecordingShareTransport: ShareTransport, @unchecked Sendable {
    private let lock = NSLock()
    private var began: [(bot: String, name: String, mime: String, size: Int, opID: String)] = []
    private var appended: [(uploadID: String, count: Int, opID: String)] = []
    private var finished: [(uploadID: String, opID: String)] = []
    private var sent: [(bot: String, text: String, opID: String)] = []
    private var failOnSend = false
    private var failNextFinish = false
    private var uploads: [String: Data] = [:]

    var begins: [(bot: String, name: String, mime: String, size: Int, opID: String)] {
        lock.withLock { began }
    }
    var appends: [(uploadID: String, count: Int, opID: String)] {
        lock.withLock { appended }
    }
    var finishes: [(uploadID: String, opID: String)] {
        lock.withLock { finished }
    }
    var messages: [(bot: String, text: String, opID: String)] {
        lock.withLock { sent }
    }
    func setFailOnSend(_ value: Bool) { lock.withLock { failOnSend = value } }

    func beginUpload(
        botID: String,
        name: String,
        mime: String,
        size: Int,
        opID: String
    ) async throws -> ShareUploadBegin {
        lock.withLock {
            began.append((botID, name, mime, size, opID))
            let id = "upl_\(began.count)"
            uploads[id] = Data()
            return ShareUploadBegin(uploadID: id, chunkSize: 128 * 1024)
        }
    }

    func appendUpload(uploadID: String, data: Data, opID: String) async throws -> Int {
        lock.withLock {
            appended.append((uploadID, data.count, opID))
            uploads[uploadID, default: Data()].append(data)
            return uploads[uploadID]?.count ?? 0
        }
    }

    func finishUpload(uploadID: String, opID: String) async throws -> ShareUploadedFile {
        let shouldFail: Bool = lock.withLock {
            if failNextFinish {
                failNextFinish = false
                return true
            }
            return false
        }
        if shouldFail {
            throw ShareExtensionError.invalidField("finish")
        }
        let name: String = lock.withLock {
            finished.append((uploadID, opID))
            return began.last?.name ?? "upload"
        }
        return ShareUploadedFile(
            attachmentID: "att_finished",
            path: "shared/att_finished/\(name)"
        )
    }

    func sendMessage(botID: String, text: String, opID: String) async throws {
        let shouldFail: Bool = lock.withLock {
            if failOnSend {
                failOnSend = false
                return true
            }
            return false
        }
        if shouldFail {
            throw ShareExtensionError.invalidField("send")
        }
        lock.withLock {
            sent.append((botID, text, opID))
        }
    }
}

final class ShareStreamingTests: XCTestCase {
    func testLargeFileStreamsInChunksAndIncludesWorkspacePath() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-share-test-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let url = directory.appendingPathComponent("photo.heic")
        let bytes = Data((0..<(300 * 1024)).map { UInt8($0 % 251) })
        try bytes.write(to: url)
        let transport = RecordingShareTransport()
        let service = ShareExtensionService(transport: transport)
        let submission = try await service.submit(
            .fileURL(name: "photo.heic", mime: "image/heic", url: url, size: bytes.count),
            botID: "bot_1",
            caption: "Look",
            operationID: "stable-op"
        )
        XCTAssertEqual(submission.attachmentID, "att_finished")
        XCTAssertTrue(submission.messageText.contains("photo.heic"))
        XCTAssertTrue(submission.messageText.contains("shared/att_finished/photo.heic"))
        XCTAssertEqual(transport.begins.first?.size, bytes.count)
        XCTAssertEqual(transport.begins.first?.opID, "stable-op:begin")
        XCTAssertGreaterThanOrEqual(transport.appends.count, 2)
        XCTAssertTrue(transport.appends.allSatisfy { $0.count <= ShareExtensionService.chunkBytes })
        XCTAssertEqual(transport.appends.reduce(0) { $0 + $1.count }, bytes.count)
        XCTAssertEqual(transport.finishes.first?.opID, "stable-op:finish")
        XCTAssertEqual(transport.messages.first?.opID, "stable-op:send")
    }

    func testRetryReusesStableOperationIDs() async throws {
        let transport = RecordingShareTransport()
        let service = ShareExtensionService(transport: transport)
        let item = ShareItem.text("hello")
        _ = try await service.submit(item, botID: "bot_1", operationID: "item-1")
        transport.setFailOnSend(true)
        do {
            _ = try await service.submit(item, botID: "bot_1", operationID: "item-1")
            XCTFail("expected failure")
        } catch {}
        _ = try await service.submit(item, botID: "bot_1", operationID: "item-1")
        XCTAssertEqual(transport.messages.map(\.opID), ["item-1:send", "item-1:send"])
        // Without an explicit operation id, identical retries still derive the same ids.
        let firstTransport = RecordingShareTransport()
        let secondTransport = RecordingShareTransport()
        let payload = ShareItem.file(name: "a.txt", mime: "text/plain", data: Data("abc".utf8))
        _ = try await ShareExtensionService(transport: firstTransport)
            .submit(payload, botID: "bot_1", caption: "cap")
        _ = try await ShareExtensionService(transport: secondTransport)
            .submit(payload, botID: "bot_1", caption: "cap")
        XCTAssertEqual(firstTransport.begins.first?.opID, secondTransport.begins.first?.opID)
        XCTAssertEqual(firstTransport.appends.first?.opID, secondTransport.appends.first?.opID)
        XCTAssertEqual(firstTransport.finishes.first?.opID, secondTransport.finishes.first?.opID)
        XCTAssertEqual(firstTransport.messages.first?.opID, secondTransport.messages.first?.opID)
    }

    func testFileLoaderKeepsNameTypeAndReportsTooLarge() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-share-loader-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let pdf = directory.appendingPathComponent("report.pdf")
        try Data("%PDF-1.4 test".utf8).write(to: pdf)
        let jpg = directory.appendingPathComponent("photo.jpg")
        try Data([0xFF, 0xD8, 0xFF, 0xE0]).write(to: jpg)
        let pdfProvider = NSItemProvider(contentsOf: pdf)!
        pdfProvider.suggestedName = "report.pdf"
        let jpgProvider = NSItemProvider(contentsOf: jpg)!
        jpgProvider.suggestedName = "photo.jpg"
        let temp = ShareItemLoader.temporaryDirectory()
        let before = Set(
            (try? FileManager.default.contentsOfDirectory(atPath: temp.path)) ?? []
        )
        let loaded = await ShareItemLoader.load(providers: [pdfProvider, jpgProvider])
        XCTAssertTrue(loaded.tooLarge.isEmpty)
        XCTAssertEqual(loaded.items.count, 2)
        let loadedNames = Set(
            (try? FileManager.default.contentsOfDirectory(atPath: temp.path)) ?? []
        ).subtracting(before)
        XCTAssertEqual(loadedNames.count, 2, "each file is copied exactly once into temp storage")
        for item in loaded.items {
            guard case .fileURL(let name, let mime, let url, let size) = item else {
                XCTFail("expected fileURL, got \(item)")
                continue
            }
            defer { try? FileManager.default.removeItem(at: url) }
            if name.hasSuffix(".pdf") {
                XCTAssertEqual(mime, "application/pdf")
                XCTAssertEqual(size, Data("%PDF-1.4 test".utf8).count)
            } else {
                XCTAssertEqual(name, "photo.jpg")
                XCTAssertEqual(mime, "image/jpeg")
                XCTAssertNotEqual(name, "image.png")
            }
        }
        let beforeLarge = Set(
            (try? FileManager.default.contentsOfDirectory(atPath: temp.path)) ?? []
        )
        let tooLargeProvider = NSItemProvider(contentsOf: jpg)!
        tooLargeProvider.suggestedName = "photo.jpg"
        let tooLarge = await ShareItemLoader.load(
            providers: [tooLargeProvider],
            maxBytes: 1
        )
        XCTAssertTrue(tooLarge.items.isEmpty)
        XCTAssertEqual(tooLarge.tooLarge, ["photo.jpg"])
        let afterLarge = Set(
            (try? FileManager.default.contentsOfDirectory(atPath: temp.path)) ?? []
        )
        XCTAssertEqual(afterLarge, beforeLarge, "oversized files must not be copied into temp storage")
    }

    func testLoaderUsesSafeTemporaryCopyNamesForLongDisplayNames() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-share-long-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let source = directory.appendingPathComponent("source.pdf")
        try Data("%PDF-1.4 long".utf8).write(to: source)
        let longName = String(repeating: "n", count: 246) + ".pdf"
        let provider = NSItemProvider(contentsOf: source)!
        provider.suggestedName = longName
        let loaded = await ShareItemLoader.load(providers: [provider])
        XCTAssertTrue(loaded.errors.isEmpty)
        XCTAssertEqual(loaded.items.count, 1)
        guard case .fileURL(let name, let mime, let url, let size) = try XCTUnwrap(loaded.items.first) else {
            return XCTFail("expected a copied file URL")
        }
        XCTAssertEqual(name, longName, "the display name is carried separately")
        XCTAssertEqual(mime, "application/pdf")
        XCTAssertEqual(size, Data("%PDF-1.4 long".utf8).count)
        let component = url.lastPathComponent
        let uuid = component.split(separator: ".").first.map(String.init) ?? ""
        XCTAssertNotNil(UUID(uuidString: uuid), "temporary copy must be named by UUID: \(component)")
        XCTAssertTrue(component.hasSuffix(".pdf"))
        XCTAssertLessThanOrEqual(component.utf8.count, 64)
        XCTAssertTrue(FileManager.default.fileExists(atPath: url.path))
        try? FileManager.default.removeItem(at: url)
    }

    func testLoaderReportsCopyFailureInsteadOfDroppingItem() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-share-fail-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let source = directory.appendingPathComponent("source.pdf")
        try Data("%PDF".utf8).write(to: source)
        let provider = NSItemProvider(contentsOf: source)!
        provider.suggestedName = "broken.pdf"
        var operations = ShareItemLoader.liveOperations
        operations.copyItem = { _, _ in throw ShareExtensionError.fileUnavailable("broken.pdf") }
        let loaded = await ShareItemLoader.load(
            providers: [provider],
            maxBytes: ShareExtensionService.maxFileBytes,
            operations: operations
        )
        XCTAssertTrue(loaded.items.isEmpty)
        XCTAssertEqual(loaded.errors.count, 1)
        XCTAssertTrue(loaded.errors[0].contains("broken.pdf"), loaded.errors[0])
    }

    func testFileAndBotLimitsMatchHostAndShortenLongNames() async throws {
        let longName = String(repeating: "a", count: 300) + ".pdf"
        let (shortened, mime) = try ShareExtensionService.validateFile(
            name: longName,
            mime: "application/pdf",
            data: Data("%PDF".utf8)
        )
        XCTAssertEqual(mime, "application/pdf")
        XCTAssertEqual(shortened.count, 160)
        XCTAssertTrue(shortened.hasSuffix(".pdf"))
        XCTAssertTrue(shortened.hasPrefix("aaaa"))
        // A name already at the host limit is kept, while bot ids use the host's 64.
        let atLimit = String(repeating: "b", count: 156) + ".pdf"
        XCTAssertEqual(
            try ShareExtensionService.validateFile(
                name: atLimit,
                mime: "application/pdf",
                data: Data("%PDF".utf8)
            ).0,
            atLimit
        )
        let service = ShareExtensionService(transport: HostReplayShareTransport())
        do {
            _ = try await service.submit(
                .text("hello"),
                botID: String(repeating: "x", count: 65),
                operationID: "op-long-bot"
            )
            XCTFail("a 65 character bot id exceeds the host limit")
        } catch let error as ShareExtensionError {
            XCTAssertEqual(error, .invalidField("bot"))
        }
        XCTAssertNoThrow(
            try ShareExtensionService.validateFile(
                name: String(repeating: "c", count: 160),
                mime: "text/plain",
                size: 1
            )
        )
        // The host also caps a file name at 255 UTF-8 bytes; a multibyte name must be
        // shortened without splitting a character and must keep its extension.
        let emojiName = String(repeating: "😀", count: 100) + ".pdf"
        let (shortEmoji, emojiMime) = try ShareExtensionService.validateFile(
            name: emojiName,
            mime: "application/pdf",
            data: Data("%PDF".utf8)
        )
        XCTAssertEqual(emojiMime, "application/pdf")
        XCTAssertLessThanOrEqual(shortEmoji.utf8.count, 255)
        XCTAssertLessThanOrEqual(shortEmoji.unicodeScalars.count, 160)
        XCTAssertTrue(shortEmoji.hasSuffix(".pdf"))
        XCTAssertFalse(shortEmoji.unicodeScalars.contains("\u{FFFD}"))
        let emojiBase = String(shortEmoji.dropLast(4))
        XCTAssertFalse(emojiBase.isEmpty)
        XCTAssertTrue(emojiBase.unicodeScalars.allSatisfy { $0.value == 0x1F600 })
    }

    func testRetryRecoversAfterHostDroppedUploadWithFreshOperationIDs() async throws {
        let transport = HostReplayShareTransport()
        let service = ShareExtensionService(transport: transport)
        let item = ShareItem.file(name: "photo.jpg", mime: "image/jpeg", data: Data("jpeg".utf8))
        // First submit stores only upload_begin before the append response is lost.
        transport.failNextAppendBeforeStore = true
        do {
            _ = try await service.submit(item, botID: "bot_1", caption: "cap", operationID: "item-1")
            XCTFail("expected the first append to fail")
        } catch {}
        // The host dropped the finished upload (TTL/restart); retrying the same begin op id
        // replays the dead upload id, so the service must start a new upload with fresh op ids.
        transport.dropUploads()
        let submission = try await service.submit(
            item,
            botID: "bot_1",
            caption: "cap",
            operationID: "item-1"
        )
        XCTAssertEqual(submission.attachmentID, "att_1")
        XCTAssertEqual(transport.begins.count, 2)
        XCTAssertEqual(transport.begins.first?.opID, "item-1:begin")
        XCTAssertNotEqual(transport.begins.last?.opID, transport.begins.first?.opID)
        XCTAssertEqual(transport.appends.last?.uploadID, transport.begins.last?.uploadID)
        XCTAssertEqual(transport.messages.count, 1)
        XCTAssertEqual(transport.messages.first?.text.contains("shared/att_1/photo.jpg"), true)
    }

    func testRetryAfterCaptionOrBotChangeHandlesOpMismatch() async throws {
        let transport = HostReplayShareTransport()
        let service = ShareExtensionService(transport: transport)
        let item = ShareItem.file(name: "report.pdf", mime: "application/pdf", data: Data("pdf".utf8))
        transport.failNextSendAfterStore = true
        do {
            _ = try await service.submit(item, botID: "bot_1", caption: "first", operationID: "item-2")
            XCTFail("expected the first send response to be lost")
        } catch {}
        transport.dropUploads()
        // Editing the caption changes the send params for the stored op id.
        let captionRetry = try await service.submit(
            item,
            botID: "bot_1",
            caption: "second",
            operationID: "item-2"
        )
        XCTAssertTrue(captionRetry.messageText.contains("second"))
        XCTAssertTrue(transport.messages.last?.text.contains("second") == true)

        // Changing the bot changes upload_begin params, which must also recover.
        transport.failNextSendBeforeStore = true
        do {
            _ = try await service.submit(item, botID: "bot_1", caption: "cap", operationID: "item-3")
            XCTFail("expected the first send to fail")
        } catch {}
        let botRetry = try await service.submit(
            item,
            botID: "bot_2",
            caption: "cap",
            operationID: "item-3"
        )
        XCTAssertEqual(botRetry.attachmentID, "att_1")
        XCTAssertEqual(transport.messages.last?.bot, "bot_2")
        XCTAssertTrue(transport.begins.contains { $0.bot == "bot_2" })
    }

    func testReplayingFinishedSubmissionDoesNotSendTwice() async throws {
        let transport = HostReplayShareTransport()
        let service = ShareExtensionService(transport: transport)
        let item = ShareItem.file(name: "a.txt", mime: "text/plain", data: Data("abc".utf8))
        let first = try await service.submit(item, botID: "bot_1", caption: "cap", operationID: "item-4")
        let second = try await service.submit(item, botID: "bot_1", caption: "cap", operationID: "item-4")
        XCTAssertEqual(first, second)
        XCTAssertEqual(transport.messages.count, 1, "a completed item must not be sent twice")
    }
}

private final class HostReplayShareTransport: ShareTransport, @unchecked Sendable {
    struct Begin: Equatable {
        let bot: String
        let name: String
        let mime: String
        let size: Int
        let opID: String
        let uploadID: String
    }

    private struct OpRecord {
        let key: String
        let value: Any
    }

    private let lock = NSLock()
    private var ops: [String: OpRecord] = [:]
    private var aliveUploads: Set<String> = []
    private var uploadData: [String: Data] = [:]
    private var nextUpload = 0
    private var beginLog: [Begin] = []
    private var appendLog: [(uploadID: String, opID: String, count: Int)] = []
    private var finishLog: [(uploadID: String, opID: String)] = []
    private var messageLog: [(bot: String, text: String, opID: String)] = []

    var failNextAppendBeforeStore = false
    var failNextSendBeforeStore = false
    var failNextSendAfterStore = false

    var begins: [Begin] { lock.withLock { beginLog } }
    var appends: [(uploadID: String, opID: String, count: Int)] { lock.withLock { appendLog } }
    var messages: [(bot: String, text: String, opID: String)] {
        lock.withLock {
            messageLog.map { (bot: $0.bot, text: $0.text, opID: $0.opID) }
        }
    }

    func dropUploads() {
        lock.withLock {
            aliveUploads.removeAll()
            uploadData.removeAll()
        }
    }

    func beginUpload(
        botID: String,
        name: String,
        mime: String,
        size: Int,
        opID: String
    ) async throws -> ShareUploadBegin {
        let key = "begin|\(botID)|\(name)|\(mime)|\(size)"
        return try lock.withLock {
            if let record = ops[opID] {
                guard record.key == key else {
                    throw ProtocolRPCError(
                        code: "op_mismatch",
                        message: "op_id does not match the original call"
                    )
                }
                return record.value as! ShareUploadBegin
            }
            nextUpload += 1
            let uploadID = "upl_\(nextUpload)"
            let result = ShareUploadBegin(uploadID: uploadID, chunkSize: 128 * 1024)
            ops[opID] = OpRecord(key: key, value: result)
            aliveUploads.insert(uploadID)
            uploadData[uploadID] = Data()
            beginLog.append(
                Begin(
                    bot: botID,
                    name: name,
                    mime: mime,
                    size: size,
                    opID: opID,
                    uploadID: uploadID
                )
            )
            return result
        }
    }

    func appendUpload(uploadID: String, data: Data, opID: String) async throws -> Int {
        let key = "append|\(uploadID)|\(data.base64EncodedString())"
        return try lock.withLock {
            if let record = ops[opID] {
                guard record.key == key else {
                    throw ProtocolRPCError(
                        code: "op_mismatch",
                        message: "op_id does not match the original call"
                    )
                }
                return record.value as! Int
            }
            if failNextAppendBeforeStore {
                failNextAppendBeforeStore = false
                throw ConnectionError.transport("lost response")
            }
            guard aliveUploads.contains(uploadID) else {
                throw ProtocolRPCError(code: "not_found", message: "upload not found: \(uploadID)")
            }
            uploadData[uploadID, default: Data()].append(data)
            let received = uploadData[uploadID]?.count ?? 0
            ops[opID] = OpRecord(key: key, value: received)
            appendLog.append((uploadID, opID, data.count))
            return received
        }
    }

    func finishUpload(uploadID: String, opID: String) async throws -> ShareUploadedFile {
        let key = "finish|\(uploadID)"
        return try lock.withLock {
            if let record = ops[opID] {
                guard record.key == key else {
                    throw ProtocolRPCError(
                        code: "op_mismatch",
                        message: "op_id does not match the original call"
                    )
                }
                return record.value as! ShareUploadedFile
            }
            guard aliveUploads.contains(uploadID) else {
                throw ProtocolRPCError(code: "not_found", message: "upload not found: \(uploadID)")
            }
            aliveUploads.remove(uploadID)
            let name = beginLog.last?.name ?? "file"
            let result = ShareUploadedFile(
                attachmentID: "att_1",
                path: "shared/att_1/\(name)"
            )
            ops[opID] = OpRecord(key: key, value: result)
            finishLog.append((uploadID, opID))
            return result
        }
    }

    func sendMessage(botID: String, text: String, opID: String) async throws {
        let key = "send|\(botID)|\(text)"
        enum SendAction {
            case failBefore
            case failAfter
            case success
        }
        let action: SendAction = try lock.withLock {
            if let record = ops[opID] {
                guard record.key == key else {
                    throw ProtocolRPCError(
                        code: "op_mismatch",
                        message: "op_id does not match the original call"
                    )
                }
                return .success
            }
            if failNextSendBeforeStore {
                failNextSendBeforeStore = false
                return .failBefore
            }
            ops[opID] = OpRecord(key: key, value: true)
            messageLog.append((botID, text, opID))
            if failNextSendAfterStore {
                failNextSendAfterStore = false
                return .failAfter
            }
            return .success
        }
        switch action {
        case .failBefore, .failAfter:
            throw ConnectionError.transport("lost response")
        case .success:
            return
        }
    }
}
