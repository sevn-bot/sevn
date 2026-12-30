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

    public init(
        session: Session,
        botID: String,
        media: (any ScreenVideoMedia)? = nil
    ) {
        self.session = session
        self.botID = botID
        self.media = media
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
            sessionID = opened.session_id
            expanded = true
            setError(nil)
            media?.start(owner: mediaOwner) { [weak self] frame in
                Task { @MainActor in
                    self?.latestFrame = frame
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
            expanded = false
            controlOn = false
            latestFrame = nil
            media?.stop(owner: mediaOwner)
            return true
        }
        do {
            try await closeHostSession(openID)
        } catch {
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
            controlOn = result.control
            setError(nil)
        } catch {
            setError(error.localizedDescription)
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
        do {
            _ = try await session.calls.screenStopBot(
                botID: botID,
                sessionID: sessionID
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
            if let openID = sessionID {
                resetView()
                try? await closeHostSession(openID)
            }
            setError(message)
        }
    }

    public func updateActivity(_ data: JSONObject?) {
        guard let data else {
            activity = nil
            return
        }
        if let botID = data["bot_id"]?.stringValue, botID != self.botID {
            return
        }
        activity = ComputerActivity(
            tool: data["tool"]?.stringValue ?? "",
            targetApp: data["target_app"]?.stringValue ?? "",
            targetWindow: data["target_window"]?.stringValue ?? "",
            status: data["result_status"]?.stringValue ?? ""
        )
    }
}
