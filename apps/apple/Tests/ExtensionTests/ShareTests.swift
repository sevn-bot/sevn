import Foundation
import SevnKit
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
        try redGate("W4")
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
        XCTAssertEqual(submission.messageText, "Here is the report")
        XCTAssertEqual(recorder.uploads.count, 1)
        XCTAssertEqual(recorder.uploads.first?.0, "bot_1")
        XCTAssertEqual(recorder.uploads.first?.1, "report.pdf")
        XCTAssertEqual(recorder.uploads.first?.2, "application/pdf")
        XCTAssertEqual(recorder.uploads.first?.3, 4)
        XCTAssertEqual(recorder.messages.count, 1)
        XCTAssertEqual(recorder.messages.first?.0, "bot_1")
        XCTAssertEqual(recorder.messages.first?.1, "Here is the report")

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
        XCTAssertEqual(recorder.messages.last?.1, "Shared file: notes.txt")
        XCTAssertEqual(recorder.uploads.count, 2)
    }

    func testShareSizeLimit() async throws {
        try redGate("W4")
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
