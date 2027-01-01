import CoreGraphics
import SevnContracts
import SevnUI
import XCTest

final class TouchControlTests: XCTestCase {
    func testTapMapsToNormalizedClick() throws {
        try redGate("W4")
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
        try redGate("W4")
        let event = try XCTUnwrap(TouchInputMapper.twoFingerScroll(
            translation: CGSize(width: 12, height: 34),
            at: CGPoint(x: 25, y: 75),
            in: CGSize(width: 100, height: 100)
        ))
        XCTAssertEqual(event["t"]?.stringValue, "wheel")
        XCTAssertEqual(event["x"]?.doubleValue ?? -1, 0.25, accuracy: 0.0001)
        XCTAssertEqual(event["y"]?.doubleValue ?? -1, 0.75, accuracy: 0.0001)
        // DOM scroll signs: positive dy scrolls down, negative scrolls up.
        XCTAssertEqual(event["dx"]?.doubleValue ?? -1, 12, accuracy: 0.0001)
        XCTAssertEqual(event["dy"]?.doubleValue ?? -1, 34, accuracy: 0.0001)
        let up = try XCTUnwrap(TouchInputMapper.scroll(
            deltaX: -4,
            deltaY: -20,
            at: CGPoint(x: 10, y: 10),
            in: CGSize(width: 100, height: 100)
        ))
        XCTAssertEqual(up["dy"]?.doubleValue ?? 0, -20, accuracy: 0.0001)
        XCTAssertEqual(up["dx"]?.doubleValue ?? 0, -4, accuracy: 0.0001)
    }

    func testKeyboardButtonSendsText() throws {
        try redGate("W4")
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
        try redGate("W4")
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

    func testControlRequiresOwner() throws {
        try redGate("W4")
        XCTAssertFalse(TouchControlGate(scope: "member", controlEnabled: true).canControl)
        XCTAssertFalse(TouchControlGate(scope: "read_only", controlEnabled: true).canControl)
        XCTAssertFalse(TouchControlGate(scope: nil, controlEnabled: true).canControl)
        XCTAssertFalse(TouchControlGate(scope: "owner", controlEnabled: false).canControl)
        XCTAssertTrue(TouchControlGate(scope: "owner", controlEnabled: true).canControl)
    }
}
