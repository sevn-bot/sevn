import Combine
import Foundation
import SevnUI
import SwiftUI

public struct HotKeyConfig: Equatable, Sendable, Codable {
    public var key: String
    public var command: Bool
    public var option: Bool
    public var shift: Bool
    public var control: Bool

    public static let defaultsKey = "bot.sevn.app.quickPromptHotKey"
    public static let supportedKeys = [
        "0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "S", "P", "K",
    ]

    /// D8: default global hotkey ⌥⌘7.
    public static let quickPrompt = HotKeyConfig(
        key: "7",
        command: true,
        option: true,
        shift: false,
        control: false
    )

    /// Fallback shortcuts tried in order when a shortcut is already registered.
    public static let quickPromptFallbacks: [HotKeyConfig] = [
        .quickPrompt,
        HotKeyConfig(key: "8", command: true, option: true, shift: false, control: false),
        HotKeyConfig(key: "9", command: true, option: true, shift: false, control: false),
    ]

    public init(key: String, command: Bool, option: Bool, shift: Bool, control: Bool) {
        self.key = key
        self.command = command
        self.option = option
        self.shift = shift
        self.control = control
    }

    public var label: String {
        var text = ""
        if control { text += "⌃" }
        if option { text += "⌥" }
        if shift { text += "⇧" }
        if command { text += "⌘" }
        return text + key
    }

    public var menuModifiers: EventModifiers {
        var modifiers: EventModifiers = []
        if command { modifiers.insert(.command) }
        if option { modifiers.insert(.option) }
        if shift { modifiers.insert(.shift) }
        if control { modifiers.insert(.control) }
        return modifiers
    }

    public var isValid: Bool {
        let normalized = key.uppercased()
        return Self.supportedKeys.contains(normalized) && (command || option || shift || control)
    }

    public static func loadResult(
        from defaults: UserDefaults = .standard
    ) -> (config: HotKeyConfig, warning: String?) {
        guard let data = defaults.data(forKey: defaultsKey) else {
            return (.quickPrompt, nil)
        }
        do {
            let decoded = try JSONDecoder().decode(HotKeyConfig.self, from: data)
            guard decoded.isValid else {
                return (
                    .quickPrompt,
                    "Saved quick prompt shortcut was invalid; using \(quickPrompt.label)."
                )
            }
            return (decoded, nil)
        } catch {
            return (
                .quickPrompt,
                "Saved quick prompt shortcut could not be read; using \(quickPrompt.label)."
            )
        }
    }

    public static func load(from defaults: UserDefaults = .standard) -> HotKeyConfig {
        loadResult(from: defaults).config
    }

    public func save(to defaults: UserDefaults = .standard) {
        guard isValid, let data = try? JSONEncoder().encode(self) else { return }
        defaults.set(data, forKey: Self.defaultsKey)
    }
}

@MainActor
public final class HotKeySettingsModel: ObservableObject {
    public static let supportedKeys = HotKeyConfig.supportedKeys
    @Published public var key: String
    @Published public var command: Bool
    @Published public var option: Bool
    @Published public var shift: Bool
    @Published public var control: Bool
    @Published public private(set) var errorMessage: String?
    public var onUpdate: (HotKeyConfig) -> String? = { _ in nil }

    private let defaults: UserDefaults

    public init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
        let loaded = HotKeyConfig.loadResult(from: defaults)
        key = loaded.config.key
        command = loaded.config.command
        option = loaded.config.option
        shift = loaded.config.shift
        control = loaded.config.control
        errorMessage = loaded.warning
    }

    public var config: HotKeyConfig {
        HotKeyConfig(
            key: key,
            command: command,
            option: option,
            shift: shift,
            control: control
        )
    }

    public func save() {
        apply(config)
    }

    public func resetToDefault() {
        apply(.quickPrompt)
    }

    private func apply(_ next: HotKeyConfig) {
        guard next.isValid else {
            errorMessage = "Choose a supported key and at least one modifier."
            return
        }
        key = next.key
        command = next.command
        option = next.option
        shift = next.shift
        control = next.control
        next.save(to: defaults)
        errorMessage = onUpdate(next)
    }
}

public struct HotKeySettingsView: View {
    @ObservedObject public var model: HotKeySettingsModel

    public init(model: HotKeySettingsModel) {
        self.model = model
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: SevnBrand.Spacing.sm) {
            Text("Quick Prompt shortcut")
                .font(.headline)
                .foregroundStyle(SevnBrand.bodyText)
            HStack(spacing: SevnBrand.Spacing.sm) {
                Picker("Key", selection: $model.key) {
                    ForEach(HotKeySettingsModel.supportedKeys, id: \.self) { key in
                        Text(key).tag(key)
                    }
                }
                .frame(width: 100)
                .accessibilityIdentifier("hotkey-key")
                Toggle("⌘", isOn: $model.command)
                Toggle("⌥", isOn: $model.option)
                Toggle("⇧", isOn: $model.shift)
                Toggle("⌃", isOn: $model.control)
                Button("Save") { model.save() }
                    .accessibilityIdentifier("save-hotkey")
                Button("Reset") { model.resetToDefault() }
                    .accessibilityIdentifier("reset-hotkey")
            }
            Text("Current shortcut: \(model.config.label)")
                .font(.caption)
                .foregroundStyle(SevnBrand.mutedText)
            if let error = model.errorMessage {
                Text(error)
                    .font(.caption)
                    .foregroundStyle(SevnBrand.accent)
                    .accessibilityIdentifier("hotkey-error")
            }
        }
        .padding(SevnBrand.Spacing.lg)
    }
}

public protocol HostMessageSending: AnyObject {
    @MainActor func send(text: String, botID: String) async throws
}

/// D8: quick prompt sends to the last bot.
@MainActor
public final class QuickPromptModel: ObservableObject {
    public let sender: any HostMessageSending
    @Published public var text: String = ""
    @Published public var lastBotID: String?
    @Published public var errorMessage: String?
    @Published public var lastSentText: String?
    @Published public var lastSentBotID: String?
    @Published public var hotKeyError: String?
    public var hotKey: HotKeyConfig = .quickPrompt

    public init(sender: any HostMessageSending, lastBotID: String? = nil) {
        self.sender = sender
        self.lastBotID = lastBotID
    }

    public func rememberBot(_ botID: String) {
        lastBotID = botID
    }

    public func submit() async {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let botID = lastBotID, !botID.isEmpty else {
            errorMessage = "Open a bot first"
            return
        }
        guard !trimmed.isEmpty else { return }
        do {
            try await sender.send(text: trimmed, botID: botID)
            lastSentText = trimmed
            lastSentBotID = botID
            text = ""
            errorMessage = nil
        } catch {
            errorMessage = String(describing: error)
        }
    }
}

public struct QuickPromptView: View {
    @ObservedObject public var model: QuickPromptModel

    public init(model: QuickPromptModel) {
        self.model = model
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: SevnBrand.Spacing.sm) {
            Text("Quick prompt")
                .font(.headline)
                .foregroundStyle(SevnBrand.bodyText)
            TextField("Send to \(model.lastBotID ?? "no bot")", text: $model.text)
                .textFieldStyle(.roundedBorder)
                .onSubmit { Task { await model.submit() } }
                .accessibilityIdentifier("quick-prompt-field")
            HStack {
                Button("Send") { Task { await model.submit() } }
                    .accessibilityIdentifier("quick-prompt-send")
                Spacer()
                Text(model.hotKey.label)
                    .font(.caption)
                    .foregroundStyle(SevnBrand.mutedText)
            }
            if let hotKeyError = model.hotKeyError {
                Text(hotKeyError)
                    .font(.caption)
                    .foregroundStyle(SevnBrand.warning)
                    .accessibilityIdentifier("quick-prompt-hotkey-error")
            }
            if let error = model.errorMessage {
                Text(error)
                    .font(.caption)
                    .foregroundStyle(SevnBrand.accent)
            }
        }
        .padding(SevnBrand.Spacing.lg)
        .frame(minWidth: 320)
        .background(SevnBrand.surface)
    }
}
