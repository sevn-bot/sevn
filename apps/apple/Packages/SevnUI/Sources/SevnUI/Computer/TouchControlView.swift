#if os(iOS)
import CoreImage
import SevnContracts
import SevnKit
import SwiftUI
import UIKit

/// iOS Computer panel touch surface (plan 0090 D7): tap = click, long press = right click,
/// two-finger drag = scroll, pinch = zoom, keyboard button, and trackpad mode.
public struct IOSTouchComputerView: View {
    @ObservedObject public var model: ComputerModel
    @State private var zoom: CGFloat = 1
    @State private var trackpadMode = false
    @State private var showKeyboard = false
    @State private var keyboardText = ""
    @State private var trackpad = TrackpadState()

    public init(model: ComputerModel) {
        self.model = model
    }

    private var gate: TouchControlGate {
        TouchControlGate(
            scope: model.session.hostInfo?.session_scope,
            controlEnabled: model.controlOn
        )
    }

    public var body: some View {
        VStack(spacing: 8) {
            ZStack {
                GeometryReader { proxy in
                    let size = proxy.size
                    ZStack {
                        if let image = frameImage() {
                            Image(uiImage: image)
                                .resizable()
                                .scaledToFit()
                                .scaleEffect(zoom)
                        } else {
                            Rectangle().fill(Color.black)
                            Text("Waiting for the screen video…")
                                .foregroundStyle(.white)
                                .font(.caption)
                        }
                        TouchGestureSurface(
                            enabled: gate.canControl,
                            trackpadMode: trackpadMode,
                            onInput: { event in model.enqueueInput(event) },
                            onTrackpadMove: { translation in
                                if let event = trackpad.move(
                                    deltaX: translation.x / max(1, size.width),
                                    deltaY: translation.y / max(1, size.height)
                                ) {
                                    model.enqueueInput(event)
                                }
                            },
                            onTrackpadClick: {
                                for event in trackpad.click() {
                                    model.enqueueInput(event)
                                }
                            }
                        )
                        .allowsHitTesting(gate.canControl)
                    }
                    .clipped()
                    .simultaneousGesture(
                        MagnificationGesture()
                            .onChanged { value in zoom = min(4, max(1, value)) }
                            .onEnded { _ in zoom = min(4, max(1, zoom)) }
                    )
                }
            }
            .frame(minHeight: 220)
            .accessibilityIdentifier("computer-touch-video")

            HStack(spacing: 12) {
                if model.currentSource?.control == true {
                    Button(model.controlOn ? "Release control" : "Take control") {
                        Task { await model.toggleControl() }
                    }
                    .buttonStyle(.borderedProminent)
                    .accessibilityIdentifier("computer-control")
                }
                Button("Keyboard") { showKeyboard.toggle() }
                    .buttonStyle(.bordered)
                    .disabled(!gate.canControl)
                    .accessibilityIdentifier("computer-keyboard")
                Button(trackpadMode ? "Direct touch" : "Trackpad") {
                    trackpadMode.toggle()
                }
                .buttonStyle(.bordered)
                .disabled(!gate.canControl)
                .accessibilityIdentifier("computer-trackpad")
            }
            if !gate.canControl {
                Text("Take control (owner only) to send touch input.")
                    .font(.caption)
                    .foregroundStyle(SevnBrand.mutedText)
            }
            if showKeyboard && gate.canControl {
                TextField("Type on the host…", text: $keyboardText)
                    .textFieldStyle(.roundedBorder)
                    .autocorrectionDisabled()
                    .textInputAutocapitalization(.never)
                    .onSubmit {
                        for event in TouchKeyboardInput.events(for: keyboardText + "\n") {
                            model.enqueueInput(event)
                        }
                        keyboardText = ""
                    }
                    .onChange(of: keyboardText) { _, next in
                        guard !next.isEmpty else { return }
                        if !trackpadMode {
                            for event in TouchKeyboardInput.events(for: next) {
                                model.enqueueInput(event)
                            }
                            keyboardText = ""
                        }
                    }
                    .accessibilityIdentifier("computer-keyboard-field")
            }
        }
    }

    private func frameImage() -> UIImage? {
        guard let frame = model.latestFrame else { return nil }
        let ci = CIImage(cvPixelBuffer: frame.pixelBuffer)
        guard let cg = model.videoContext.createCGImage(ci, from: ci.extent) else {
            return nil
        }
        return UIImage(cgImage: cg)
    }
}

private struct TouchGestureSurface: UIViewRepresentable {
    let enabled: Bool
    let trackpadMode: Bool
    let onInput: (JSONObject) -> Void
    let onTrackpadMove: (CGPoint) -> Void
    let onTrackpadClick: () -> Void

    func makeUIView(context: Context) -> TouchSurfaceView {
        let view = TouchSurfaceView()
        view.backgroundColor = .clear
        return view
    }

    func updateUIView(_ view: TouchSurfaceView, context: Context) {
        view.enabled = enabled
        view.trackpadMode = trackpadMode
        view.onInput = onInput
        view.onTrackpadMove = onTrackpadMove
        view.onTrackpadClick = onTrackpadClick
    }
}

final class TouchSurfaceView: UIView, UIGestureRecognizerDelegate {
    var enabled = false
    var trackpadMode = false
    var onInput: ((JSONObject) -> Void)?
    var onTrackpadMove: ((CGPoint) -> Void)?
    var onTrackpadClick: (() -> Void)?

    override init(frame: CGRect) {
        super.init(frame: frame)
        isMultipleTouchEnabled = true
        let tap = UITapGestureRecognizer(target: self, action: #selector(handleTap(_:)))
        tap.numberOfTouchesRequired = 1
        addGestureRecognizer(tap)
        let longPress = UILongPressGestureRecognizer(
            target: self,
            action: #selector(handleLongPress(_:))
        )
        addGestureRecognizer(longPress)
        let pan = UIPanGestureRecognizer(target: self, action: #selector(handlePan(_:)))
        pan.minimumNumberOfTouches = 1
        pan.maximumNumberOfTouches = 2
        pan.delegate = self
        addGestureRecognizer(pan)
        tap.require(toFail: longPress)
    }

    required init?(coder: NSCoder) { nil }

    @objc private func handleTap(_ recognizer: UITapGestureRecognizer) {
        guard enabled, recognizer.state == .ended else { return }
        if trackpadMode {
            onTrackpadClick?()
            return
        }
        for event in TouchInputMapper.tap(
            at: recognizer.location(in: self),
            in: bounds.size
        ) {
            onInput?(event)
        }
    }

    @objc private func handleLongPress(_ recognizer: UILongPressGestureRecognizer) {
        guard enabled, !trackpadMode, recognizer.state == .began else { return }
        for event in TouchInputMapper.longPress(
            at: recognizer.location(in: self),
            in: bounds.size
        ) {
            onInput?(event)
        }
    }

    @objc private func handlePan(_ recognizer: UIPanGestureRecognizer) {
        guard enabled else { return }
        let location = recognizer.location(in: self)
        let translation = recognizer.translation(in: self)
        recognizer.setTranslation(.zero, in: self)
        if recognizer.numberOfTouches >= 2 {
            if let event = TouchInputMapper.scroll(
                deltaX: translation.x,
                deltaY: translation.y,
                at: location,
                in: bounds.size
            ) {
                onInput?(event)
            }
        } else if trackpadMode {
            onTrackpadMove?(translation)
        }
    }

    override func gestureRecognizerShouldBegin(_ gestureRecognizer: UIGestureRecognizer) -> Bool {
        if gestureRecognizer is UIPanGestureRecognizer, !trackpadMode,
           gestureRecognizer.numberOfTouches < 2 {
            // In direct mode one finger does not drag the pointer; two fingers scroll.
            return false
        }
        return enabled
    }
}
#endif
