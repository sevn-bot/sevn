#if os(iOS)
import CoreImage
import SevnContracts
import SevnKit
import SwiftUI
import UIKit

/// iOS Computer panel touch surface (plan 0090 D7): tap = click, long press = right click,
/// two-finger drag = scroll, pinch = zoom, drag when zoomed = pan, double tap = double click,
/// keyboard button, and trackpad mode.
public struct IOSTouchComputerView: View {
    @ObservedObject public var model: ComputerModel
    @State private var viewport = TouchViewportState()
    @State private var pinchBase: CGFloat = 1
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
                    let aspect = model.videoAspectRatio ?? (size.width / max(1, size.height))
                    ZStack {
                        if let image = frameImage() {
                            Image(uiImage: image)
                                .resizable()
                                .scaledToFit()
                                .scaleEffect(viewport.zoom)
                                .offset(viewport.pan)
                        } else {
                            Rectangle().fill(Color.black)
                            Text("Waiting for the screen video…")
                                .foregroundStyle(.white)
                                .font(.caption)
                        }
                        TouchGestureSurface(
                            enabled: gate.canControl,
                            trackpadMode: trackpadMode,
                            zoomed: viewport.isZoomed,
                            onTap: { point, count in
                                let events = TouchInputMapper.tap(
                                    at: point,
                                    in: size,
                                    aspectRatio: aspect,
                                    zoom: viewport.zoom,
                                    pan: viewport.pan,
                                    clickCount: count
                                )
                                for event in events { model.enqueueInput(event) }
                            },
                            onLongPress: { point in
                                for event in TouchInputMapper.longPress(
                                    at: point,
                                    in: size,
                                    aspectRatio: aspect,
                                    zoom: viewport.zoom,
                                    pan: viewport.pan
                                ) {
                                    model.enqueueInput(event)
                                }
                            },
                            onTwoFingerScroll: { point, translation in
                                if let event = TouchInputMapper.twoFingerScroll(
                                    translation: translation,
                                    at: point,
                                    in: size,
                                    aspectRatio: aspect,
                                    zoom: viewport.zoom,
                                    pan: viewport.pan
                                ) {
                                    model.enqueueInput(event)
                                }
                            },
                            onPan: { translation in
                                viewport.panBy(translation, viewSize: size, aspectRatio: aspect)
                            },
                            onTrackpadMove: { translation in
                                if let event = trackpad.move(
                                    deltaX: translation.width / max(1, size.width),
                                    deltaY: translation.height / max(1, size.height)
                                ) {
                                    model.enqueueInput(event)
                                }
                            },
                            onTrackpadClick: { count in
                                for event in trackpad.click(clickCount: count) {
                                    model.enqueueInput(event)
                                }
                            }
                        )
                        .allowsHitTesting(gate.canControl)
                    }
                    .clipped()
                    .simultaneousGesture(
                        MagnificationGesture()
                            .onChanged { value in
                                viewport.setPinch(
                                    scale: value,
                                    baseZoom: pinchBase,
                                    viewSize: size,
                                    aspectRatio: aspect
                                )
                            }
                            .onEnded { _ in
                                pinchBase = viewport.zoom
                            }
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
                TouchKeyboardField(
                    text: $keyboardText,
                    trackpadMode: trackpadMode,
                    onEvents: { events in
                        for event in events { model.enqueueInput(event) }
                    }
                )
                .frame(height: 36)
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
    let zoomed: Bool
    let onTap: (CGPoint, Int) -> Void
    let onLongPress: (CGPoint) -> Void
    let onTwoFingerScroll: (CGPoint, CGSize) -> Void
    let onPan: (CGSize) -> Void
    let onTrackpadMove: (CGSize) -> Void
    let onTrackpadClick: (Int) -> Void

    func makeUIView(context: Context) -> TouchSurfaceView {
        let view = TouchSurfaceView()
        view.backgroundColor = .clear
        return view
    }

    func updateUIView(_ view: TouchSurfaceView, context: Context) {
        view.enabled = enabled
        view.trackpadMode = trackpadMode
        view.zoomed = zoomed
        view.onTap = onTap
        view.onLongPress = onLongPress
        view.onTwoFingerScroll = onTwoFingerScroll
        view.onPan = onPan
        view.onTrackpadMove = onTrackpadMove
        view.onTrackpadClick = onTrackpadClick
    }
}

final class TouchSurfaceView: UIView, UIGestureRecognizerDelegate {
    var enabled = false
    var trackpadMode = false
    var zoomed = false
    var onTap: ((CGPoint, Int) -> Void)?
    var onLongPress: ((CGPoint) -> Void)?
    var onTwoFingerScroll: ((CGPoint, CGSize) -> Void)?
    var onPan: ((CGSize) -> Void)?
    var onTrackpadMove: ((CGSize) -> Void)?
    var onTrackpadClick: ((Int) -> Void)?

    override init(frame: CGRect) {
        super.init(frame: frame)
        isMultipleTouchEnabled = true
        let singleTap = UITapGestureRecognizer(target: self, action: #selector(handleTap(_:)))
        singleTap.numberOfTouchesRequired = 1
        addGestureRecognizer(singleTap)
        let doubleTap = UITapGestureRecognizer(
            target: self,
            action: #selector(handleDoubleTap(_:))
        )
        doubleTap.numberOfTapsRequired = 2
        doubleTap.numberOfTouchesRequired = 1
        addGestureRecognizer(doubleTap)
        singleTap.require(toFail: doubleTap)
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
        singleTap.require(toFail: longPress)
    }

    required init?(coder: NSCoder) { nil }

    @objc private func handleTap(_ recognizer: UITapGestureRecognizer) {
        guard enabled, recognizer.state == .ended else { return }
        if trackpadMode {
            onTrackpadClick?(1)
            return
        }
        onTap?(recognizer.location(in: self), 1)
    }

    @objc private func handleDoubleTap(_ recognizer: UITapGestureRecognizer) {
        guard enabled, recognizer.state == .ended else { return }
        if trackpadMode {
            onTrackpadClick?(2)
            return
        }
        onTap?(recognizer.location(in: self), 2)
    }

    @objc private func handleLongPress(_ recognizer: UILongPressGestureRecognizer) {
        guard enabled, !trackpadMode, recognizer.state == .began else { return }
        onLongPress?(recognizer.location(in: self))
    }

    @objc private func handlePan(_ recognizer: UIPanGestureRecognizer) {
        guard enabled else { return }
        let location = recognizer.location(in: self)
        let translation = recognizer.translation(in: self)
        recognizer.setTranslation(.zero, in: self)
        let delta = CGSize(width: translation.x, height: translation.y)
        if recognizer.numberOfTouches >= 2 {
            onTwoFingerScroll?(location, delta)
        } else if trackpadMode {
            onTrackpadMove?(delta)
        } else if zoomed {
            onPan?(delta)
        }
    }

    override func gestureRecognizerShouldBegin(_ gestureRecognizer: UIGestureRecognizer) -> Bool {
        if gestureRecognizer is UIPanGestureRecognizer, !trackpadMode,
           gestureRecognizer.numberOfTouches < 2, !zoomed {
            // In direct mode one finger does not drag the pointer; two fingers scroll.
            return false
        }
        return enabled
    }
}

struct TouchKeyboardField: UIViewRepresentable {
    @Binding var text: String
    let trackpadMode: Bool
    let onEvents: ([JSONObject]) -> Void

    func makeCoordinator() -> Coordinator {
        Coordinator(parent: self)
    }

    func makeUIView(context: Context) -> DirectKeyboardTextField {
        let field = DirectKeyboardTextField()
        field.delegate = context.coordinator
        field.autocorrectionType = .no
        field.autocapitalizationType = .none
        field.borderStyle = .roundedRect
        field.placeholder = "Type on the host…"
        field.returnKeyType = .send
        field.addTarget(
            context.coordinator,
            action: #selector(Coordinator.editingChanged(_:)),
            for: .editingChanged
        )
        context.coordinator.field = field
        field.onBackspace = { [weak coordinator = context.coordinator] in
            coordinator?.handleBackspace()
        }
        return field
    }

    func updateUIView(_ field: DirectKeyboardTextField, context: Context) {
        context.coordinator.parent = self
        context.coordinator.field = field
        field.directMode = !trackpadMode
        if trackpadMode {
            if field.text != text { field.text = text }
        } else if !field.text!.isEmpty {
            field.text = ""
        }
    }

    final class Coordinator: NSObject, UITextFieldDelegate {
        var parent: TouchKeyboardField
        weak var field: DirectKeyboardTextField?

        init(parent: TouchKeyboardField) {
            self.parent = parent
        }

        func handleBackspace() {
            if let backspace = TouchKeyboardInput.backspace {
                parent.onEvents([backspace])
            }
        }

        @objc func editingChanged(_ field: DirectKeyboardTextField) {
            if !field.directMode {
                parent.text = field.text ?? ""
            }
        }

        func textField(
            _ textField: UITextField,
            shouldChangeCharactersIn range: NSRange,
            replacementString string: String
        ) -> Bool {
            guard let field = textField as? DirectKeyboardTextField, field.directMode else {
                return true
            }
            if string.isEmpty {
                if range.length > 0, let backspace = TouchKeyboardInput.backspace {
                    parent.onEvents(Array(repeating: backspace, count: range.length))
                }
                return false
            }
            parent.onEvents(TouchKeyboardInput.events(for: string))
            return false
        }

        func textFieldShouldReturn(_ textField: UITextField) -> Bool {
            guard let field = textField as? DirectKeyboardTextField else { return false }
            if field.directMode {
                if let enter = TouchInputMapper.key("Enter") {
                    parent.onEvents([enter])
                }
                return false
            }
            let value = field.text ?? ""
            if value.isEmpty {
                if let enter = TouchInputMapper.key("Enter") {
                    parent.onEvents([enter])
                }
            } else {
                parent.onEvents(TouchKeyboardInput.events(for: value + "\n"))
            }
            field.text = ""
            parent.text = ""
            return false
        }
    }
}

final class DirectKeyboardTextField: UITextField {
    var directMode = true
    var onBackspace: (() -> Void)?

    override func deleteBackward() {
        if directMode {
            onBackspace?()
            return
        }
        super.deleteBackward()
    }
}
#endif
