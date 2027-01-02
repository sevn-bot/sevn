import CryptoKit
import Foundation
import SevnContracts
import UniformTypeIdentifiers

public enum ShareExtensionError: Error, Equatable, Sendable, LocalizedError {
    case empty
    case tooLarge(Int)
    case invalidField(String)
    case invalidURL
    case fileUnavailable(String)

    public var errorDescription: String? {
        switch self {
        case .empty: return "there is nothing to share"
        case .tooLarge(let size): return "the shared file is \(size) bytes; the limit is 25 MiB"
        case .invalidField(let field): return "invalid shared \(field)"
        case .invalidURL: return "invalid shared URL"
        case .fileUnavailable(let name): return "the shared file \(name) is no longer available"
        }
    }
}

public enum ShareItem: Equatable, Sendable {
    case text(String)
    case url(URL)
    case file(name: String, mime: String, data: Data)
    case fileURL(name: String, mime: String, url: URL, size: Int)

    public var displayName: String {
        switch self {
        case .text(let value): return "Text: \(value.prefix(80))"
        case .url(let url): return "Link: \(url.absoluteString.prefix(80))"
        case .file(let name, _, let data): return "\(name) (\(data.count) bytes)"
        case .fileURL(let name, _, _, let size): return "\(name) (\(size) bytes)"
        }
    }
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

public struct ShareUploadBegin: Equatable, Sendable {
    public let uploadID: String
    public let chunkSize: Int

    public init(uploadID: String, chunkSize: Int) {
        self.uploadID = uploadID
        self.chunkSize = chunkSize
    }
}

public struct ShareUploadedFile: Equatable, Sendable {
    public let attachmentID: String
    public let path: String

    public init(attachmentID: String, path: String) {
        self.attachmentID = attachmentID
        self.path = path
    }
}

/// Transport seam for the share extension so retries can be tested with stable op ids.
public protocol ShareTransport: Sendable {
    func beginUpload(
        botID: String,
        name: String,
        mime: String,
        size: Int,
        opID: String
    ) async throws -> ShareUploadBegin
    func appendUpload(uploadID: String, data: Data, opID: String) async throws -> Int
    func finishUpload(
        uploadID: String,
        opID: String
    ) async throws -> ShareUploadedFile
    func sendMessage(botID: String, text: String, opID: String) async throws
}

/// Share extension contract (plan 0090 D6): accept text, URLs or files ≤ 25 MB, stream
/// files in chunks through `files.upload_begin/append/finish`, then send via `messages.send`.
public final class ShareExtensionService: @unchecked Sendable {
    public static let maxFileBytes = 25 * 1024 * 1024
    public static let chunkBytes = 512 * 1024
    /// Limits enforced by the host contract for `files.upload_begin`.
    public static let maxFileNameCharacters = 160
    public static let maxFileNameBytes = 255
    public static let maxBotIDCharacters = 64

    public typealias Upload = @Sendable (String, String, String, Data) async throws -> (id: String, path: String?)
    public typealias Send = @Sendable (String, String) async throws -> Void

    private let transport: (any ShareTransport)?
    private let legacyUpload: Upload?
    private let legacySend: Send?

    public init(transport: any ShareTransport) {
        self.transport = transport
        self.legacyUpload = nil
        self.legacySend = nil
    }

    public init(upload: @escaping Upload, send: @escaping Send) {
        self.transport = nil
        self.legacyUpload = upload
        self.legacySend = send
    }

    public static func validateFile(name: String, mime: String, data: Data) throws -> (String, String) {
        try validateFile(name: name, mime: mime, size: data.count)
    }

    public static func validateFile(name: String, mime: String, size: Int) throws -> (String, String) {
        let trimmedName = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedName.isEmpty,
              !trimmedName.contains("/"), !trimmedName.contains("\\"),
              !trimmedName.contains("\0"),
              !trimmedName.unicodeScalars.contains(where: { $0.value < 0x20 }) else {
            throw ShareExtensionError.invalidField("file name")
        }
        let cleanedName = shortenedFileName(trimmedName)
        let trimmedMime = mime.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedMime.isEmpty, trimmedMime.count <= 120,
              trimmedMime.contains("/"),
              !trimmedMime.unicodeScalars.contains(where: { $0.value < 0x20 }) else {
            throw ShareExtensionError.invalidField("mime type")
        }
        guard size <= maxFileBytes else {
            throw ShareExtensionError.tooLarge(size)
        }
        return (cleanedName, trimmedMime)
    }

    /// Keep the host's 160-character and 255-byte file name limits by trimming the base
    /// name while preserving the extension and never splitting a Unicode scalar.
    static func shortenedFileName(_ name: String) -> String {
        let scalars = Array(name.unicodeScalars)
        guard scalars.count > maxFileNameCharacters || name.utf8.count > maxFileNameBytes else {
            return name
        }
        let ext = (name as NSString).pathExtension
        let suffix = ext.isEmpty ? "" : ".\(ext)"
        let suffixScalars = Array(suffix.unicodeScalars)
        let suffixBytes = suffix.utf8.count
        if !suffixScalars.isEmpty,
           suffixScalars.count < maxFileNameCharacters,
           suffixBytes < maxFileNameBytes {
            let baseScalars = Array((name as NSString).deletingPathExtension.unicodeScalars)
            let prefix = fittedPrefix(
                baseScalars,
                maxScalars: maxFileNameCharacters - suffixScalars.count,
                maxBytes: maxFileNameBytes - suffixBytes
            )
            return prefix + suffix
        }
        return fittedPrefix(
            scalars,
            maxScalars: maxFileNameCharacters,
            maxBytes: maxFileNameBytes
        )
    }

    private static func fittedPrefix(
        _ scalars: [Unicode.Scalar],
        maxScalars: Int,
        maxBytes: Int
    ) -> String {
        var result = String.UnicodeScalarView()
        var bytes = 0
        var count = 0
        for scalar in scalars {
            let width = scalar.utf8.count
            guard count + 1 <= maxScalars, bytes + width <= maxBytes else { break }
            result.append(scalar)
            bytes += width
            count += 1
        }
        return String(result)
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
        guard !trimmed.isEmpty, trimmed.unicodeScalars.count <= maxBotIDCharacters,
              !trimmed.unicodeScalars.contains(where: { $0.value < 0x20 }) else {
            throw ShareExtensionError.invalidField("bot")
        }
        return trimmed
    }

    private static func opErrorCode(_ error: Error) -> String? {
        (error as? ProtocolRPCError)?.code
    }

    public static func fileMessage(name: String, path: String, caption: String?) -> String {
        let location = "Shared file: \(name)\nPath: \(path)"
        if let caption, !caption.isEmpty {
            return "\(caption)\n\n\(location)"
        }
        return location
    }

    @discardableResult
    public func submit(
        _ item: ShareItem,
        botID: String,
        caption: String? = nil,
        operationID: String? = nil
    ) async throws -> ShareSubmission {
        let bot = try Self.cleanBotID(botID)
        let cleanedCaption = try Self.cleanCaption(caption)
        let opBase = operationID ?? Self.defaultOperationID(item, botID: bot, caption: cleanedCaption)
        switch item {
        case .text(let raw):
            let text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !text.isEmpty, text.count <= 10_000, !text.contains("\0") else {
                throw ShareExtensionError.empty
            }
            let message = [cleanedCaption, text].compactMap { $0 }.joined(separator: "\n\n")
            try await sendWithRetry(botID: bot, text: message, opBase: "\(opBase):send")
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
            try await sendWithRetry(botID: bot, text: message, opBase: "\(opBase):send")
            return ShareSubmission(attachmentID: nil, path: nil, messageText: message)
        case .file(let name, let mime, let data):
            let (cleanName, cleanMime) = try Self.validateFile(name: name, mime: mime, data: data)
            let uploaded: (id: String, path: String?)
            if transport != nil {
                let result = try await streamUpload(
                    botID: bot,
                    name: cleanName,
                    mime: cleanMime,
                    size: data.count,
                    opBase: opBase
                ) { offset, count in
                    let end = min(data.count, offset + count)
                    return data.subdata(in: offset..<end)
                }
                uploaded = (result.attachmentID, result.path)
            } else if let legacyUpload {
                uploaded = try await legacyUpload(bot, cleanName, cleanMime, data)
            } else {
                throw ShareExtensionError.fileUnavailable(cleanName)
            }
            return try await finishSubmission(
                bot: bot,
                name: cleanName,
                caption: cleanedCaption,
                uploaded: uploaded,
                opBase: opBase
            )
        case .fileURL(let name, let mime, let url, let declaredSize):
            let values = try url.resourceValues(forKeys: [.fileSizeKey])
            let size = values.fileSize ?? declaredSize
            let (cleanName, cleanMime) = try Self.validateFile(name: name, mime: mime, size: size)
            guard let transport else {
                throw ShareExtensionError.fileUnavailable(cleanName)
            }
            let result = try await streamUpload(
                botID: bot,
                name: cleanName,
                mime: cleanMime,
                size: size,
                opBase: opBase,
                readChunk: { offset, count in
                    let handle = try FileHandle(forReadingFrom: url)
                    defer { try? handle.close() }
                    try handle.seek(toOffset: UInt64(offset))
                    return try handle.read(upToCount: count) ?? Data()
                }
            )
            _ = transport
            return try await finishSubmission(
                bot: bot,
                name: cleanName,
                caption: cleanedCaption,
                uploaded: (result.attachmentID, result.path),
                opBase: opBase
            )
        }
    }

    private func finishSubmission(
        bot: String,
        name: String,
        caption: String?,
        uploaded: (id: String, path: String?),
        opBase: String
    ) async throws -> ShareSubmission {
        guard !uploaded.id.isEmpty else {
            throw ShareExtensionError.invalidField("upload response")
        }
        let path = uploaded.path ?? name
        let message = Self.fileMessage(name: name, path: path, caption: caption)
        try await sendWithRetry(botID: bot, text: message, opBase: "\(opBase):send")
        return ShareSubmission(
            attachmentID: uploaded.id,
            path: path,
            messageText: message
        )
    }

    private enum UploadSourceError: Error {
        case sizeMismatch
    }

    private func streamUpload(
        botID: String,
        name: String,
        mime: String,
        size: Int,
        opBase: String,
        readChunk: (Int, Int) throws -> Data
    ) async throws -> ShareUploadedFile {
        guard let transport else {
            throw ShareExtensionError.fileUnavailable(name)
        }
        var attempt = 0
        while true {
            let attemptBase = attempt == 0 ? opBase : "\(opBase):r\(attempt)"
            do {
                let begun = try await transport.beginUpload(
                    botID: botID,
                    name: name,
                    mime: mime,
                    size: size,
                    opID: "\(attemptBase):begin"
                )
                let chunkSize = min(Self.chunkBytes, max(1, begun.chunkSize))
                var offset = 0
                while offset < size {
                    let chunk = try readChunk(offset, min(chunkSize, size - offset))
                    guard !chunk.isEmpty else {
                        throw UploadSourceError.sizeMismatch
                    }
                    _ = try await transport.appendUpload(
                        uploadID: begun.uploadID,
                        data: chunk,
                        opID: "\(attemptBase):append:\(offset)"
                    )
                    offset += chunk.count
                }
                let finished = try await transport.finishUpload(
                    uploadID: begun.uploadID,
                    opID: "\(attemptBase):finish"
                )
                guard !finished.attachmentID.isEmpty, !finished.path.isEmpty else {
                    throw ShareExtensionError.invalidField("upload response")
                }
                return finished
            } catch {
                let code = Self.opErrorCode(error)
                // A stored begin replay can point at an upload the host has dropped; a
                // changed bot or file params can mismatch. Start a fresh item operation.
                if (code == "not_found" || code == "op_mismatch") && attempt < 2 {
                    attempt += 1
                    continue
                }
                throw error
            }
        }
    }

    private func sendWithRetry(botID: String, text: String, opBase: String) async throws {
        var attempt = 0
        while true {
            let opID = attempt == 0 ? opBase : "\(opBase):r\(attempt)"
            do {
                try await send(botID: botID, text: text, opID: opID)
                return
            } catch {
                if Self.opErrorCode(error) == "op_mismatch" && attempt < 2 {
                    attempt += 1
                    continue
                }
                throw error
            }
        }
    }

    private func send(botID: String, text: String, opID: String) async throws {
        if let transport {
            try await transport.sendMessage(botID: botID, text: text, opID: opID)
        } else if let legacySend {
            try await legacySend(botID, text)
        } else {
            throw ShareExtensionError.empty
        }
    }

    private static func defaultOperationID(
        _ item: ShareItem,
        botID: String,
        caption: String?
    ) -> String {
        var hasher = SHA256()
        hasher.update(data: Data("\(botID)\u{0}\(caption ?? "")\u{0}".utf8))
        switch item {
        case .text(let value):
            hasher.update(data: Data("text\u{0}\(value)".utf8))
        case .url(let url):
            hasher.update(data: Data("url\u{0}\(url.absoluteString)".utf8))
        case .file(let name, let mime, let data):
            hasher.update(data: Data("file\u{0}\(name)\u{0}\(mime)\u{0}".utf8))
            hasher.update(data: data)
        case .fileURL(let name, let mime, let url, let size):
            hasher.update(data: Data("file\u{0}\(name)\u{0}\(mime)\u{0}\(size)\u{0}".utf8))
            if let handle = try? FileHandle(forReadingFrom: url) {
                defer { try? handle.close() }
                while let block = try? handle.read(upToCount: 64 * 1024), !block.isEmpty {
                    hasher.update(data: block)
                }
            }
        }
        let digest = hasher.finalize()
        return digest.prefix(16).map { String(format: "%02x", $0) }.joined()
    }
}

/// The app's protocol transport for the share extension (`files.upload_*` then `messages.send`).
public struct ConnectionShareTransport: ShareTransport, Sendable {
    public let connection: any Connection

    public init(connection: any Connection) {
        self.connection = connection
    }

    public func makeService() -> ShareExtensionService {
        ShareExtensionService(transport: self)
    }

    public func beginUpload(
        botID: String,
        name: String,
        mime: String,
        size: Int,
        opID: String
    ) async throws -> ShareUploadBegin {
        let params = FilesUploadBeginParams(
            bot_id: botID,
            mime: mime,
            name: name,
            op_id: opID,
            size: size
        )
        let encoded = try JSONValue.encode(params)
        let result = try await connection.request(
            method: "files.upload_begin",
            params: encoded.objectValue ?? [:],
            opId: opID
        )
        let response = try JSONValue.object(result).decode(as: FilesUploadBeginResult.self)
        return ShareUploadBegin(
            uploadID: response.upload_id,
            chunkSize: response.chunk_size
        )
    }

    public func appendUpload(uploadID: String, data: Data, opID: String) async throws -> Int {
        let params = FilesUploadAppendParams(
            data: data.base64EncodedString(),
            op_id: opID,
            upload_id: uploadID
        )
        let encoded = try JSONValue.encode(params)
        let result = try await connection.request(
            method: "files.upload_append",
            params: encoded.objectValue ?? [:],
            opId: opID
        )
        let response = try JSONValue.object(result).decode(as: FilesUploadAppendResult.self)
        return response.received
    }

    public func finishUpload(uploadID: String, opID: String) async throws -> ShareUploadedFile {
        let params = FilesUploadFinishParams(op_id: opID, upload_id: uploadID)
        let encoded = try JSONValue.encode(params)
        let result = try await connection.request(
            method: "files.upload_finish",
            params: encoded.objectValue ?? [:],
            opId: opID
        )
        let response = try JSONValue.object(result).decode(as: FilesUploadResult.self)
        return ShareUploadedFile(attachmentID: response.attachment_id, path: response.path)
    }

    public func sendMessage(botID: String, text: String, opID: String) async throws {
        _ = try await connection.request(
            method: "messages.send",
            params: ["bot_id": .string(botID), "text": .string(text)],
            opId: opID
        )
    }
}

public struct ShareLoadedItems: Equatable, Sendable {
    public var items: [ShareItem]
    public var tooLarge: [String]
    public var errors: [String]

    public init(items: [ShareItem], tooLarge: [String], errors: [String] = []) {
        self.items = items
        self.tooLarge = tooLarge
        self.errors = errors
    }
}

private final class ResumeOnce<Value>: @unchecked Sendable {
    private let lock = NSLock()
    private var used = false
    func claim() -> Bool {
        lock.withLock {
            if used { return false }
            used = true
            return true
        }
    }
}

/// Loads share-sheet providers without reading a large file into memory. Files become
/// `ShareItem.fileURL` pointing at a private extension-owned temporary copy.
@MainActor
public enum ShareItemLoader {
    nonisolated struct FileOperations: Sendable {
        var createDirectory: @Sendable (URL) throws -> Void
        var copyItem: @Sendable (URL, URL) throws -> Void
        var writeData: @Sendable (Data, URL) throws -> Void
        var removeItem: @Sendable (URL) throws -> Void
    }

    nonisolated static let liveOperations = FileOperations(
        createDirectory: { url in
            try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        },
        copyItem: { source, destination in
            try FileManager.default.copyItem(at: source, to: destination)
        },
        writeData: { data, url in
            try data.write(to: url, options: .atomic)
        },
        removeItem: { url in
            try FileManager.default.removeItem(at: url)
        }
    )

    public static func load(
        providers: [NSItemProvider],
        maxBytes: Int = ShareExtensionService.maxFileBytes
    ) async -> ShareLoadedItems {
        await load(providers: providers, maxBytes: maxBytes, operations: liveOperations)
    }

    static func load(
        providers: [NSItemProvider],
        maxBytes: Int,
        operations: FileOperations
    ) async -> ShareLoadedItems {
        var result = ShareLoadedItems(items: [], tooLarge: [], errors: [])
        for provider in providers {
            let loaded = await load(provider: provider, maxBytes: maxBytes, operations: operations)
            if let item = loaded.item {
                result.items.append(item)
            }
            if let name = loaded.tooLarge {
                result.tooLarge.append(name)
            }
            if let error = loaded.error {
                result.errors.append(error)
            }
        }
        return result
    }

    private struct SingleResult: Sendable {
        var item: ShareItem?
        var tooLarge: String?
        var error: String?

        init(item: ShareItem? = nil, tooLarge: String? = nil, error: String? = nil) {
            self.item = item
            self.tooLarge = tooLarge
            self.error = error
        }
    }

    private static func load(
        provider: NSItemProvider,
        maxBytes: Int,
        operations: FileOperations
    ) async -> SingleResult {
        let types = provider.registeredTypeIdentifiers
        if provider.hasItemConformingToTypeIdentifier(UTType.fileURL.identifier),
           let url = await loadURL(provider, type: UTType.fileURL.identifier) {
            let fileType = UTType(filenameExtension: url.pathExtension)
            return await fileItem(
                source: url,
                provider: provider,
                type: fileType,
                maxBytes: maxBytes,
                preferredName: url.lastPathComponent,
                operations: operations
            )
        }
        if provider.hasItemConformingToTypeIdentifier(UTType.url.identifier),
           let url = await loadURL(provider, type: UTType.url.identifier) {
            if url.isFileURL {
                return await fileItem(
                    source: url,
                    provider: provider,
                    type: UTType(filenameExtension: url.pathExtension),
                    maxBytes: maxBytes,
                    preferredName: url.lastPathComponent,
                    operations: operations
                )
            }
            return SingleResult(item: .url(url))
        }
        if provider.hasItemConformingToTypeIdentifier(UTType.plainText.identifier),
           let text = await loadText(provider, type: UTType.plainText.identifier) {
            return SingleResult(item: .text(text))
        }
        let typeID = types.first { identifier in
            guard let type = UTType(identifier) else { return false }
            return type.conforms(to: .item)
        } ?? types.first
        guard let typeID else {
            return SingleResult(error: "This item could not be loaded")
        }
        let type = UTType(typeID)
        if let representation = await loadFileRepresentation(
            provider,
            typeIdentifier: typeID,
            type: type,
            maxBytes: maxBytes,
            operations: operations
        ) {
            if let tooLarge = representation.tooLarge {
                return SingleResult(tooLarge: tooLarge)
            }
            if let error = representation.error {
                return SingleResult(error: error)
            }
            guard let url = representation.url else {
                return SingleResult(error: "\(representation.name): could not load the shared file")
            }
            return await fileItem(
                source: url,
                provider: provider,
                type: type,
                maxBytes: maxBytes,
                preferredName: representation.name,
                alreadyCopied: true,
                operations: operations
            )
        }
        if let data = await loadData(provider, type: typeID) {
            let name = fileName(provider: provider, type: type, fallbackURL: nil)
            if data.count > maxBytes {
                return SingleResult(tooLarge: name)
            }
            return copyToTemporaryFile(
                data: data,
                name: name,
                mime: mimeType(type),
                maxBytes: maxBytes,
                operations: operations
            )
        }
        let name = fileName(provider: provider, type: type, fallbackURL: nil)
        return SingleResult(error: "\(name): could not load the shared file")
    }

    private static func fileItem(
        source: URL,
        provider: NSItemProvider,
        type: UTType?,
        maxBytes: Int,
        preferredName: String? = nil,
        alreadyCopied: Bool = false,
        operations: FileOperations
    ) async -> SingleResult {
        let name = fileName(
            provider: provider,
            type: type,
            fallbackURL: source,
            preferredName: preferredName
        )
        if alreadyCopied {
            let size = fileSize(of: source) ?? 0
            if size > maxBytes {
                try? operations.removeItem(source)
                return SingleResult(tooLarge: name)
            }
            let mime = mimeType(type ?? UTType(filenameExtension: source.pathExtension))
            return SingleResult(
                item: .fileURL(name: name, mime: mime, url: source, size: size)
            )
        }
        let scoped = source.startAccessingSecurityScopedResource()
        defer { if scoped { source.stopAccessingSecurityScopedResource() } }
        let size = fileSize(of: source) ?? 0
        if size > maxBytes {
            return SingleResult(tooLarge: name)
        }
        do {
            let directory = temporaryDirectory()
            try operations.createDirectory(directory)
            let destination = temporaryCopyURL(for: name, in: directory)
            if FileManager.default.fileExists(atPath: destination.path) {
                try? operations.removeItem(destination)
            }
            try operations.copyItem(source, destination)
            let copiedSize = fileSize(of: destination) ?? size
            if copiedSize > maxBytes {
                try? operations.removeItem(destination)
                return SingleResult(tooLarge: name)
            }
            let mime = mimeType(type ?? UTType(filenameExtension: source.pathExtension))
            return SingleResult(
                item: .fileURL(name: name, mime: mime, url: destination, size: copiedSize)
            )
        } catch {
            return SingleResult(error: "\(name): could not copy the shared file")
        }
    }

    nonisolated private static func temporaryCopyURL(for name: String, in directory: URL) -> URL {
        let ext = (name as NSString).pathExtension
        let safeExt = !ext.isEmpty
            && ext.utf8.count <= 16
            && ext.unicodeScalars.allSatisfy { scalar in
                scalar.isASCII
                    && (CharacterSet.alphanumerics.contains(scalar) || scalar == "_" || scalar == "-")
            }
            ? ".\(ext)"
            : ""
        return directory.appendingPathComponent(UUID().uuidString.lowercased() + safeExt)
    }

    nonisolated private static func fileSize(of url: URL) -> Int? {
        if let size = try? url.resourceValues(forKeys: [.fileSizeKey]).fileSize {
            return size
        }
        guard let attributes = try? FileManager.default.attributesOfItem(atPath: url.path) else {
            return nil
        }
        return (attributes[.size] as? NSNumber)?.intValue
    }

    private static func copyToTemporaryFile(
        data: Data,
        name: String,
        mime: String,
        maxBytes: Int,
        operations: FileOperations
    ) -> SingleResult {
        guard data.count <= maxBytes else {
            return SingleResult(tooLarge: name)
        }
        do {
            let directory = temporaryDirectory()
            try operations.createDirectory(directory)
            let destination = temporaryCopyURL(for: name, in: directory)
            try operations.writeData(data, destination)
            return SingleResult(
                item: .fileURL(name: name, mime: mime, url: destination, size: data.count)
            )
        } catch {
            return SingleResult(error: "\(name): could not copy the shared file")
        }
    }

    nonisolated public static func temporaryDirectory() -> URL {
        FileManager.default.temporaryDirectory
            .appendingPathComponent("sevn-share", isDirectory: true)
    }

    nonisolated private static func fileName(
        provider: NSItemProvider,
        type: UTType?,
        fallbackURL: URL?,
        preferredName: String? = nil
    ) -> String {
        var candidate = provider.suggestedName?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        if candidate.isEmpty {
            candidate = preferredName?
                .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        }
        if candidate.isEmpty {
            candidate = fallbackURL?.lastPathComponent ?? ""
        }
        if candidate.isEmpty || candidate == "file" {
            candidate = "shared-file"
        }
        let ext = type?.preferredFilenameExtension
        if let ext, !ext.isEmpty,
           URL(fileURLWithPath: candidate).pathExtension.isEmpty {
            candidate += ".\(ext)"
        }
        return candidate
    }

    private static func mimeType(_ type: UTType?) -> String {
        type?.preferredMIMEType ?? "application/octet-stream"
    }

    private static func loadURL(_ provider: NSItemProvider, type: String) async -> URL? {
        await withCheckedContinuation { continuation in
            provider.loadItem(forTypeIdentifier: type, options: nil) { item, _ in
                if let url = item as? URL {
                    continuation.resume(returning: url)
                } else if let url = item as? NSURL {
                    continuation.resume(returning: url as URL)
                } else {
                    continuation.resume(returning: nil)
                }
            }
        }
    }

    private static func loadText(_ provider: NSItemProvider, type: String) async -> String? {
        await withCheckedContinuation { continuation in
            provider.loadItem(forTypeIdentifier: type, options: nil) { item, _ in
                continuation.resume(returning: item as? String)
            }
        }
    }

    private static func loadData(_ provider: NSItemProvider, type: String) async -> Data? {
        await withCheckedContinuation { continuation in
            provider.loadDataRepresentation(forTypeIdentifier: type) { data, _ in
                continuation.resume(returning: data)
            }
        }
    }

    private struct Representation: Sendable {
        let url: URL?
        let name: String
        let tooLarge: String?
        let error: String?

        init(url: URL?, name: String, tooLarge: String? = nil, error: String? = nil) {
            self.url = url
            self.name = name
            self.tooLarge = tooLarge
            self.error = error
        }
    }

    private static func loadFileRepresentation(
        _ provider: NSItemProvider,
        typeIdentifier: String,
        type: UTType?,
        maxBytes: Int,
        operations: FileOperations
    ) async -> Representation? {
        await withCheckedContinuation { continuation in
            let once = ResumeOnce<Representation?>()
            provider.loadFileRepresentation(forTypeIdentifier: typeIdentifier) { url, _ in
                guard once.claim() else { return }
                guard let url else {
                    continuation.resume(returning: nil)
                    return
                }
                let original = url.lastPathComponent.isEmpty ? "item" : url.lastPathComponent
                let name = fileName(
                    provider: provider,
                    type: type,
                    fallbackURL: url,
                    preferredName: original
                )
                let size = fileSize(of: url) ?? Int.max
                if size > maxBytes {
                    continuation.resume(
                        returning: Representation(url: nil, name: original, tooLarge: name)
                    )
                    return
                }
                do {
                    let directory = temporaryDirectory()
                    try operations.createDirectory(directory)
                    let destination = temporaryCopyURL(for: name, in: directory)
                    try operations.copyItem(url, destination)
                    continuation.resume(
                        returning: Representation(url: destination, name: original)
                    )
                } catch {
                    continuation.resume(
                        returning: Representation(
                            url: nil,
                            name: original,
                            error: "\(original): could not copy the shared file"
                        )
                    )
                }
            }
        }
    }
}
