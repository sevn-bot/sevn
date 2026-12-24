import Combine
import Foundation
import SevnUI
import SwiftUI

public struct HotKeyConfig: Equatable, Sendable {
    public var key: String
    public var command: Bool
    public var option: Bool
    public var shift: Bool
    public var control: Bool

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
