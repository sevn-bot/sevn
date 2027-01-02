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

/// Maps a point on the video view through the fitted image rectangle, zoom and pan.
public struct TouchVideoGeometry: Equatable, Sendable {
    public let viewSize: CGSize
    public let aspectRatio: CGFloat
    public let zoom: CGFloat
    public let pan: CGSize

    public init(
        viewSize: CGSize,
        aspectRatio: CGFloat,
        zoom: CGFloat = 1,
        pan: CGSize = .zero
    ) {
        self.viewSize = viewSize
        self.aspectRatio = aspectRatio.isFinite && aspectRatio > 0 ? aspectRatio : 1
        self.zoom = min(4, max(1, zoom.isFinite ? zoom : 1))
        self.pan = CGSize(
            width: pan.width.isFinite ? pan.width : 0,
            height: pan.height.isFinite ? pan.height : 0
        )
    }

    /// The unzoomed, centered `scaledToFit` image rectangle inside the view.
    public var fittedRect: CGRect {
        guard viewSize.width > 0, viewSize.height > 0 else { return .zero }
        let viewAspect = viewSize.width / viewSize.height
        let size: CGSize
        if viewAspect > aspectRatio {
            size = CGSize(width: viewSize.height * aspectRatio, height: viewSize.height)
        } else {
            size = CGSize(width: viewSize.width, height: viewSize.width / aspectRatio)
        }
        return CGRect(
            x: (viewSize.width - size.width) / 2,
            y: (viewSize.height - size.height) / 2,
            width: size.width,
            height: size.height
        )
    }

    /// Normalized image coordinates, or nil when the point is on a bar/outside the image.
    public func normalized(point: CGPoint) -> CGPoint? {
        guard point.x.isFinite, point.y.isFinite,
              viewSize.width > 0, viewSize.height > 0 else {
            return nil
        }
        let fitted = fittedRect
        let center = CGPoint(x: viewSize.width / 2, y: viewSize.height / 2)
        // Inverse of scaleEffect(zoom) followed by offset(pan), centered in the view.
        let unzoomed = CGPoint(
            x: (point.x - center.x - pan.width) / zoom + center.x,
            y: (point.y - center.y - pan.height) / zoom + center.y
        )
        guard fitted.contains(unzoomed) else { return nil }
        return CGPoint(
            x: (unzoomed.x - fitted.minX) / fitted.width,
            y: (unzoomed.y - fitted.minY) / fitted.height
        )
    }
}

/// Zoom and pan state shared by pinch, pan and double-tap gestures.
public struct TouchViewportState: Equatable, Sendable {
    public private(set) var zoom: CGFloat = 1
    public private(set) var pan: CGSize = .zero
    public static let maxZoom: CGFloat = 4

    public init() {}

    public var isZoomed: Bool { zoom > 1.001 }

    public mutating func setPinch(
        scale: CGFloat,
        baseZoom: CGFloat,
        viewSize: CGSize,
        aspectRatio: CGFloat
    ) {
        let next = min(Self.maxZoom, max(1, baseZoom * max(0, scale)))
        zoom = next
        clampPan(viewSize: viewSize, aspectRatio: aspectRatio)
    }

    public mutating func panBy(_ delta: CGSize, viewSize: CGSize, aspectRatio: CGFloat) {
        guard isZoomed else {
            pan = .zero
            return
        }
        pan = CGSize(width: pan.width + delta.width, height: pan.height + delta.height)
        clampPan(viewSize: viewSize, aspectRatio: aspectRatio)
    }

    public mutating func reset() {
        zoom = 1
        pan = .zero
    }

    private mutating func clampPan(viewSize: CGSize, aspectRatio: CGFloat) {
        guard isZoomed else {
            pan = .zero
            return
        }
        let geometry = TouchVideoGeometry(viewSize: viewSize, aspectRatio: aspectRatio, zoom: 1)
        let fitted = geometry.fittedRect.size
        let scaled = CGSize(width: fitted.width * zoom, height: fitted.height * zoom)
        let maxX = max(0, (scaled.width - viewSize.width) / 2)
        let maxY = max(0, (scaled.height - viewSize.height) / 2)
        pan = CGSize(
            width: min(maxX, max(-maxX, pan.width)),
            height: min(maxY, max(-maxY, pan.height))
        )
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

    public static func normalized(
        point: CGPoint,
        in size: CGSize,
        aspectRatio: CGFloat,
        zoom: CGFloat = 1,
        pan: CGSize = .zero
    ) -> CGPoint? {
        TouchVideoGeometry(
            viewSize: size,
            aspectRatio: aspectRatio,
            zoom: zoom,
            pan: pan
        ).normalized(point: point)
    }

    public static func tap(
        at point: CGPoint,
        in size: CGSize,
        clickCount: Int = 1
    ) -> [JSONObject] {
        guard let normalized = normalized(point: point, in: size) else { return [] }
        return tapEvents(at: normalized, clickCount: clickCount)
    }

    /// A tap on the displayed video only; black bars return no events.
    public static func tap(
        at point: CGPoint,
        in size: CGSize,
        aspectRatio: CGFloat,
        zoom: CGFloat = 1,
        pan: CGSize = .zero,
        clickCount: Int = 1
    ) -> [JSONObject] {
        guard let normalized = normalized(
            point: point,
            in: size,
            aspectRatio: aspectRatio,
            zoom: zoom,
            pan: pan
        ) else { return [] }
        return tapEvents(at: normalized, clickCount: clickCount)
    }

    private static func tapEvents(at normalized: CGPoint, clickCount: Int) -> [JSONObject] {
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
        return longPressEvents(at: normalized)
    }

    public static func longPress(
        at point: CGPoint,
        in size: CGSize,
        aspectRatio: CGFloat,
        zoom: CGFloat = 1,
        pan: CGSize = .zero
    ) -> [JSONObject] {
        guard let normalized = normalized(
            point: point,
            in: size,
            aspectRatio: aspectRatio,
            zoom: zoom,
            pan: pan
        ) else { return [] }
        return longPressEvents(at: normalized)
    }

    private static func longPressEvents(at normalized: CGPoint) -> [JSONObject] {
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
        return scrollEvent(normalized: normalized, deltaX: deltaX, deltaY: deltaY)
    }

    private static func scrollEvent(
        normalized: CGPoint,
        deltaX: CGFloat,
        deltaY: CGFloat
    ) -> JSONObject {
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

    /// Natural touch scrolling: dragging a finger up (negative dy) scrolls content down.
    public static func twoFingerScroll(
        translation: CGSize,
        at point: CGPoint,
        in size: CGSize
    ) -> JSONObject? {
        scroll(
            deltaX: -translation.width,
            deltaY: -translation.height,
            at: point,
            in: size
        )
    }

    public static func twoFingerScroll(
        translation: CGSize,
        at point: CGPoint,
        in size: CGSize,
        aspectRatio: CGFloat,
        zoom: CGFloat = 1,
        pan: CGSize = .zero
    ) -> JSONObject? {
        guard let normalized = normalized(
            point: point,
            in: size,
            aspectRatio: aspectRatio,
            zoom: zoom,
            pan: pan
        ) else { return nil }
        return scrollEvent(
            normalized: normalized,
            deltaX: -translation.width,
            deltaY: -translation.height
        )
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

/// The keyboard button's text field: plain text goes as `text`, newlines/tabs and
/// backspace as `key` events.
public enum TouchKeyboardInput {
    public static let backspace = TouchInputMapper.key("Backspace")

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
