import A2UICore
import A2UISwiftUI
import BasicCatalogSwiftUI
import Foundation
import JSONSchema
import OrderedJSON
import SevnContracts
import SevnKit
import SwiftUI

enum SevnNames {
    static let secret = "sevn_SecretField"
    static let approval = "sevn_ApprovalCard"
    static let assist = "sevn_AssistCard"
    static let signIn = "sevn_SignInCard"
    static let file = "sevn_FileCard"
    static let botPicker = "sevn_BotPicker"
    static let chart = "sevn_Chart"
    static let table = "Table"

    static let aliases: [String: String] = [
        "sevn.SecretField": secret,
        "sevn.ApprovalCard": approval,
        "sevn.AssistCard": assist,
        "sevn.SignInCard": signIn,
        "sevn.FileCard": file,
        "sevn.BotPicker": botPicker,
        "sevn.Chart": chart,
    ]

    static let known: Set<String> = [
        "Text", "Image", "Icon", "Video", "AudioPlayer", "Row", "Column", "List", "Card",
        "Tabs", "Modal", "Divider", "Button", "TextField", "CheckBox", "ChoicePicker",
        "Slider", "DateTimeInput", table, secret, approval, assist, signIn, file, botPicker,
        chart,
    ]
}

private struct SevnSurfaceIDKey: EnvironmentKey {
    static let defaultValue = ""
}

extension EnvironmentValues {
    var sevnSurfaceID: String {
        get { self[SevnSurfaceIDKey.self] }
        set { self[SevnSurfaceIDKey.self] = newValue }
    }
}

@MainActor
public final class GenUICatalogContext {
    weak var engine: GenUIEngine?
    var surfaceID: String = ""
}

public enum SevnCatalog {
    @MainActor
    public static func make(context: GenUICatalogContext) -> Catalog<ComponentImplementation> {
        let base = BasicCatalogImplementation.makeCatalog(version: .v09)
        return Catalog(
            id: base.id,
            protocolVersion: .v09,
            components: Array(base.components.values) + customComponents(context: context),
            functions: Array(base.functions.values),
            themeSchema: base.themeSchema
        )
    }

    @MainActor
    private static func customComponents(
        context: GenUICatalogContext
    ) -> [ComponentImplementation] {
        [
            ComponentImplementation(name: SevnNames.secret, schema: objectSchema()) { node in
                SevnSecretFieldView(node: node, context: context)
            },
            ComponentImplementation(name: SevnNames.approval, schema: objectSchema()) { node in
                SevnApprovalCardView(node: node, context: context)
            },
            ComponentImplementation(name: SevnNames.assist, schema: objectSchema()) { node in
                SevnAssistCardView(node: node, context: context)
            },
            ComponentImplementation(name: SevnNames.signIn, schema: objectSchema()) { node in
                SevnSignInCardView(node: node, context: context)
            },
            ComponentImplementation(name: SevnNames.file, schema: objectSchema()) { node in
                SevnFileCardView(node: node)
            },
            ComponentImplementation(name: SevnNames.botPicker, schema: objectSchema()) { node in
                SevnBotPickerView(node: node, context: context)
            },
            ComponentImplementation(name: SevnNames.chart, schema: objectSchema()) { node in
                SevnChartView(node: node)
            },
            ComponentImplementation(name: SevnNames.table, schema: tableSchema()) { node in
                SevnTableView(node: node, context: context)
            },
        ]
    }

    private static func objectSchema() -> Schema {
        schema("{\"type\":\"object\",\"additionalProperties\":true}")
    }

    private static func tableSchema() -> Schema {
        schema(
            """
            {
              "type": "object",
              "additionalProperties": true,
              "properties": {
                "rows": { "$ref": "#/$defs/DynamicValue" }
              },
              "$defs": {
                "DynamicValue": { "type": "object", "additionalProperties": true }
              }
            }
            """
        )
    }

    private static func schema(_ source: String) -> Schema {
        do {
            return try Schema(instance: source)
        } catch {
            fatalError("sevn catalog schema failed: \(error)")
        }
    }
}

struct SevnSecretFieldView: View {
    let node: Node
    let context: GenUICatalogContext
    @Environment(\.sevnSurfaceID) private var environmentSurfaceID
    @State private var saved = false
    @State private var removed = false
    @State private var replacing = false
    @State private var rotationRequestID: String?

    private var surfaceID: String {
        environmentSurfaceID.isEmpty ? context.surfaceID : environmentSurfaceID
    }

    var body: some View {
        if removed {
            Text("Secret removed")
                .foregroundStyle(SevnBrand.bodyText)
        } else {
            SecretFieldCardView(
                name: node.string(for: "name") ?? "",
                label: node.string(for: "label") ?? "",
                help: node.string(for: "help"),
                link: node.string(for: "link"),
                kind: node.string(for: "kind") ?? "api_key",
                isSaved: !replacing && (saved || node.string(for: "status") == "saved"),
                onSubmit: { value in
                    let name = node.string(for: "name") ?? ""
                    let requestID = rotationRequestID
                        ?? node.string(for: "requestId")
                        ?? node.string(for: "request_id")
                    let ok = await context.engine?.submitSecret(
                        surfaceID: surfaceID,
                        name: name,
                        value: value,
                        requestID: requestID
                    ) ?? false
                    if ok {
                        saved = true
                        replacing = false
                        rotationRequestID = nil
                    }
                    return ok
                },
                onReplace: {
                    let name = node.string(for: "name") ?? ""
                    Task { @MainActor in
                        let outcome = await context.engine?.maintainSecret(
                            action: "rotate",
                            name: name,
                            scope: node.string(for: "scope"),
                            ownerID: node.string(for: "ownerId") ?? node.string(for: "owner_id")
                        ) ?? .failed
                        if case .rotated(let requestID) = outcome {
                            rotationRequestID = requestID
                            replacing = true
                            saved = false
                        }
                    }
                },
                onRemove: {
                    let name = node.string(for: "name") ?? ""
                    Task { @MainActor in
                        let outcome = await context.engine?.maintainSecret(
                            action: "remove",
                            name: name,
                            scope: node.string(for: "scope"),
                            ownerID: node.string(for: "ownerId") ?? node.string(for: "owner_id")
                        ) ?? .failed
                        if outcome == .done { removed = true }
                    }
                },
                onCancel: replacing ? {
                    replacing = false
                    rotationRequestID = nil
                } : nil
            )
        }
    }
}

struct SevnApprovalCardView: View {
    let node: Node
    let context: GenUICatalogContext
    @Environment(\.sevnSurfaceID) private var environmentSurfaceID
    @State private var edits: [String: String] = [:]

    private var surfaceID: String {
        environmentSurfaceID.isEmpty ? context.surfaceID : environmentSurfaceID
    }

    var body: some View {
        VStack(alignment: .leading, spacing: SevnBrand.Spacing.sm) {
            if let title = node.string(for: "title"), !title.isEmpty {
                Text(title)
                    .font(.headline)
                    .foregroundStyle(SevnBrand.bodyText)
            }
            if let profile {
                profileField("Name", key: "name", original: profile.name)
                profileField("Title", key: "title", original: profile.title)
                profileField("Scope", key: "scope", original: profile.scope)
                profileField("Runtime", key: "runtime", original: profile.runtime)
                profileField("Model", key: "model", original: profile.model)
                profileField(
                    "Skills",
                    key: "skills",
                    original: profile.skills?.joined(separator: ", ")
                )
            }
            HStack(spacing: SevnBrand.Spacing.sm) {
                Button("Approve") {
                    let data = profile.map(approveData) ?? [:]
                    context.engine?.emit(
                        surfaceID: surfaceID,
                        action: "approve",
                        data: data
                    )
                }
                Button("Deny") {
                    context.engine?.emit(surfaceID: surfaceID, action: "deny", data: [:])
                }
            }
        }
        .padding(SevnBrand.Spacing.md)
        .background(SevnBrand.surfaceRaised)
        .clipShape(RoundedRectangle(cornerRadius: SevnBrand.Radius.lg))
    }

    private func profileField(
        _ label: String,
        key: String,
        original: String?
    ) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(label)
                .font(.caption)
                .foregroundStyle(SevnBrand.mutedText)
            TextField(label, text: Binding(
                get: { edits[key] ?? original ?? "" },
                set: { edits[key] = $0 }
            ))
            .textFieldStyle(.roundedBorder)
            .accessibilityIdentifier("approval-\(key)")
        }
    }

    private func approveData(_ profile: ReviewProfile) -> JSONObject {
        var data: JSONObject = [:]
        func put(_ key: String, _ original: String?) {
            if let edited = edits[key] {
                data[key] = .string(edited)
            } else if let original {
                data[key] = .string(original)
            }
        }
        put("name", profile.name)
        put("title", profile.title)
        put("scope", profile.scope)
        put("runtime", profile.runtime)
        put("model", profile.model)
        if let edited = edits["skills"] {
            let skills = edited
                .split(separator: ",", omittingEmptySubsequences: false)
                .map { String($0).trimmingCharacters(in: .whitespacesAndNewlines) }
                .filter { !$0.isEmpty }
            data["skills"] = .array(skills.map { .string($0) })
        } else if let skills = profile.skills {
            data["skills"] = .array(skills.map { .string($0) })
        }
        return data
    }

    private var profile: ReviewProfile? {
        guard let raw = node.properties["profile"] as? OrderedJSON.JSONValue,
              case .object(let object) = raw else {
            return nil
        }
        let skills: [String]? = {
            guard let field = object["skills"] else { return nil }
            if case .array(let items) = field {
                return items.compactMap { $0.string }
            }
            return nil
        }()
        return ReviewProfile(
            name: object["name"]?.string,
            title: object["title"]?.string,
            scope: object["scope"]?.string,
            runtime: object["runtime"]?.string,
            model: object["model"]?.string,
            skills: skills
        )
    }

    private struct ReviewProfile {
        let name: String?
        let title: String?
        let scope: String?
        let runtime: String?
        let model: String?
        let skills: [String]?
    }
}

struct SevnAssistCardView: View {
    let node: Node
    let context: GenUICatalogContext
    @Environment(\.sevnSurfaceID) private var environmentSurfaceID

    private var surfaceID: String {
        environmentSurfaceID.isEmpty ? context.surfaceID : environmentSurfaceID
    }

    var body: some View {
        VStack(alignment: .leading, spacing: SevnBrand.Spacing.sm) {
            Text(node.string(for: "prompt") ?? "")
                .foregroundStyle(SevnBrand.bodyText)
            if let assistID {
                Button("Done") {
                    context.engine?.emit(
                        surfaceID: surfaceID,
                        action: "browser.assist.done",
                        data: ["assist_id": .string(assistID)]
                    )
                }
                .accessibilityIdentifier("assist-done-\(assistID)")
            } else {
                Button("Open Computer panel") {
                    context.engine?.emit(
                        surfaceID: surfaceID,
                        action: "open_computer",
                        data: [:]
                    )
                }
            }
        }
        .padding(SevnBrand.Spacing.md)
        .background(SevnBrand.surfaceRaised)
        .clipShape(RoundedRectangle(cornerRadius: SevnBrand.Radius.lg))
    }

    private var assistID: String? {
        let prefix = "browser-assist-"
        guard surfaceID.hasPrefix(prefix) else { return nil }
        let id = String(surfaceID.dropFirst(prefix.count))
        return id.isEmpty ? nil : id
    }
}

struct SevnSignInCardView: View {
    let node: Node
    let context: GenUICatalogContext

    var body: some View {
        SignInCardView(
            runtime: node.string(for: "runtime") ?? "",
            url: node.string(for: "url"),
            code: node.string(for: "code"),
            status: node.string(for: "status") ?? "pending"
        )
    }
}

struct SevnFileCardView: View {
    let node: Node

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(node.string(for: "name") ?? "File")
                .foregroundStyle(SevnBrand.bodyText)
            if let mime = node.string(for: "mimeType") {
                Text(mime)
                    .font(.caption)
                    .foregroundStyle(SevnBrand.mutedText)
            }
        }
        .padding(SevnBrand.Spacing.sm)
        .background(SevnBrand.surfaceRaised)
        .clipShape(RoundedRectangle(cornerRadius: SevnBrand.Radius.md))
    }
}

struct SevnBotPickerView: View {
    let node: Node
    let context: GenUICatalogContext
    @Environment(\.sevnSurfaceID) private var environmentSurfaceID
    @State private var selection: String = ""

    private var surfaceID: String {
        environmentSurfaceID.isEmpty ? context.surfaceID : environmentSurfaceID
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(node.string(for: "label") ?? "Select a bot")
                .foregroundStyle(SevnBrand.bodyText)
            Picker("Bot", selection: $selection) {
                Text("Select a bot").tag("")
                ForEach(bots, id: \.id) { bot in
                    Text(bot.name).tag(bot.id)
                }
            }
            .onChange(of: selection) { _, next in
                guard !next.isEmpty else { return }
                context.engine?.emit(
                    surfaceID: surfaceID,
                    action: "select_bot",
                    data: ["bot_id": .string(next)]
                )
            }
        }
        .padding(SevnBrand.Spacing.md)
        .background(SevnBrand.surfaceRaised)
        .clipShape(RoundedRectangle(cornerRadius: SevnBrand.Radius.lg))
    }

    private var bots: [(id: String, name: String)] {
        guard let raw = node.properties["bots"] as? OrderedJSON.JSONValue,
              case .array(let items) = raw else {
            return []
        }
        return items.compactMap { item in
            guard case .object(let object) = item,
                  let id = object["id"]?.string,
                  let name = object["name"]?.string else {
                return nil
            }
            return (id, name)
        }
    }
}

struct SevnChartView: View {
    let node: Node

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            if let title = node.string(for: "title"), !title.isEmpty {
                Text(title).font(.headline)
            }
            ForEach(points, id: \.label) { point in
                HStack {
                    Text(point.label)
                        .font(.caption)
                    Spacer()
                    Text(String(format: "%.1f", point.value))
                        .font(.caption.monospacedDigit())
                }
            }
        }
        .padding(SevnBrand.Spacing.sm)
        .background(SevnBrand.surfaceRaised)
        .clipShape(RoundedRectangle(cornerRadius: SevnBrand.Radius.md))
    }

    private var points: [(label: String, value: Double)] {
        guard let raw = node.properties["points"] as? OrderedJSON.JSONValue,
              case .array(let items) = raw else {
            return []
        }
        return items.compactMap { item in
            guard case .object(let object) = item,
                  let label = object["label"]?.string,
                  let value = object["value"]?.numeric else {
                return nil
            }
            return (label, value)
        }
    }
}

struct SevnTableView: View {
    let node: Node
    let context: GenUICatalogContext

    var body: some View {
        let rows = context.engine?.tableRows(node: node) ?? []
        VStack(alignment: .leading, spacing: 4) {
            ForEach(Array(rows.enumerated()), id: \.offset) { _, row in
                HStack(spacing: 12) {
                    ForEach(Array(row.enumerated()), id: \.offset) { _, cell in
                        Text(cell)
                            .foregroundStyle(SevnBrand.bodyText)
                    }
                }
            }
        }
        .padding(SevnBrand.Spacing.sm)
        .background(SevnBrand.surfaceRaised)
        .clipShape(RoundedRectangle(cornerRadius: SevnBrand.Radius.md))
    }
}
