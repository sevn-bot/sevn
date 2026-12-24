import A2UICore
import A2UISwiftUI
import Combine
import Foundation
import OrderedJSON
import SevnContracts
import SevnKit
import SwiftUI

public struct GenUIAction: Equatable, Sendable {
    public let surfaceID: String
    public let action: String
    public let data: JSONObject

    public init(surfaceID: String, action: String, data: JSONObject) {
        self.surfaceID = surfaceID
        self.action = action
        self.data = data
    }
}

public struct GenUITableSnapshot: Equatable, Sendable {
    public let id: String
    public let rows: Int

    public init(id: String, rows: Int) {
        self.id = id
        self.rows = rows
    }
}

public struct GenUISnapshot: Equatable, Sendable {
    public let hierarchy: String
    public let surfaceIDs: [String]
    public let unsupported: [String]
    public let dataModel: JSONObject
    public let tables: [GenUITableSnapshot]
    public let errors: [String]
}

/// D7: A2UI v0.9 SwiftUI engine with the sevn catalog and dotted-name rewriting.
@MainActor
public final class GenUIEngine: ObservableObject, ActionHandling {
    public let catalog: Catalog<ComponentImplementation>
    private let context: GenUICatalogContext
    private var processor: MessageProcessor

    @Published public private(set) var surfaceModels: [SurfaceViewModel] = []
    @Published public private(set) var unsupported: [String] = []
    @Published public private(set) var logLines: [String] = []
    @Published public private(set) var errors: [String] = []
    public private(set) var actions: [GenUIAction] = []

    public typealias SecretSubmitHandler = @MainActor (String, String, String, String?) async throws -> Void
    public typealias SecretMaintainHandler = @MainActor (String, String, String?, String?) async throws -> String?

    public enum SecretMaintainOutcome: Equatable, Sendable {
        case done
        case rotated(requestID: String)
        case failed
    }

    public var onAction: ((GenUIAction) -> Void)?
    public var onSecret: SecretSubmitHandler?
    public var onSecretMaintain: SecretMaintainHandler?

    private static let surfaceCatalogID = "https://sevn.bot/a2ui/catalog.json"

    public init() {
        let context = GenUICatalogContext()
        let catalog = SevnCatalog.make(context: context)
        self.context = context
        self.catalog = catalog
        self.processor = MessageProcessor(catalog: catalog, actionHandler: nil)
        context.engine = self
        self.processor = MessageProcessor(catalog: catalog, actionHandler: self)
    }

    public func reset() {
        unsupported = []
        logLines = []
        errors = []
        actions = []
        surfaceModels = []
        context.surfaceID = ""
        processor = MessageProcessor(catalog: catalog, actionHandler: self)
    }

    /// Load a full sequence of surface messages, replacing any previous surface state.
    public func load(messages: [JSONObject]) {
        reset()
        apply(messages: messages)
    }

    /// Apply an incremental message sequence on the same processor (view identity kept).
    public func apply(messages: [JSONObject]) {
        guard !messages.isEmpty else { return }
        do {
            let orderedMessages = try messages.map { try Self.ordered($0) }
            let payload = OrderedJSON.JSONValue.array(orderedMessages)
            let rewritten = rewrite(payload)
            try processor.processMessages(rewritten)
        } catch {
            errors.append(String(describing: error))
        }
        refreshSurfaces()
    }

    /// Load the host's `ui.surface` snapshot format: an array of A2UI message objects.
    public func load(rawMessages: [JSONObject]) {
        load(messages: rawMessages)
    }

    /// Process one `SevnContracts.JSONValue` surface state (from the session projection).
    public func load(state: [JSONObject]) {
        load(messages: state)
    }

    private func refreshSurfaces() {
        surfaceModels = processor.surfaceGroupModel.surfacesMap.values.sorted {
            $0.surfaceID < $1.surfaceID
        }
        if context.surfaceID.isEmpty || !surfaceModels.contains(where: { $0.surfaceID == context.surfaceID }),
           let first = surfaceModels.first {
            context.surfaceID = first.surfaceID
        }
    }

    // MARK: - Dotted-name rewriting

    private func rewrite(_ payload: OrderedJSON.JSONValue) -> OrderedJSON.JSONValue {
        guard case .array(let messages) = payload else { return payload }
        let rewritten: [OrderedJSON.JSONValue] = messages.map { message in
            guard case .object(var object) = message,
                  case .object(var update) = object["updateComponents"],
                  case .array(let components) = update["components"] else {
                return message
            }
            var kept: [OrderedJSON.JSONValue] = []
            for component in components {
                guard case .object(var componentObject) = component else {
                    kept.append(component)
                    continue
                }
                let name = componentObject["component"]?.string ?? ""
                if let alias = SevnNames.aliases[name] {
                    componentObject["component"] = .string(alias)
                    kept.append(.object(componentObject))
                } else if name.contains(".") {
                    if !unsupported.contains(name) {
                        unsupported.append(name)
                    }
                } else {
                    kept.append(component)
                }
            }
            update["components"] = .array(kept)
            object["updateComponents"] = .object(update)
            return .object(object)
        }
        return .array(rewritten)
    }

    // MARK: - Actions

    public func emit(
        surfaceID: String,
        action: String,
        data: JSONObject,
        redact: Bool = false
    ) {
        let action = GenUIAction(surfaceID: surfaceID, action: action, data: data)
        actions.append(action)
        if redact {
            logLines.append("\(action.action) «redacted»")
        } else {
            logLines.append("\(action.action) \(JSONValue.object(data).canonicalString)")
        }
        onAction?(action)
    }

    /// Submits the value only through `secret.submit` (wired by the surface host) and
    /// reports success. It never emits a `ui.action` and never stores or logs the value.
    @discardableResult
    public func submitSecret(
        surfaceID: String,
        name: String,
        value: String,
        requestID: String?
    ) async -> Bool {
        let request = requestID ?? surfaceID
        guard let handler = onSecret else {
            errors.append("Could not save this secret. Enter it again to retry.")
            return false
        }
        do {
            try await handler(request, name, value, surfaceID)
            logLines.append("secret.submit «redacted»")
            return true
        } catch {
            logLines.append("secret.submit failed «redacted»")
            errors.append("Could not save this secret. Enter it again to retry.")
            return false
        }
    }

    /// Replace / Remove use `secrets.rotate` and `secrets.remove`, not a UI action.
    /// A rotate returns the new request id so the replacement value is submitted after it.
    @discardableResult
    public func maintainSecret(
        action: String,
        name: String,
        scope: String?,
        ownerID: String?
    ) async -> SecretMaintainOutcome {
        guard let handler = onSecretMaintain else {
            errors.append("Could not update this secret.")
            return .failed
        }
        do {
            let requestID = try await handler(action, name, scope, ownerID)
            if action == "rotate" {
                guard let requestID, !requestID.isEmpty else {
                    errors.append("Could not update this secret.")
                    return .failed
                }
                logLines.append("secrets.\(action) \(name)")
                return .rotated(requestID: requestID)
            }
            logLines.append("secrets.\(action) \(name)")
            return .done
        } catch {
            errors.append("Could not update this secret.")
            return .failed
        }
    }

    nonisolated public func handle(action: ResolvedAction, from surfaceID: String) {
        MainActor.assumeIsolated {
            switch action.identity {
            case .event(let name, let context, _):
                var data: JSONObject = [:]
                for (key, value) in context ?? [:] {
                    data[key] = Self.hostValue(value)
                }
                emit(surfaceID: surfaceID, action: name, data: data)
            case .function(let call, let args):
                var data: JSONObject = [:]
                for (key, value) in args ?? [:] {
                    data[key] = Self.hostValue(value)
                }
                emit(surfaceID: surfaceID, action: call, data: data)
            }
        }
    }

    nonisolated public func handle(error: RendererError, from _: String) {
        let message = String(describing: error)
        MainActor.assumeIsolated {
            errors.append(message)
        }
    }

    // MARK: - Table rows

    public func tableRows(node: Node) -> [[String]] {
        guard let surface = surfaceModels.first(where: { model in
            model.componentsModel.get(node.id) != nil || model.surfaceID == context.surfaceID
        }) else {
            return []
        }
        let rows = Self.rows(node: node, surface: surface)
        return rows.map { row in
            guard case .object(let object) = row else {
                return Self.strings(row)
            }
            return object.values.flatMap { Self.strings($0) }
        }
    }

    private static func rows(node: Node, surface: SurfaceViewModel) -> [OrderedJSON.JSONValue] {
        if let binding = node.dataBinding(for: "rows") as DataBinding<OrderedJSON.JSONValue>?,
           let values = binding.value?.array {
            return values
        }
        if let path = surface.componentsModel.get(node.id)?.properties["rows"]?["path"]?.string,
           let values = surface.dataModel.get(path)?.array {
            return values
        }
        return []
    }

    // MARK: - Testable snapshot

    public func snapshot() -> GenUISnapshot {
        var lines: [String] = []
        var tables: [GenUITableSnapshot] = []
        for surface in surfaceModels {
            if let root = surface.rootNode {
                walk(root, surfaceID: surface.surfaceID, into: &lines, tables: &tables)
            }
        }
        lines.append(contentsOf: unsupported.map { "Unsupported: \($0)" })
        lines.append(contentsOf: errors)
        return GenUISnapshot(
            hierarchy: lines.joined(separator: "\n"),
            surfaceIDs: surfaceModels.map(\.surfaceID),
            unsupported: unsupported,
            dataModel: currentDataModel(),
            tables: tables,
            errors: errors
        )
    }

    public func currentDataModel() -> JSONObject {
        guard let surface = surfaceModels.first else { return [:] }
        var dataModel: JSONObject = [:]
        let raw = surface.dataModel.data
        if case .object = raw {
            dataModel = Self.hostObject(raw) ?? [:]
        }
        return dataModel
    }

    private func walk(
        _ node: Node,
        surfaceID: String,
        into lines: inout [String],
        tables: inout [GenUITableSnapshot]
    ) {
        switch node.type {
        case "Text":
            append(node.string(for: "text"), to: &lines)
        case "Button":
            if let child = node.children(for: "child").first ?? node.allChildNodes.first {
                append(child.string(for: "text"), to: &lines)
            } else {
                append(node.string(for: "label"), to: &lines)
            }
        case SevnNames.secret:
            lines.append("SecureField")
            append(node.string(for: "label"), to: &lines)
            append(node.string(for: "help"), to: &lines)
            append(node.string(for: "link"), to: &lines)
            lines.append("Stored securely, never shown to your bot")
            lines.append("Save securely")
        case SevnNames.approval:
            append(node.string(for: "title"), to: &lines)
            lines.append("Approve")
            lines.append("Deny")
        case SevnNames.assist:
            append(node.string(for: "prompt"), to: &lines)
            if surfaceID.hasPrefix("browser-assist-") {
                lines.append("Done")
            } else {
                lines.append("Open Computer panel")
            }
        case SevnNames.signIn:
            lines.append("Sign in to \(node.string(for: "runtime") ?? "")")
            append(node.string(for: "code"), to: &lines)
        case SevnNames.file:
            append(node.string(for: "name"), to: &lines)
        case SevnNames.botPicker:
            append(node.string(for: "label"), to: &lines)
        case SevnNames.chart:
            append(node.string(for: "title"), to: &lines)
        case SevnNames.table:
            lines.append("Table")
            let rows = tableRows(node: node)
            tables.append(GenUITableSnapshot(id: node.id, rows: rows.count))
            for row in rows {
                for cell in row {
                    append(cell, to: &lines)
                }
            }
        case "TextField":
            lines.append("TextField")
            append(node.string(for: "label"), to: &lines)
        case "ChoicePicker", "Select":
            lines.append("ChoicePicker")
            append(node.string(for: "label"), to: &lines)
        case "DateTimeInput":
            lines.append("DateTimeInput")
            append(node.string(for: "label"), to: &lines)
        default:
            break
        }
        var children = node.children(for: "children")
        if children.isEmpty, let child = node.child(for: "child") {
            children = [child]
        }
        if children.isEmpty {
            children = node.allChildNodes
        }
        for child in children {
            walk(child, surfaceID: surfaceID, into: &lines, tables: &tables)
        }
    }

    private func append(_ text: String?, to lines: inout [String]) {
        guard let text, !text.isEmpty else { return }
        lines.append(text)
    }

    // MARK: - JSON conversion between host contracts and A2UI

    private static func ordered(_ object: JSONObject) throws -> OrderedJSON.JSONValue {
        let data = try JSONEncoder().encode(object)
        return try JSONDecoder().decode(OrderedJSON.JSONValue.self, from: data)
    }

    private static func hostValue(_ value: OrderedJSON.JSONValue) -> SevnContracts.JSONValue {
        if let data = try? JSONEncoder().encode(value),
           let decoded = try? JSONDecoder().decode(SevnContracts.JSONValue.self, from: data) {
            return decoded
        }
        return .null
    }

    private static func hostObject(_ value: OrderedJSON.JSONValue) -> JSONObject? {
        if let data = try? JSONEncoder().encode(value),
           let decoded = try? JSONDecoder().decode(JSONObject.self, from: data) {
            return decoded
        }
        return nil
    }

    private static func strings(_ value: OrderedJSON.JSONValue) -> [String] {
        switch value {
        case .string(let text): return [text]
        case .integer(let number): return [String(number)]
        case .number(let number):
            if let exact = Int(exactly: number) { return [String(exact)] }
            return [String(number)]
        case .array(let items): return items.flatMap { strings($0) }
        case .object(let object): return object.values.flatMap { strings($0) }
        case .boolean, .null: return []
        }
    }
}
