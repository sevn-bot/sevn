import CoreGraphics
import Foundation
import SevnContracts

/// Owner-only gate for Computer control (plan 0075 D1, plan 0090 D7).
public struct TouchControlGate: Equatable, Sendable {
    public let scope: String?
    public let controlEnabled: Bool

    public init(scope: String?, controlEnabled: Bool) {
        self.scope = scope
        self.controlEnabled = controlEnabled
    }

    public var canControl: Bool {
        scope == "owner" && controlEnabled
    }
}

/// Maps iOS touch gestures to the existing `screen.input` contract (plan 0090 D7).
public struct TouchInputMapper: Sendable {
    public init() {}

    public static func normalized(point: CGPoint, in size: CGSize) -> CGPoint? {
        guard size.width > 0, size.height > 0,
              point.x.isFinite, point.y.isFinite else {
            return nil
        }
        let x = min(1, max(0, point.x / size.width))
        let y = min(1, max(0, point.y / size.height))
        return CGPoint(x: x, y: y)
    }

    public static func tap(
        at point: CGPoint,
        in size: CGSize,
        clickCount: Int = 1
    ) -> [JSONObject] {
        guard let normalized = normalized(point: point, in: size) else { return [] }
        let count = min(3, max(1, clickCount))
        let down: JSONObject = [
            "t": .string("down"),
            "x": .double(Double(normalized.x)),
            "y": .double(Double(normalized.y)),
            "button": .int(0),
            "click_count": .int(count),
        ]
        var up = down
        up["t"] = .string("up")
        return [down, up]
    }

    public static func longPress(at point: CGPoint, in size: CGSize) -> [JSONObject] {
        guard let normalized = normalized(point: point, in: size) else { return [] }
        let down: JSONObject = [
            "t": .string("down"),
            "x": .double(Double(normalized.x)),
            "y": .double(Double(normalized.y)),
            "button": .int(2),
            "click_count": .int(1),
        ]
        var up = down
        up["t"] = .string("up")
        return [down, up]
    }

    /// Two-finger drag scrolls; DOM pixels, positive dy is down and positive dx is right.
    public static func scroll(
        deltaX: CGFloat,
        deltaY: CGFloat,
        at point: CGPoint,
        in size: CGSize
    ) -> JSONObject? {
        guard let normalized = normalized(point: point, in: size),
              deltaX.isFinite, deltaY.isFinite else {
            return nil
        }
        let dx = min(10_000, max(-10_000, Double(deltaX)))
        let dy = min(10_000, max(-10_000, Double(deltaY)))
        return [
            "t": .string("wheel"),
            "x": .double(Double(normalized.x)),
            "y": .double(Double(normalized.y)),
            "dx": .double(dx),
            "dy": .double(dy),
        ]
    }

    public static func twoFingerScroll(
        translation: CGSize,
        at point: CGPoint,
        in size: CGSize
    ) -> JSONObject? {
        scroll(deltaX: translation.width, deltaY: translation.height, at: point, in: size)
    }

    public static func text(_ value: String) -> JSONObject? {
        guard !value.isEmpty, value.count <= 10_000 else { return nil }
        return ["t": .string("text"), "text": .string(value)]
    }

    public static func key(_ key: String, mods: [String] = []) -> JSONObject? {
        guard !key.isEmpty, key.count <= 32 else { return nil }
        let allowedMods: Set<String> = ["meta", "ctrl", "alt", "shift"]
        guard mods.allSatisfy({ allowedMods.contains($0) }) else { return nil }
        return [
            "t": .string("key"),
            "key": .string(key),
            "mods": .array(mods.map { .string($0) }),
        ]
    }
}

/// The keyboard button's text field: plain text goes as `text`, newlines/tabs as `key`.
public enum TouchKeyboardInput {
    public static func events(for input: String) -> [JSONObject] {
        guard !input.isEmpty else { return [] }
        var events: [JSONObject] = []
        var buffer = ""
        func flush() {
            if let event = TouchInputMapper.text(buffer) {
                events.append(event)
            }
            buffer = ""
        }
        for character in input {
            switch character {
            case "\n":
                flush()
                if let event = TouchInputMapper.key("Enter") { events.append(event) }
            case "\t":
                flush()
                if let event = TouchInputMapper.key("Tab") { events.append(event) }
            default:
                buffer.append(character)
            }
        }
        flush()
        return events
    }
}

/// Trackpad mode: a relative pointer with tap-to-click (D7).
public struct TrackpadState: Equatable, Sendable {
    public private(set) var position: CGPoint

    public init(position: CGPoint = CGPoint(x: 0.5, y: 0.5)) {
        self.position = CGPoint(
            x: min(1, max(0, position.x)),
            y: min(1, max(0, position.y))
        )
    }

    public mutating func move(
        deltaX: CGFloat,
        deltaY: CGFloat,
        sensitivity: CGFloat = 1.0
    ) -> JSONObject? {
        guard deltaX.isFinite, deltaY.isFinite, sensitivity.isFinite else { return nil }
        position = CGPoint(
            x: min(1, max(0, position.x + deltaX * sensitivity)),
            y: min(1, max(0, position.y + deltaY * sensitivity))
        )
        return [
            "t": .string("move"),
            "x": .double(Double(position.x)),
            "y": .double(Double(position.y)),
            "button": .int(0),
        ]
    }

    public func click(clickCount: Int = 1) -> [JSONObject] {
        let count = min(3, max(1, clickCount))
        let down: JSONObject = [
            "t": .string("down"),
            "x": .double(Double(position.x)),
            "y": .double(Double(position.y)),
            "button": .int(0),
            "click_count": .int(count),
        ]
        var up = down
        up["t"] = .string("up")
        return [down, up]
    }
}
