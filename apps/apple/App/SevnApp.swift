#if os(macOS)
    import AppKit
    import SwiftUI

    @main
    struct SevnApp: App {
        @Environment(\.openWindow) private var openWindow
        @StateObject private var model = MacAppModel()

        var body: some Scene {
            WindowGroup("sevn", id: "main") {
                MacRootView(model: model)
                    .frame(minWidth: 980, minHeight: 640)
                    .task { await model.bootstrap() }
            }
            .commands {
                CommandMenu("Sevn") {
                    Button("Quick Prompt") {
                        model.openQuickPrompt()
                    }
                    .keyboardShortcut(
                        KeyEquivalent(Character(model.quickPrompt.hotKey.key)),
                        modifiers: model.quickPrompt.hotKey.menuModifiers
                    )
                    Divider()
                    Button("Permissions…") { openMain(.permissions) }
                    Button("Settings…") { openMain(.settings) }
                }
            }
            MenuBarExtra("sevn", systemImage: "bubble.left.and.bubble.right") {
                MacMenuBarView(model: model)
            }
            .menuBarExtraStyle(.window)
        }

        private func openMain(_ section: MacSection) {
            model.selectedSection = section
            openWindow(id: "main")
            NSApplication.shared.activate(ignoringOtherApps: true)
        }
    }
#else
    import SwiftUI

    @main
    struct SevnApp: App {
        var body: some Scene {
            WindowGroup("sevn") {
                IOSRootView()
            }
        }
    }
#endif
