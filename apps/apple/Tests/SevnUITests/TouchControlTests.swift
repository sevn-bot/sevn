import CoreGraphics
import SevnContracts
import SwiftUI
@testable import SevnUI
import XCTest

final class TouchControlTests: XCTestCase {
    func testTapMapsToNormalizedClick() throws {
        let events = TouchInputMapper.tap(
            at: CGPoint(x: 50, y: 25),
            in: CGSize(width: 100, height: 100)
        )
        XCTAssertEqual(events.count, 2)
        XCTAssertEqual(events[0]["t"]?.stringValue, "down")
        XCTAssertEqual(events[1]["t"]?.stringValue, "up")
        XCTAssertEqual(events[0]["x"]?.doubleValue ?? -1, 0.5, accuracy: 0.0001)
        XCTAssertEqual(events[0]["y"]?.doubleValue ?? -1, 0.25, accuracy: 0.0001)
        XCTAssertEqual(events[0]["button"]?.intValue, 0)
        XCTAssertEqual(events[0]["click_count"]?.intValue, 1)
        // Points outside the video are clamped, never sent out of range.
        let edge = TouchInputMapper.tap(
            at: CGPoint(x: 200, y: -30),
            in: CGSize(width: 100, height: 100)
        )
        XCTAssertEqual(edge[0]["x"]?.doubleValue, 1)
        XCTAssertEqual(edge[0]["y"]?.doubleValue, 0)
        // A zero-sized surface refuses the gesture.
        XCTAssertTrue(TouchInputMapper.tap(at: .zero, in: .zero).isEmpty)
        // Long press is a right click.
        let right = TouchInputMapper.longPress(
            at: CGPoint(x: 10, y: 20),
            in: CGSize(width: 100, height: 100)
        )
        XCTAssertEqual(right.first?["button"]?.intValue, 2)
        XCTAssertEqual(right.first?["t"]?.stringValue, "down")
    }

    func testTwoFingerScroll() throws {
        let event = try XCTUnwrap(TouchInputMapper.twoFingerScroll(
            translation: CGSize(width: 12, height: 34),
            at: CGPoint(x: 25, y: 75),
            in: CGSize(width: 100, height: 100)
        ))
        XCTAssertEqual(event["t"]?.stringValue, "wheel")
        XCTAssertEqual(event["x"]?.doubleValue ?? -1, 0.25, accuracy: 0.0001)
        XCTAssertEqual(event["y"]?.doubleValue ?? -1, 0.75, accuracy: 0.0001)
        // Natural touch scrolling: dragging up (negative translation) scrolls down.
        XCTAssertEqual(event["dx"]?.doubleValue ?? 1, -12, accuracy: 0.0001)
        XCTAssertEqual(event["dy"]?.doubleValue ?? -1, -34, accuracy: 0.0001)
        let dragUp = try XCTUnwrap(TouchInputMapper.twoFingerScroll(
            translation: CGSize(width: 0, height: -60),
            at: CGPoint(x: 50, y: 50),
            in: CGSize(width: 100, height: 100)
        ))
        XCTAssertEqual(dragUp["dy"]?.doubleValue ?? 0, 60, accuracy: 0.0001)
        let scroll = try XCTUnwrap(TouchInputMapper.scroll(
            deltaX: -4,
            deltaY: -20,
            at: CGPoint(x: 10, y: 10),
            in: CGSize(width: 100, height: 100)
        ))
        XCTAssertEqual(scroll["dy"]?.doubleValue ?? 0, -20, accuracy: 0.0001)
        XCTAssertEqual(scroll["dx"]?.doubleValue ?? 0, -4, accuracy: 0.0001)
    }

    func testKeyboardButtonSendsText() throws {
        let text = try XCTUnwrap(TouchInputMapper.text("hello"))
        XCTAssertEqual(text["t"]?.stringValue, "text")
        XCTAssertEqual(text["text"]?.stringValue, "hello")
        XCTAssertNil(TouchInputMapper.text(""))
        let key = try XCTUnwrap(TouchInputMapper.key("Enter"))
        XCTAssertEqual(key["t"]?.stringValue, "key")
        XCTAssertEqual(key["key"]?.stringValue, "Enter")
        XCTAssertEqual(key["mods"]?.arrayValue?.count, 0)
        XCTAssertNil(TouchInputMapper.key("Enter", mods: ["bogus"]))
        let events = TouchKeyboardInput.events(for: "hello\nworld")
        XCTAssertEqual(events.count, 3)
        XCTAssertEqual(events[0]["text"]?.stringValue, "hello")
        XCTAssertEqual(events[1]["t"]?.stringValue, "key")
        XCTAssertEqual(events[1]["key"]?.stringValue, "Enter")
        XCTAssertEqual(events[2]["text"]?.stringValue, "world")
    }

    func testTrackpadRelativeMode() throws {
        var state = TrackpadState()
        let first = try XCTUnwrap(state.move(deltaX: 0.1, deltaY: -0.2))
        XCTAssertEqual(first["t"]?.stringValue, "move")
        XCTAssertEqual(first["x"]?.doubleValue ?? -1, 0.6, accuracy: 0.0001)
        XCTAssertEqual(first["y"]?.doubleValue ?? -1, 0.3, accuracy: 0.0001)
        // Movement clamps to the screen edges.
        _ = state.move(deltaX: 10, deltaY: -10)
        XCTAssertEqual(state.position.x, 1, accuracy: 0.0001)
        XCTAssertEqual(state.position.y, 0, accuracy: 0.0001)
        // Tap-to-click clicks at the trackpad pointer, relative to the last move.
        let click = state.click()
        XCTAssertEqual(click.count, 2)
        XCTAssertEqual(click[0]["t"]?.stringValue, "down")
        XCTAssertEqual(click[0]["x"]?.doubleValue, 1)
        XCTAssertEqual(click[0]["y"]?.doubleValue, 0)
        XCTAssertEqual(click[0]["click_count"]?.intValue, 1)
        XCTAssertEqual(click[1]["t"]?.stringValue, "up")
    }

    func testVideoGeometryIgnoresBarsAndMapsZoomAndPan() throws {
        // 16:9 video in a 100x100 view has 21.875pt bars above and below.
        let size = CGSize(width: 100, height: 100)
        let aspect: CGFloat = 16.0 / 9.0
        let geometry = TouchVideoGeometry(viewSize: size, aspectRatio: aspect)
        XCTAssertEqual(geometry.fittedRect.minY, 21.875, accuracy: 0.0001)
        XCTAssertEqual(geometry.fittedRect.height, 56.25, accuracy: 0.0001)
        XCTAssertNil(geometry.normalized(point: CGPoint(x: 50, y: 5)))
        XCTAssertNil(geometry.normalized(point: CGPoint(x: 50, y: 95)))
        let center = try XCTUnwrap(geometry.normalized(point: CGPoint(x: 50, y: 50)))
        XCTAssertEqual(center.x, 0.5, accuracy: 0.0001)
        XCTAssertEqual(center.y, 0.5, accuracy: 0.0001)
        XCTAssertTrue(TouchInputMapper.tap(
            at: CGPoint(x: 50, y: 5),
            in: size,
            aspectRatio: aspect
        ).isEmpty, "taps on black bars are ignored")
        // Zoomed 2x: a point halfway to the edge maps back through the zoom.
        let zoomed = try XCTUnwrap(TouchInputMapper.normalized(
            point: CGPoint(x: 75, y: 50),
            in: size,
            aspectRatio: aspect,
            zoom: 2
        ))
        XCTAssertEqual(zoomed.x, 0.625, accuracy: 0.0001)
        XCTAssertEqual(zoomed.y, 0.5, accuracy: 0.0001)
        // Panning shifts the mapping and stays clamped while zoomed.
        var viewport = TouchViewportState()
        XCTAssertFalse(viewport.isZoomed)
        viewport.setPinch(scale: 2, baseZoom: 1, viewSize: size, aspectRatio: aspect)
        XCTAssertEqual(viewport.zoom, 2, accuracy: 0.0001)
        viewport.setPinch(scale: 1.5, baseZoom: 2, viewSize: size, aspectRatio: aspect)
        XCTAssertEqual(viewport.zoom, 3, accuracy: 0.0001)
        viewport.panBy(CGSize(width: 10, height: 0), viewSize: size, aspectRatio: aspect)
        XCTAssertEqual(viewport.pan.width, 10, accuracy: 0.0001)
        let panned = try XCTUnwrap(TouchInputMapper.normalized(
            point: CGPoint(x: 60, y: 50),
            in: size,
            aspectRatio: aspect,
            zoom: viewport.zoom,
            pan: viewport.pan
        ))
        XCTAssertEqual(panned.x, 0.5, accuracy: 0.0001)
    }

    func testDoubleClickAndBackspaceEvents() throws {
        let double = TouchInputMapper.tap(
            at: CGPoint(x: 50, y: 50),
            in: CGSize(width: 100, height: 100),
            clickCount: 2
        )
        XCTAssertEqual(double.count, 2)
        XCTAssertEqual(double[0]["click_count"]?.intValue, 2)
        XCTAssertEqual(double[1]["click_count"]?.intValue, 2)
        let backspace = try XCTUnwrap(TouchKeyboardInput.backspace)
        XCTAssertEqual(backspace["t"]?.stringValue, "key")
        XCTAssertEqual(backspace["key"]?.stringValue, "Backspace")
        let clicks = TrackpadState().click(clickCount: 2)
        XCTAssertEqual(clicks.first?["click_count"]?.intValue, 2)
    }

    #if os(iOS)
    @MainActor
    func testTouchSurfaceWiresDoubleTapAndBackspace() async throws {
        let surface = TouchSurfaceView()
        let tapCounts = (surface.gestureRecognizers ?? [])
            .compactMap { $0 as? UITapGestureRecognizer }
            .map(\.numberOfTapsRequired)
        XCTAssertTrue(tapCounts.contains(2), "double tap sends click_count 2")
        let field = DirectKeyboardTextField()
        var backspaces = 0
        field.onBackspace = { backspaces += 1 }
        field.deleteBackward()
        XCTAssertEqual(backspaces, 1)
        XCTAssertEqual(TouchKeyboardInput.backspace?["key"]?.stringValue, "Backspace")
    }

    @MainActor
    func testTrackpadKeyboardSendsTypedTextOnlyOnReturn() throws {
        final class EventsBox: @unchecked Sendable {
            var events: [JSONObject] = []
        }
        let box = EventsBox()
        var text = ""
        let binding = Binding(get: { text }, set: { text = $0 })
        let parent = TouchKeyboardField(
            text: binding,
            trackpadMode: true,
            onEvents: { box.events.append(contentsOf: $0) }
        )
        let coordinator = parent.makeCoordinator()
        let field = DirectKeyboardTextField()
        field.directMode = false
        field.delegate = coordinator
        let allowed = coordinator.textField(
            field,
            shouldChangeCharactersIn: NSRange(location: 0, length: 0),
            replacementString: "hi"
        )
        XCTAssertTrue(allowed)
        field.text = "hi"
        coordinator.editingChanged(field)
        XCTAssertEqual(text, "hi")
        XCTAssertTrue(box.events.isEmpty, "typing in trackpad mode must not send per keystroke")
        XCTAssertFalse(coordinator.textFieldShouldReturn(field))
        XCTAssertEqual(box.events.map { $0["t"]?.stringValue }, ["text", "key"])
        XCTAssertEqual(box.events.first?["text"]?.stringValue, "hi")
        XCTAssertEqual(box.events.last?["key"]?.stringValue, "Enter")
        XCTAssertEqual(text, "")
    }
    #endif

    func testControlRequiresOwner() throws {
        XCTAssertFalse(TouchControlGate(scope: "member", controlEnabled: true).canControl)
        XCTAssertFalse(TouchControlGate(scope: "read_only", controlEnabled: true).canControl)
        XCTAssertFalse(TouchControlGate(scope: nil, controlEnabled: true).canControl)
        XCTAssertFalse(TouchControlGate(scope: "owner", controlEnabled: false).canControl)
        XCTAssertTrue(TouchControlGate(scope: "owner", controlEnabled: true).canControl)
    }
}
