import Foundation
import SevnContracts
import SevnKit
import SwiftUI

@MainActor
public final class LibraryModel: ObservableObject {
    public let session: Session
    public let botID: String
    @Published public var memories: [MemoryRecord] = []
    @Published public var skills: [SkillSummary] = []
    @Published public var errorMessage: String?
    @Published public var lastPinnedID: String?

    public init(session: Session, botID: String) {
        self.session = session
        self.botID = botID
    }

    public func load() async {
        do {
            memories = try await session.loadMemories(botID: botID)
            skills = try await session.loadSkills(botID: botID)
            errorMessage = nil
        } catch {
            errorMessage = String(describing: error)
        }
    }

    public func pin(_ memory: MemoryRecord, tier: String = "pinned") async {
        do {
            let updated = try await session.pinMemory(id: memory.id, tier: tier)
            if let index = memories.firstIndex(where: { $0.id == memory.id }) {
                memories[index] = updated
            } else {
                memories.append(updated)
            }
            lastPinnedID = updated.id
            errorMessage = nil
        } catch {
            errorMessage = String(describing: error)
        }
    }

    public func delete(_ memory: MemoryRecord) async {
        do {
            try await session.deleteMemory(id: memory.id)
            memories.removeAll { $0.id == memory.id }
            errorMessage = nil
        } catch {
            errorMessage = String(describing: error)
        }
    }

    public func toggleSkill(_ skill: SkillSummary) async {
        do {
            _ = try await session.calls.skillsEnable(
                botID: botID,
                name: skill.name,
                on: !skill.enabled
            )
            await load()
        } catch {
            errorMessage = String(describing: error)
        }
    }
}

public struct MemoriesPanel: View {
    public let memories: [MemoryRecord]
    public let onPin: (MemoryRecord) -> Void
    public let onDelete: (MemoryRecord) -> Void

    public init(
        memories: [MemoryRecord],
        onPin: @escaping (MemoryRecord) -> Void,
        onDelete: @escaping (MemoryRecord) -> Void
    ) {
        self.memories = memories
        self.onPin = onPin
        self.onDelete = onDelete
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: SevnBrand.Spacing.sm) {
            Text("Memories")
                .font(.headline)
                .foregroundStyle(SevnBrand.bodyText)
            ForEach(memories, id: \.id) { memory in
                VStack(alignment: .leading, spacing: 4) {
                    Text(memory.text)
                        .foregroundStyle(SevnBrand.bodyText)
                    HStack(spacing: SevnBrand.Spacing.sm) {
                        Text(memory.tier == .pinned ? "Pinned" : "Recall")
                            .font(.caption)
                            .foregroundStyle(SevnBrand.mutedText)
                        if memory.tier == .pinned {
                            Button("Unpin") { onPin(memory) }
                                .accessibilityIdentifier("unpin-\(memory.id)")
                        } else {
                            Button("Pin") { onPin(memory) }
                                .accessibilityIdentifier("pin-\(memory.id)")
                        }
                        Button("Delete") { onDelete(memory) }
                            .accessibilityIdentifier("delete-memory-\(memory.id)")
                    }
                    .font(.caption)
                }
                .padding(SevnBrand.Spacing.sm)
                .background(SevnBrand.surfaceRaised)
                .clipShape(RoundedRectangle(cornerRadius: SevnBrand.Radius.md))
            }
        }
    }
}

public struct SkillsPanel: View {
    public let skills: [SkillSummary]
    public let onToggle: (SkillSummary) -> Void

    public init(skills: [SkillSummary], onToggle: @escaping (SkillSummary) -> Void) {
        self.skills = skills
        self.onToggle = onToggle
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: SevnBrand.Spacing.sm) {
            Text("Skills")
                .font(.headline)
                .foregroundStyle(SevnBrand.bodyText)
            ForEach(skills, id: \.id) { skill in
                HStack {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(skill.name)
                            .foregroundStyle(SevnBrand.bodyText)
                        Text(skill.description)
                            .font(.caption)
                            .foregroundStyle(SevnBrand.mutedText)
                    }
                    Spacer()
                    Toggle(
                        "Enabled",
                        isOn: Binding(
                            get: { skill.enabled },
                            set: { _ in onToggle(skill) }
                        )
                    )
                    .labelsHidden()
                }
            }
        }
    }
}

public struct LibraryView: View {
    @ObservedObject public var model: LibraryModel

    public init(model: LibraryModel) {
        self.model = model
    }

    public var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: SevnBrand.Spacing.lg) {
                MemoriesPanel(
                    memories: model.memories,
                    onPin: { memory in
                        Task {
                            let next = memory.tier == Tier.pinned ? "recall" : "pinned"
                            await model.pin(memory, tier: next)
                        }
                    },
                    onDelete: { memory in Task { await model.delete(memory) } }
                )
                SkillsPanel(
                    skills: model.skills,
                    onToggle: { skill in Task { await model.toggleSkill(skill) } }
                )
                if let error = model.errorMessage {
                    Text(error)
                        .font(.caption)
                        .foregroundStyle(SevnBrand.accent)
                }
            }
            .padding(SevnBrand.Spacing.lg)
        }
        .task { await model.load() }
    }
}

public struct BotDetailsView: View {
    public let bot: BotRecord
    public let onSave: (String, String) async throws -> Void
    @State private var name: String
    @State private var title: String
    @State private var saveError: String?

    public init(bot: BotRecord, onSave: @escaping (String, String) async throws -> Void) {
        self.bot = bot
        self.onSave = onSave
        _name = State(initialValue: bot.name)
        _title = State(initialValue: bot.title)
    }

    public var body: some View {
        Form {
            Section("Profile") {
                TextField("Name", text: $name)
                    .accessibilityIdentifier("bot-name")
                TextField("Title", text: $title)
                    .accessibilityIdentifier("bot-title")
                LabeledContent("Runtime", value: bot.runtime)
                LabeledContent("Model", value: bot.model)
                LabeledContent("Access", value: bot.access.rawValue)
                LabeledContent("Approval policy", value: bot.approval_policy.rawValue)
                Button("Save") {
                    Task {
                        do {
                            try await onSave(name, title)
                            saveError = nil
                        } catch {
                            saveError = String(describing: error)
                        }
                    }
                }
                .accessibilityIdentifier("save-bot-details")
                if let saveError {
                    Text(saveError)
                        .font(.caption)
                        .foregroundStyle(SevnBrand.accent)
                        .accessibilityIdentifier("save-bot-error")
                }
            }
            Section("Sandbox") {
                Text("Host sandbox mode: enforced")
                    .font(.caption)
                    .foregroundStyle(SevnBrand.mutedText)
            }
        }
        .formStyle(.grouped)
    }
}

public struct SettingsView: View {
    @ObservedObject public var session: Session
    public let bot: BotRecord
    @StateObject private var library: LibraryModel
    @StateObject private var secrets: SecretsModel
    @StateObject private var computer: ComputerModel

    public init(
        session: Session,
        bot: BotRecord,
        media: (any ScreenVideoMedia)? = nil
    ) {
        self.session = session
        self.bot = bot
        _library = StateObject(wrappedValue: LibraryModel(session: session, botID: bot.id))
        _secrets = StateObject(wrappedValue: SecretsModel(session: session))
        _computer = StateObject(
            wrappedValue: ComputerModel(session: session, botID: bot.id, media: media)
        )
    }

    var computerBotID: String { computer.botID }

    #if os(iOS)
    private enum Pane: String, CaseIterable, Hashable {
        case details = "Details"
        case library = "Library"
        case secrets = "Secrets"
        case computer = "Computer"
    }

    @State private var pane: Pane = .details

    public var body: some View {
        // Nested TabViews drive SwiftUI's SystemTabView into a layout update loop on iOS, and
        // the system segmented control loops on selection too; plain buttons keep the same
        // panes with stable updates.
        VStack(spacing: 0) {
            HStack(spacing: 0) {
                ForEach(Pane.allCases, id: \.self) { item in
                    Button {
                        pane = item
                    } label: {
                        Text(item.rawValue)
                            .font(.subheadline.weight(pane == item ? .semibold : .regular))
                            .foregroundStyle(pane == item ? SevnBrand.primary : SevnBrand.bodyText)
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 8)
                    }
                    .buttonStyle(.plain)
                    .background(pane == item ? SevnBrand.primary.opacity(0.18) : Color.clear)
                }
            }
            .padding(.horizontal, SevnBrand.Spacing.sm)
            .padding(.vertical, 4)
            Group {
                switch pane {
                case .details:
                    details
                case .library:
                    LibraryView(model: library)
                case .secrets:
                    SecretsSettingsView(model: secrets)
                case .computer:
                    ComputerPanelView(model: computer)
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        }
        .background(SevnBrand.page)
    }

    private var details: some View {
        BotDetailsView(bot: bot) { name, title in
            let updated = try await session.calls.botsUpdate(
                BotsUpdateParams(bot_id: bot.id, name: name, title: title)
            )
            session.upsertBot(updated)
        }
    }
    #else
    public var body: some View {
        TabView {
            BotDetailsView(bot: bot) { name, title in
                let updated = try await session.calls.botsUpdate(
                    BotsUpdateParams(bot_id: bot.id, name: name, title: title)
                )
                session.upsertBot(updated)
            }
            .tabItem { Label("Details", systemImage: "person") }
            LibraryView(model: library)
                .tabItem { Label("Library", systemImage: "books.vertical") }
            SecretsSettingsView(model: secrets)
                .tabItem { Label("Secrets", systemImage: "lock") }
            ComputerPanelView(model: computer)
                .tabItem { Label("Computer", systemImage: "display") }
        }
        .padding(SevnBrand.Spacing.sm)
    }
    #endif
}
