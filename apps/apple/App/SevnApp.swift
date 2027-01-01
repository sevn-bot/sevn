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
    import UIKit

    @main
    struct SevnApp: App {
        @UIApplicationDelegateAdaptor(IOSPushDelegate.self) private var appDelegate
        @StateObject private var model = IOSAppModel()
        @Environment(\.scenePhase) private var scenePhase

        var body: some Scene {
            WindowGroup("sevn") {
                IOSRootView(app: model)
                    .task { await model.bootstrap() }
                    .onAppear { appDelegate.model = model }
            }
            .onChange(of: scenePhase) { _, phase in
                switch phase {
                case .active:
                    Task { await model.enterForeground() }
                case .background:
                    Task { await model.enterBackground() }
                    model.scheduleBackgroundRefresh()
                case .inactive:
                    break
                @unknown default:
                    break
                }
            }
        }
    }
#endif
