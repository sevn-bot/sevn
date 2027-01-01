import Combine
import CoreImage
import CoreVideo
import Foundation
import SevnContracts
import SevnKit

public struct ComputerActivity: Equatable, Sendable {
    public let tool: String
    public let targetApp: String
    public let targetWindow: String
    public let status: String

    public init(tool: String, targetApp: String, targetWindow: String, status: String) {
        self.tool = tool
        self.targetApp = targetApp
        self.targetWindow = targetWindow
        self.status = status
    }
}

/// State for the Computer panel (plan 0075 D7, D8).
@MainActor
public final class ComputerModel: ObservableObject {
    public let session: Session
    public let botID: String
    public let media: (any ScreenVideoMedia)?
    let videoContext = CIContext()
    private let mediaOwner = UUID()
    private enum ErrorSource {
        case operation
        case snapshot
    }
    private var errorSource: ErrorSource?

    @Published public var sources: [ScreenSourceInfo] = []
    @Published public var selectedSource: ScreenSourceName = .host
    @Published public var sessionID: String?
    @Published public var expanded = false
    @Published public var controlOn = false
    @Published public var thumbnail: Data?
    @Published public var activity: ComputerActivity?
    @Published public var errorMessage: String?
    @Published public var liveVideoUnavailableMessage: String?
    @Published public var latestFrame: ScreenVideoFrame?

    private var openGeneration = 0
    private var cancellables: Set<AnyCancellable> = []
    /// The open view was in the session's list, so its absence means the host ended it.
    private var seenOnHost = false
    /// This client is ending the view itself, so its end is not a lost view.
    private var endingView = false
    private var pendingInput: [JSONObject] = []
    private var inputTask: Task<Void, Never>?

    public init(
        session: Session,
        botID: String,
        media: (any ScreenVideoMedia)? = nil
    ) {
        self.session = session
        self.botID = botID
        self.media = media
        session.$status
            .sink { [weak self] status in
                if status != .connected { self?.viewEnded(Self.disconnectedMessage) }
            }
            .store(in: &cancellables)
        session.$welcomeCount
            .dropFirst()
            .sink { [weak self] _ in self?.viewEnded(Self.disconnectedMessage) }
            .store(in: &cancellables)
        session.$screenSessions
            .sink { [weak self] active in self?.noteHostSessions(active) }
            .store(in: &cancellables)
    }

    private static let disconnectedMessage =
        "The screen view was disconnected. Expand to view it again."

    private func noteHostSessions(_ active: [String: JSONObject]) {
        guard let openID = sessionID else { return }
        if active[openID] != nil {
            seenOnHost = true
        } else if seenOnHost {
            viewEnded("The screen view ended. Expand to view it again.")
        }
    }

    /// The host no longer has this view: show that instead of a frozen picture in control.
    private func viewEnded(_ message: String) {
        guard sessionID != nil else { return }
        openGeneration &+= 1
        resetView()
        if !endingView { setError(message) }
    }

    public var currentSource: ScreenSourceInfo? {
        sources.first { $0.source == selectedSource }
    }

    /// Width/height ratio of the rendered video frame, nil before the first frame.
    public var videoAspectRatio: CGFloat? {
        guard let frame = latestFrame else { return nil }
        let width = CVPixelBufferGetWidth(frame.pixelBuffer)
        let height = CVPixelBufferGetHeight(frame.pixelBuffer)
        guard width > 0, height > 0 else { return nil }
        return CGFloat(width) / CGFloat(height)
    }

    public var permissionMessage: String? {
        guard let current = currentSource, !current.available else { return nil }
        if current.status == .needsPermission {
            let reason = current.reason ?? "Screen Recording permission is needed."
            return "\(reason) Open System Settings → Privacy & Security → Screen Recording and turn on sevn."
        }
        return current.reason ?? "This source is unavailable."
    }

    private func setError(_ message: String?, source: ErrorSource = .operation) {
        errorMessage = message
        errorSource = message == nil ? nil : source
    }

    private func refreshTransportAvailability() async {
        liveVideoUnavailableMessage = await session.connection.liveVideoUnavailableReason()
    }

    public func loadSources() async {
        do {
            let listed = try await session.calls.screenSources(botID: botID)
            sources = listed
            if !listed.contains(where: { $0.source == selectedSource }) {
                if let first = listed.first(where: { $0.available }) ?? listed.first {
                    selectedSource = first.source
                }
            }
            await refreshTransportAvailability()
            setError(nil)
        } catch {
            setError(error.localizedDescription)
        }
    }

    public func select(_ source: ScreenSourceName) async {
        if source == selectedSource { return }
        openGeneration &+= 1
        if expanded {
            let closed = await collapse()
            if !closed { return }
        }
        selectedSource = source
        thumbnail = nil
        setError(nil)
        await refreshSnapshot()
    }

    public func refreshSnapshot() async {
        await refreshTransportAvailability()
        guard let current = currentSource,
              current.available,
              !expanded,
              selectedSource != .browser else {
            return
        }
        do {
            let snapshot = try await session.calls.screenSnapshot(
                botID: botID,
                source: selectedSource
            )
            thumbnail = Data(base64Encoded: snapshot.data)
            if errorSource == .snapshot {
                setError(nil)
            }
        } catch {
            thumbnail = nil
            if errorSource == nil || errorSource == .snapshot {
                setError(error.localizedDescription, source: .snapshot)
            }
        }
    }

    /// Close a view on the host. A failing video link rejects the first call and the retry
    /// goes over the fallback connection. Never stop the bot here: closing a view must not
    /// cancel its work.
    private func closeHostSession(_ sessionID: String) async throws {
        do {
            _ = try await session.calls.screenClose(sessionID: sessionID)
        } catch {
            _ = try await session.calls.screenClose(sessionID: sessionID)
        }
    }

    private func resetView() {
        sessionID = nil
        expanded = false
        controlOn = false
        latestFrame = nil
        seenOnHost = false
        pendingInput.removeAll()
        media?.stop(owner: mediaOwner)
    }

    public func expand() async {
        guard let current = currentSource, current.available else { return }
        let source = selectedSource
        if source == .browser {
            setError("Browser source is shown on the web panel.")
            return
        }
        openGeneration &+= 1
        let generation = openGeneration
        await refreshTransportAvailability()
        guard openGeneration == generation,
              selectedSource == source,
              !Task.isCancelled else {
            return
        }
        if let reason = liveVideoUnavailableMessage {
            setError(reason)
            return
        }
        let welcome = session.welcomeCount
        do {
            let opened = try await session.calls.screenOpen(
                botID: botID,
                source: source,
                mode: .view
            )
            guard openGeneration == generation,
                  selectedSource == source,
                  !Task.isCancelled else {
                try? await closeHostSession(opened.session_id)
                return
            }
            guard session.status == .connected, session.welcomeCount == welcome else {
                setError(Self.disconnectedMessage)
                // The host may have opened it after the reconnect, and nothing here shows it.
                try? await closeHostSession(opened.session_id)
                return
            }
            sessionID = opened.session_id
            seenOnHost = session.screenSessions[opened.session_id] != nil
            expanded = true
            setError(nil)
            media?.start(owner: mediaOwner) { [weak self] frame in
                Task { @MainActor in
                    // A frame decoded before the view closed must not reappear after it.
                    guard let self, self.sessionID == opened.session_id else { return }
                    self.latestFrame = frame
                }
            }
        } catch {
            guard openGeneration == generation else { return }
            setError(error.localizedDescription)
            expanded = false
            sessionID = nil
        }
    }

    @discardableResult
    public func collapse() async -> Bool {
        openGeneration &+= 1
        guard let openID = sessionID else {
            resetView()
            return true
        }
        endingView = true
        defer { endingView = false }
        do {
            try await closeHostSession(openID)
        } catch {
            // The view can end on its own while the close is failing.
            if sessionID == nil { return true }
            setError(error.localizedDescription)
            return false
        }
        resetView()
        return true
    }

    public func toggleControl() async {
        guard let openID = sessionID else { return }
        do {
            let result = try await session.calls.screenControl(
                sessionID: openID,
                on: !controlOn
            )
            guard sessionID == openID else { return }
            controlOn = result.control
            if !controlOn { pendingInput.removeAll() }
            setError(nil)
        } catch {
            setError(error.localizedDescription)
        }
    }

    /// Send input in the order it happened. Pointer moves and scrolls that are still waiting
    /// merge, so a slow link never falls behind the pointer.
    public func enqueueInput(_ event: JSONObject) {
        guard sessionID != nil, controlOn else { return }
        if let last = pendingInput.last, let merged = Self.merge(last, event) {
            pendingInput[pendingInput.count - 1] = merged
        } else {
            pendingInput.append(event)
        }
        guard inputTask == nil else { return }
        inputTask = Task { @MainActor [weak self] in
            while let self, !self.pendingInput.isEmpty {
                await self.sendInput(self.pendingInput.removeFirst())
            }
            self?.inputTask = nil
        }
    }

    /// The host refuses a larger scroll delta in one event.
    private static let maxWheelDelta = 10_000.0

    private static func merge(_ last: JSONObject, _ next: JSONObject) -> JSONObject? {
        guard let kind = next["t"]?.stringValue, last["t"]?.stringValue == kind else {
            return nil
        }
        switch kind {
        case "move":
            return last["button"] == next["button"] ? next : nil
        case "wheel":
            var merged = next
            for axis in ["dx", "dy"] {
                let total = (last[axis]?.doubleValue ?? 0) + (next[axis]?.doubleValue ?? 0)
                merged[axis] = .double(min(maxWheelDelta, max(-maxWheelDelta, total)))
            }
            return merged
        default:
            return nil
        }
    }

    public func sendInput(_ event: JSONObject) async {
        guard let openID = sessionID, controlOn else { return }
        do {
            _ = try await session.calls.screenInput(sessionID: openID, event: event)
            setError(nil)
        } catch {
            setError(error.localizedDescription)
        }
    }

    public func stopBot() async {
        openGeneration &+= 1
        let viewID = sessionID
        endingView = true
        defer { endingView = false }
        do {
            _ = try await session.calls.screenStopBot(
                botID: botID,
                sessionID: viewID
            )
            activity = nil
            controlOn = false
            if sessionID != nil || expanded {
                resetView()
            }
            setError(nil)
        } catch {
            // The host ends the view before it reports that a turn could not be stopped.
            let message = error.localizedDescription
            if let openID = viewID {
                resetView()
                try? await closeHostSession(openID)
            }
            setError(message)
        }
    }

    public func updateActivity(_ data: JSONObject?) {
        guard let data else {
            if activity != nil { activity = nil }
            return
        }
        if let botID = data["bot_id"]?.stringValue, botID != self.botID {
            return
        }
        let next = ComputerActivity(
            tool: data["tool"]?.stringValue ?? "",
            targetApp: data["target_app"]?.stringValue ?? "",
            targetWindow: data["target_window"]?.stringValue ?? "",
            status: data["result_status"]?.stringValue ?? ""
        )
        // The activity publisher is a computed eraseToAnyPublisher(); SwiftUI's onReceive
        // re-subscribes on each body render and receives the current value. Publishing an
        // identical assignment here would loop the Computer panel forever.
        if activity != next { activity = next }
    }
}
