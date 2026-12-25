#if os(macOS)
import AppKit
import CoreImage
import SevnContracts
import SevnKit
import SwiftUI

@MainActor
final class ComputerWindowPresenter: NSObject, ObservableObject, NSWindowDelegate {
    private var controller: NSWindowController?
    private var model: ComputerModel?

    func show(model: ComputerModel) {
        self.model = model
        if let window = controller?.window {
            window.makeKeyAndOrderFront(nil)
            return
        }
        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 900, height: 620),
            styleMask: [.titled, .closable, .resizable, .miniaturizable],
            backing: .buffered,
            defer: false
        )
        window.title = "Computer"
        window.isReleasedWhenClosed = false
        window.delegate = self
        window.contentViewController = NSHostingController(
            rootView: ComputerExpandedView(model: model)
        )
        let next = NSWindowController(window: window)
        controller = next
        next.showWindow(nil)
        window.center()
    }

    func windowWillClose(_ notification: Notification) {
        guard let window = controller?.window,
              (notification.object as AnyObject?) === window else {
            return
        }
        let closingModel = model
        model = nil
        controller = nil
        Task { @MainActor in
            await closingModel?.collapse()
        }
    }
}

public struct ComputerExpandedView: View {
    @ObservedObject public var model: ComputerModel

    public init(model: ComputerModel) {
        self.model = model
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: SevnBrand.Spacing.sm) {
            HStack {
                Text(sourceTitle(model.selectedSource))
                    .font(.headline)
                Spacer()
                if model.currentSource?.control == true {
                    Button(model.controlOn ? "Release control" : "Take control") {
                        Task { await model.toggleControl() }
                    }
                    .accessibilityIdentifier("computer-control")
                }
                Button("Collapse") {
                    Task { await model.collapse() }
                }
                .accessibilityIdentifier("computer-collapse")
            }
            if model.expanded {
                ZStack {
                    ScreenVideoSurface(model: model)
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                    ScreenControlSurface(model: model)
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                Text("Not viewing")
                    .foregroundStyle(SevnBrand.mutedText)
            }
            if let activity = model.activity {
                HStack {
                    Text("Bot activity: \(activity.tool) · \(activity.targetApp)")
                    Spacer()
                    Button("Stop bot") { Task { await model.stopBot() } }
                        .accessibilityIdentifier("computer-stop-bot")
                }
                .font(.caption)
            }
            if let error = model.errorMessage {
                Text(error)
                    .font(.caption)
                    .foregroundStyle(SevnBrand.accent)
            }
        }
        .padding(SevnBrand.Spacing.lg)
    }
}

public struct ScreenVideoSurface: View {
    @ObservedObject public var model: ComputerModel
    private let context = CIContext()

    public init(model: ComputerModel) {
        self.model = model
    }

    public var body: some View {
        Group {
            if let frame = model.latestFrame, let image = image(from: frame) {
                Image(nsImage: image)
                    .resizable()
                    .scaledToFit()
            } else {
                ZStack {
                    Rectangle().fill(Color.black)
                    Text("Waiting for the screen video…")
                        .foregroundStyle(.white)
                        .font(.caption)
                }
            }
        }
        .frame(minHeight: 180)
        .accessibilityIdentifier("computer-video")
    }

    private func image(from frame: ScreenVideoFrame) -> NSImage? {
        let ci = CIImage(cvPixelBuffer: frame.pixelBuffer)
        guard let cg = context.createCGImage(ci, from: ci.extent) else { return nil }
        return NSImage(
            cgImage: cg,
            size: NSSize(width: ci.extent.width, height: ci.extent.height)
        )
    }
}

public struct ScreenControlSurface: NSViewRepresentable {
    @ObservedObject public var model: ComputerModel

    public init(model: ComputerModel) {
        self.model = model
    }

    public func makeNSView(context: Context) -> ScreenControlView {
        let view = ScreenControlView()
        view.onInput = { event in
            Task { @MainActor in
                await model.sendInput(event)
            }
        }
        return view
    }

    public func updateNSView(_ nsView: ScreenControlView, context: Context) {
        nsView.enabled = model.controlOn
        nsView.controlOn = model.controlOn
        if model.controlOn {
            nsView.window?.makeFirstResponder(nsView)
        }
    }
}

public final class ScreenControlView: NSView {
    var enabled = false
    var controlOn = false
    var onInput: ((JSONObject) -> Void)?

    override public var acceptsFirstResponder: Bool { true }

    override public func viewDidMoveToWindow() {
        super.viewDidMoveToWindow()
        window?.acceptsMouseMovedEvents = true
    }

    private func normalized(_ event: NSEvent) -> (Double, Double) {
        let point = convert(event.locationInWindow, from: nil)
        let width = max(bounds.width, 1)
        let height = max(bounds.height, 1)
        let x = min(1, max(0, Double(point.x / width)))
        let y = min(1, max(0, 1 - Double(point.y / height)))
        return (x, y)
    }

    /// Translate AppKit's `buttonNumber` (left 0, right 1, other/middle 2) to DOM button ids.
    private func domButton(for event: NSEvent) -> Int {
        let raw = Int(event.buttonNumber)
        switch event.type {
        case .rightMouseDown, .rightMouseUp, .rightMouseDragged:
            return 2
        case .otherMouseDown, .otherMouseUp, .otherMouseDragged:
            // AppKit middle is buttonNumber 2 (DOM 1); back/forward are 3/4 in both schemes.
            if raw <= 0 { return 1 }
            return raw == 2 ? 1 : raw
        default:
            switch raw {
            case 1: return 2
            case 2: return 1
            default: return raw
            }
        }
    }

    private func emit(_ kind: String, event: NSEvent, button: Int? = nil) {
        let (x, y) = normalized(event)
        var payload: JSONObject = [
            "t": .string(kind),
            "x": .double(x),
            "y": .double(y),
        ]
        if let button {
            payload["button"] = .int(button)
        }
        onInput?(payload)
    }

    private func emitButton(_ kind: String, event: NSEvent) {
        emit(kind, event: event, button: domButton(for: event))
    }

    override public func mouseMoved(with event: NSEvent) {
        guard enabled else { return }
        emit("move", event: event)
    }

    override public func mouseDragged(with event: NSEvent) {
        guard enabled else { return }
        emitButton("move", event: event)
    }

    override public func rightMouseDragged(with event: NSEvent) {
        guard enabled else { return }
        emitButton("move", event: event)
    }

    override public func otherMouseDragged(with event: NSEvent) {
        guard enabled else { return }
        emitButton("move", event: event)
    }

    override public func mouseDown(with event: NSEvent) {
        guard enabled else { return }
        emitButton("down", event: event)
    }

    override public func mouseUp(with event: NSEvent) {
        guard enabled else { return }
        emitButton("up", event: event)
    }

    override public func rightMouseDown(with event: NSEvent) {
        guard enabled else { return }
        emitButton("down", event: event)
    }

    override public func rightMouseUp(with event: NSEvent) {
        guard enabled else { return }
        emitButton("up", event: event)
    }

    override public func otherMouseDown(with event: NSEvent) {
        guard enabled else { return }
        emitButton("down", event: event)
    }

    override public func otherMouseUp(with event: NSEvent) {
        guard enabled else { return }
        emitButton("up", event: event)
    }

    override public func scrollWheel(with event: NSEvent) {
        guard enabled else { return }
        let (x, y) = normalized(event)
        onInput?([
            "t": .string("wheel"), "x": .double(x), "y": .double(y),
            "dx": .double(Double(event.scrollingDeltaX)),
            "dy": .double(Double(event.scrollingDeltaY)),
        ])
    }

    override public func keyDown(with event: NSEvent) {
        guard enabled else {
            super.keyDown(with: event)
            return
        }
        if event.modifierFlags.contains(.command),
           event.charactersIgnoringModifiers?.lowercased() == "v" {
            if let text = NSPasteboard.general.string(forType: .string), !text.isEmpty {
                onInput?(["t": .string("paste"), "text": .string(text)])
            }
            return
        }
        guard let key = keyName(for: event) else { return }
        var mods: [JSONValue] = []
        if event.modifierFlags.contains(.command) { mods.append(.string("meta")) }
        if event.modifierFlags.contains(.control) { mods.append(.string("ctrl")) }
        if event.modifierFlags.contains(.option) { mods.append(.string("alt")) }
        if event.modifierFlags.contains(.shift) { mods.append(.string("shift")) }
        onInput?([
            "t": .string("key"),
            "key": .string(key),
            "mods": .array(mods),
        ])
    }

    private func keyName(for event: NSEvent) -> String? {
        switch event.keyCode {
        case 36, 76: return "Enter"
        case 48: return "Tab"
        case 49: return "Space"
        case 51: return "Backspace"
        case 53: return "Escape"
        case 115: return "Home"
        case 116: return "PageUp"
        case 117: return "Delete" // DOM Delete is forward delete (host keycode 117)
        case 119: return "End"
        case 121: return "PageDown"
        case 123: return "ArrowLeft"
        case 124: return "ArrowRight"
        case 125: return "ArrowDown"
        case 126: return "ArrowUp"
        case 122: return "F1"
        case 120: return "F2"
        case 99: return "F3"
        case 118: return "F4"
        case 96: return "F5"
        case 97: return "F6"
        case 98: return "F7"
        case 100: return "F8"
        case 101: return "F9"
        case 109: return "F10"
        case 103: return "F11"
        case 111: return "F12"
        default:
            guard let chars = event.charactersIgnoringModifiers, !chars.isEmpty else {
                return nil
            }
            return chars.count == 1 ? chars.lowercased() : chars
        }
    }
}
#endif

#if !os(macOS)
import SevnContracts
import SevnKit
import SwiftUI

@MainActor
final class ComputerWindowPresenter: ObservableObject {
    func show(model: ComputerModel) {}
}

public struct ScreenVideoSurface: View {
    @ObservedObject public var model: ComputerModel

    public init(model: ComputerModel) {
        self.model = model
    }

    public var body: some View {
        Rectangle().fill(Color.black).frame(minHeight: 180)
    }
}

public struct ComputerExpandedView: View {
    @ObservedObject public var model: ComputerModel

    public init(model: ComputerModel) {
        self.model = model
    }

    public var body: some View {
        ScreenVideoSurface(model: model)
    }
}
#endif
