import SwiftUI

#if os(macOS)
    @main
    struct SevnApp: App {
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
                        modifiers: model.quickPrompt.hotKey.command
                            ? [.command, .option]
                            : [.option]
                    )
                    Divider()
                    Button("Permissions…") { model.selectedSection = .permissions }
                    Button("Settings…") { model.selectedSection = .settings }
                }
            }
            MenuBarExtra("sevn", systemImage: "bubble.left.and.bubble.right") {
                MacMenuBarView(model: model)
            }
            .menuBarExtraStyle(.window)
        }
    }
#else
    @main
    struct SevnApp: App {
        var body: some Scene {
            WindowGroup("sevn") {
                IOSRootView()
            }
        }
    }
#endif
