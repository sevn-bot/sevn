import Carbon.HIToolbox
import Foundation

extension Notification.Name {
    static let sevnQuickPrompt = Notification.Name("bot.sevn.app.quickPrompt")
}

/// D8: system-wide hotkey (default ⌥⌘7, configurable through HotKeyConfig).
final class GlobalHotKey: @unchecked Sendable {
    private var hotKeyRef: EventHotKeyRef?
    private var eventHandler: EventHandlerRef?

    @discardableResult
    func register(_ config: HotKeyConfig) -> OSStatus {
        unregister()
        var eventType = EventTypeSpec(
            eventClass: OSType(kEventClassKeyboard),
            eventKind: UInt32(kEventHotKeyPressed)
        )
        let handler: EventHandlerUPP = { _, _, _ -> OSStatus in
            DispatchQueue.main.async {
                NotificationCenter.default.post(name: .sevnQuickPrompt, object: nil)
            }
            return noErr
        }
        let installStatus = InstallEventHandler(
            GetApplicationEventTarget(),
            handler,
            1,
            &eventType,
            nil,
            &eventHandler
        )
        guard installStatus == noErr else {
            eventHandler = nil
            return installStatus
        }
        var hotKeyID = EventHotKeyID(signature: OSType(0x5345_564E), id: 1)
        let registerStatus = RegisterEventHotKey(
            UInt32(Self.keyCode(for: config.key)),
            Self.carbonModifiers(config),
            hotKeyID,
            GetApplicationEventTarget(),
            0,
            &hotKeyRef
        )
        _ = hotKeyID
        if registerStatus != noErr {
            if let eventHandler {
                RemoveEventHandler(eventHandler)
                self.eventHandler = nil
            }
            hotKeyRef = nil
        }
        return registerStatus
    }

    func unregister() {
        if let hotKeyRef {
            UnregisterEventHotKey(hotKeyRef)
            self.hotKeyRef = nil
        }
        if let eventHandler {
            RemoveEventHandler(eventHandler)
            self.eventHandler = nil
        }
    }

    deinit {
        unregister()
    }

    private static func carbonModifiers(_ config: HotKeyConfig) -> UInt32 {
        var modifiers: UInt32 = 0
        if config.command { modifiers |= UInt32(cmdKey) }
        if config.option { modifiers |= UInt32(optionKey) }
        if config.shift { modifiers |= UInt32(shiftKey) }
        if config.control { modifiers |= UInt32(controlKey) }
        return modifiers
    }

    private static func keyCode(for key: String) -> Int {
        switch key.uppercased() {
        case "0": return kVK_ANSI_0
        case "1": return kVK_ANSI_1
        case "2": return kVK_ANSI_2
        case "3": return kVK_ANSI_3
        case "4": return kVK_ANSI_4
        case "5": return kVK_ANSI_5
        case "6": return kVK_ANSI_6
        case "7": return kVK_ANSI_7
        case "8": return kVK_ANSI_8
        case "9": return kVK_ANSI_9
        case "S": return kVK_ANSI_S
        case "P": return kVK_ANSI_P
        case "K": return kVK_ANSI_K
        default: return kVK_ANSI_7
        }
    }
}
