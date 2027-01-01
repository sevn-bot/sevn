import Foundation
import SevnContracts

public enum ShareExtensionError: Error, Equatable, Sendable, LocalizedError {
    case empty
    case tooLarge(Int)
    case invalidField(String)
    case invalidURL

    public var errorDescription: String? {
        switch self {
        case .empty: return "there is nothing to share"
        case .tooLarge(let size): return "the shared file is \(size) bytes; the limit is 25 MiB"
        case .invalidField(let field): return "invalid shared \(field)"
        case .invalidURL: return "invalid shared URL"
        }
    }
}

public enum ShareItem: Equatable, Sendable {
    case text(String)
    case url(URL)
    case file(name: String, mime: String, data: Data)
}

public struct ShareSubmission: Equatable, Sendable {
    public let attachmentID: String?
    public let path: String?
    public let messageText: String

    public init(attachmentID: String?, path: String?, messageText: String) {
        self.attachmentID = attachmentID
        self.path = path
        self.messageText = messageText
    }
}

/// Share extension contract (plan 0090 D6): accept text, URLs or files ≤ 25 MB, upload via
/// `files` then send via `messages.send`.
public final class ShareExtensionService: @unchecked Sendable {
    public static let maxFileBytes = 25 * 1024 * 1024

    public typealias Upload = @Sendable (String, String, String, Data) async throws -> (id: String, path: String?)
    public typealias Send = @Sendable (String, String) async throws -> Void

    private let upload: Upload
    private let send: Send

    public init(upload: @escaping Upload, send: @escaping Send) {
        self.upload = upload
        self.send = send
    }

    public static func validateFile(name: String, mime: String, data: Data) throws -> (String, String) {
        let trimmedName = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedName.isEmpty, trimmedName.count <= 255,
              !trimmedName.contains("/"), !trimmedName.contains("\\"),
              !trimmedName.contains("\0"),
              !trimmedName.unicodeScalars.contains(where: { $0.value < 0x20 }) else {
            throw ShareExtensionError.invalidField("file name")
        }
        let trimmedMime = mime.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedMime.isEmpty, trimmedMime.count <= 120,
              trimmedMime.contains("/"),
              !trimmedMime.unicodeScalars.contains(where: { $0.value < 0x20 }) else {
            throw ShareExtensionError.invalidField("mime type")
        }
        guard data.count <= maxFileBytes else {
            throw ShareExtensionError.tooLarge(data.count)
        }
        return (trimmedName, trimmedMime)
    }

    private static func cleanCaption(_ caption: String?) throws -> String? {
        guard let caption else { return nil }
        let trimmed = caption.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.contains("\0"), trimmed.count <= 4000 else {
            throw ShareExtensionError.invalidField("caption")
        }
        return trimmed.isEmpty ? nil : trimmed
    }

    private static func cleanBotID(_ botID: String) throws -> String {
        let trimmed = botID.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, trimmed.count <= 128,
              !trimmed.unicodeScalars.contains(where: { $0.value < 0x20 }) else {
            throw ShareExtensionError.invalidField("bot")
        }
        return trimmed
    }

    @discardableResult
    public func submit(
        _ item: ShareItem,
        botID: String,
        caption: String? = nil
    ) async throws -> ShareSubmission {
        let bot = try Self.cleanBotID(botID)
        let cleanedCaption = try Self.cleanCaption(caption)
        switch item {
        case .text(let raw):
            let text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !text.isEmpty, text.count <= 10_000,
                  !text.contains("\0") else {
                throw ShareExtensionError.empty
            }
            let message = [cleanedCaption, text].compactMap { $0 }.joined(separator: "\n\n")
            try await send(bot, message)
            return ShareSubmission(attachmentID: nil, path: nil, messageText: message)
        case .url(let url):
            guard let scheme = url.scheme?.lowercased(),
                  scheme == "http" || scheme == "https",
                  let host = url.host, !host.isEmpty,
                  url.absoluteString.count <= 4096 else {
                throw ShareExtensionError.invalidURL
            }
            let message = [cleanedCaption, url.absoluteString]
                .compactMap { $0 }
                .joined(separator: "\n\n")
            try await send(bot, message)
            return ShareSubmission(attachmentID: nil, path: nil, messageText: message)
        case .file(let name, let mime, let data):
            let (cleanName, cleanMime) = try Self.validateFile(
                name: name,
                mime: mime,
                data: data
            )
            let uploaded = try await upload(bot, cleanName, cleanMime, data)
            guard !uploaded.id.isEmpty else {
                throw ShareExtensionError.invalidField("upload response")
            }
            let message = cleanedCaption ?? "Shared file: \(cleanName)"
            try await send(bot, message)
            return ShareSubmission(
                attachmentID: uploaded.id,
                path: uploaded.path,
                messageText: message
            )
        }
    }
}

/// The app's protocol transport for the share extension (`files.upload` then `messages.send`).
public struct ConnectionShareTransport: Sendable {
    public let connection: any Connection

    public init(connection: any Connection) {
        self.connection = connection
    }

    public func makeService() -> ShareExtensionService {
        let connection = self.connection
        return ShareExtensionService(
            upload: { botID, name, mime, data in
                let params = FilesUploadParams(
                    bot_id: botID,
                    data: data.base64EncodedString(),
                    mime: mime,
                    name: name
                )
                let encoded = try JSONValue.encode(params)
                let result = try await connection.request(
                    method: "files.upload",
                    params: encoded.objectValue ?? [:],
                    opId: nil
                )
                let response = try JSONValue.object(result).decode(as: FilesUploadResult.self)
                return (response.attachment_id, response.path)
            },
            send: { botID, text in
                _ = try await connection.request(
                    method: "messages.send",
                    params: ["bot_id": .string(botID), "text": .string(text)],
                    opId: nil
                )
            }
        )
    }
}
