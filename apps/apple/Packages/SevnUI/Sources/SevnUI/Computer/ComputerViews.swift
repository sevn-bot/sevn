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
        guard let cg = model.videoContext.createCGImage(ci, from: ci.extent) else {
            return nil
        }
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
        view.onInput = { event in model.enqueueInput(event) }
        return view
    }

    public func updateNSView(_ nsView: ScreenControlView, context: Context) {
        nsView.enabled = model.controlOn
        nsView.controlOn = model.controlOn
        nsView.videoAspectRatio = model.videoAspectRatio
        if model.controlOn {
            nsView.window?.makeFirstResponder(nsView)
        }
    }
}

public final class ScreenControlView: NSView {
    var enabled = false {
        // The host releases held buttons itself when control ends.
        didSet { if !enabled { pressedButtons.removeAll() } }
    }
    var controlOn = false
    var videoAspectRatio: CGFloat?
    var onInput: ((JSONObject) -> Void)?
    /// Pixels in one line of an ordinary mouse wheel, the value browsers use on macOS.
    private static let pixelsPerWheelLine = 40.0
    private var pressedButtons = Set<Int>()
    private var lastPoint = (x: 0.0, y: 0.0)

    override public var acceptsFirstResponder: Bool { true }

    override public func viewWillMove(toWindow newWindow: NSWindow?) {
        super.viewWillMove(toWindow: newWindow)
        releaseButtons()
        NotificationCenter.default.removeObserver(
            self,
            name: NSWindow.didResignKeyNotification,
            object: nil
        )
    }

    override public func viewDidMoveToWindow() {
        super.viewDidMoveToWindow()
        guard let window else { return }
        window.acceptsMouseMovedEvents = true
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(windowLostFocus),
            name: NSWindow.didResignKeyNotification,
            object: window
        )
    }

    @objc private func windowLostFocus(_: Notification) {
        releaseButtons()
    }

    /// AppKit may never report the button going up once another window has the focus.
    private func releaseButtons() {
        let held = pressedButtons.sorted()
        pressedButtons.removeAll()
        for button in held {
            send("up", x: lastPoint.x, y: lastPoint.y, button: button, clickCount: 1)
        }
    }

    private func fittedRect(in bounds: CGRect) -> CGRect {
        guard let aspect = videoAspectRatio, aspect > 0,
              bounds.width > 0, bounds.height > 0 else {
            return bounds
        }
        if bounds.width / bounds.height > aspect {
            let fittedWidth = bounds.height * aspect
            return CGRect(
                x: bounds.minX + (bounds.width - fittedWidth) / 2,
                y: bounds.minY,
                width: fittedWidth,
                height: bounds.height
            )
        }
        let fittedHeight = bounds.width / aspect
        return CGRect(
            x: bounds.minX,
            y: bounds.minY + (bounds.height - fittedHeight) / 2,
            width: bounds.width,
            height: fittedHeight
        )
    }

    private func normalized(
        _ event: NSEvent,
        clamp: Bool = false
    ) -> (Double, Double)? {
        let point = convert(event.locationInWindow, from: nil)
        let rect = fittedRect(in: bounds)
        guard rect.width > 0, rect.height > 0 else { return nil }
        let rawX = Double((point.x - rect.minX) / rect.width)
        let rawY = 1.0 - Double((point.y - rect.minY) / rect.height)
        guard clamp || (0...1).contains(rawX) && (0...1).contains(rawY) else {
            return nil
        }
        return (min(1, max(0, rawX)), min(1, max(0, rawY)))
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

    private func send(
        _ kind: String,
        x: Double,
        y: Double,
        button: Int? = nil,
        clickCount: Int? = nil
    ) {
        var payload: JSONObject = [
            "t": .string(kind),
            "x": .double(x),
            "y": .double(y),
        ]
        if let button {
            payload["button"] = .int(button)
        }
        if let clickCount {
            payload["click_count"] = .int(min(3, max(1, clickCount)))
        }
        onInput?(payload)
    }

    private func emit(_ kind: String, event: NSEvent, button: Int? = nil) {
        guard let (x, y) = normalized(event) else { return }
        send(kind, x: x, y: y, button: button)
    }

    private func pointerDown(_ event: NSEvent) {
        guard enabled else { return }
        let button = domButton(for: event)
        guard let (x, y) = normalized(event) else { return }
        pressedButtons.insert(button)
        lastPoint = (x, y)
        send("down", x: x, y: y, button: button, clickCount: event.clickCount)
    }

    private func pointerUp(_ event: NSEvent) {
        guard enabled else { return }
        let button = domButton(for: event)
        guard pressedButtons.remove(button) != nil else { return }
        guard let (x, y) = normalized(event, clamp: true) else { return }
        send("up", x: x, y: y, button: button, clickCount: event.clickCount)
    }

    private func pointerDragged(_ event: NSEvent) {
        guard enabled else { return }
        let button = domButton(for: event)
        guard pressedButtons.contains(button) else { return }
        guard let (x, y) = normalized(event, clamp: true) else { return }
        lastPoint = (x, y)
        send("move", x: x, y: y, button: button)
    }

    override public func mouseMoved(with event: NSEvent) {
        guard enabled else { return }
        emit("move", event: event)
    }

    override public func mouseDragged(with event: NSEvent) {
        pointerDragged(event)
    }

    override public func rightMouseDragged(with event: NSEvent) {
        pointerDragged(event)
    }

    override public func otherMouseDragged(with event: NSEvent) {
        pointerDragged(event)
    }

    override public func mouseDown(with event: NSEvent) {
        pointerDown(event)
    }

    override public func mouseUp(with event: NSEvent) {
        pointerUp(event)
    }

    override public func rightMouseDown(with event: NSEvent) {
        pointerDown(event)
    }

    override public func rightMouseUp(with event: NSEvent) {
        pointerUp(event)
    }

    override public func otherMouseDown(with event: NSEvent) {
        pointerDown(event)
    }

    override public func otherMouseUp(with event: NSEvent) {
        pointerUp(event)
    }

    override public func scrollWheel(with event: NSEvent) {
        guard enabled, let (x, y) = normalized(event) else { return }
        emitWheel(event, x: x, y: y)
    }

    func emitWheel(_ event: NSEvent, x: Double, y: Double) {
        // The contract is DOM pixels, positive down/right. AppKit is positive up/left, and an
        // ordinary mouse wheel reports lines rather than points.
        let scale = event.hasPreciseScrollingDeltas ? -1.0 : -Self.pixelsPerWheelLine
        onInput?([
            "t": .string("wheel"), "x": .double(x), "y": .double(y),
            "dx": .double(Double(event.scrollingDeltaX) * scale),
            "dy": .double(Double(event.scrollingDeltaY) * scale),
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
        if event.modifierFlags.contains(.option), key.count == 1, !isShortcut(event) {
            // Option typed this character on the viewer's layout (`@`, `€`); replayed on the
            // host it would be a shortcut.
            onInput?(["t": .string("text"), "text": .string(key)])
            return
        }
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

    private func isShortcut(_ event: NSEvent) -> Bool {
        !event.modifierFlags.isDisjoint(with: [.command, .control])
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
            // Typing sends the character itself, so the host does not have to know what Shift,
            // Option or Caps Lock do on this keyboard. Shortcuts send their plain key.
            let shortcut = isShortcut(event)
            let typed = shortcut ? event.charactersIgnoringModifiers : event.characters
            guard let chars = typed, !chars.isEmpty else { return nil }
            return shortcut && chars.count == 1 ? chars.lowercased() : chars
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
