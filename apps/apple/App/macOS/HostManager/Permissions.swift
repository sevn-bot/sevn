import AppKit
import ApplicationServices
import Combine
import CoreGraphics
import Foundation
import SevnUI
import SwiftUI

public enum PermissionState: String, Equatable, Sendable {
    case notDetermined = "not_determined"
    case granted
    case denied
}

public enum PermissionKind: String, Equatable, Sendable, CaseIterable {
    case screenRecording
    case accessibility

    public var title: String {
        switch self {
        case .screenRecording: return "Screen Recording"
        case .accessibility: return "Accessibility"
        }
    }
}

public struct PermissionSnapshot: Equatable, Sendable {
    public var screenRecording: PermissionState
    public var accessibility: PermissionState
    public var doctor: String?

    public init(
        screenRecording: PermissionState,
        accessibility: PermissionState,
        doctor: String? = nil
    ) {
        self.screenRecording = screenRecording
        self.accessibility = accessibility
        self.doctor = doctor
    }
}

public protocol PermissionChecking: AnyObject {
    func state() -> PermissionSnapshot
    func request(_ kind: PermissionKind)
    func openSettings(_ kind: PermissionKind)
}

/// D9: real preflight via CGPreflightScreenCaptureAccess and AXIsProcessTrusted.
public final class SystemPermissionChecker: PermissionChecking {
    public static let screenRecordingRequestedKey =
        "bot.sevn.app.permission.screenRecording.requested"
    public static let accessibilityRequestedKey =
        "bot.sevn.app.permission.accessibility.requested"

    private let defaults: UserDefaults
    private let preflightScreenRecording: () -> Bool
    private let requestScreenRecording: () -> Bool
    private let accessibilityTrusted: () -> Bool

    public init(
        defaults: UserDefaults = .standard,
        preflightScreenRecording: @escaping () -> Bool = { CGPreflightScreenCaptureAccess() },
        requestScreenRecording: @escaping () -> Bool = { CGRequestScreenCaptureAccess() },
        accessibilityTrusted: @escaping () -> Bool = { AXIsProcessTrusted() }
    ) {
        self.defaults = defaults
        self.preflightScreenRecording = preflightScreenRecording
        self.requestScreenRecording = requestScreenRecording
        self.accessibilityTrusted = accessibilityTrusted
    }

    public func state() -> PermissionSnapshot {
        let screenRecording: PermissionState
        if preflightScreenRecording() {
            screenRecording = .granted
        } else if defaults.bool(forKey: Self.screenRecordingRequestedKey) {
            screenRecording = .denied
        } else {
            screenRecording = .notDetermined
        }
        let accessibility: PermissionState
        if accessibilityTrusted() {
            accessibility = .granted
        } else if defaults.bool(forKey: Self.accessibilityRequestedKey) {
            accessibility = .denied
        } else {
            accessibility = .notDetermined
        }
        return PermissionSnapshot(
            screenRecording: screenRecording,
            accessibility: accessibility
        )
    }

    public func request(_ kind: PermissionKind) {
        switch kind {
        case .screenRecording:
            defaults.set(true, forKey: Self.screenRecordingRequestedKey)
            _ = requestScreenRecording()
        case .accessibility:
            defaults.set(true, forKey: Self.accessibilityRequestedKey)
            let options: [String: Bool] = ["AXTrustedCheckOptionPrompt": true]
            AXIsProcessTrustedWithOptions(options as CFDictionary)
        }
    }

    public func openSettings(_ kind: PermissionKind) {
        let anchor: String
        switch kind {
        case .screenRecording:
            anchor = "Privacy_ScreenCapture"
        case .accessibility:
            anchor = "Privacy_Accessibility"
        }
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?\(anchor)") {
            NSWorkspace.shared.open(url)
        }
    }
}

/// D9 permissions guide state: not_determined -> request -> granted / denied, re-checked
/// every 30 s while the pane is open and on app activation.
@MainActor
public final class PermissionsModel: ObservableObject {
    public let checker: any PermissionChecking
    public let checkInterval: Duration
    @Published public private(set) var snapshot: PermissionSnapshot
    @Published public private(set) var lastCheckedAt: Date

    private var monitorTask: Task<Void, Never>?

    public init(
        checker: any PermissionChecking = SystemPermissionChecker(),
        checkInterval: Duration = .seconds(30),
        now: @escaping () -> Date = Date.init
    ) {
        self.checker = checker
        self.checkInterval = checkInterval
        self.snapshot = checker.state()
        self.lastCheckedAt = now()
    }

    public func state(for kind: PermissionKind) -> PermissionState {
        switch kind {
        case .screenRecording: return snapshot.screenRecording
        case .accessibility: return snapshot.accessibility
        }
    }

    public func refresh() {
        snapshot = checker.state()
        lastCheckedAt = Date()
    }

    public func checkAgain() {
        refresh()
    }

    public func request(_ kind: PermissionKind) {
        checker.request(kind)
        refresh()
    }

    public func openSystemSettings(_ kind: PermissionKind) {
        checker.openSettings(kind)
        refresh()
    }

    public func steps(for kind: PermissionKind) -> String {
        switch kind {
        case .screenRecording:
            return "Open System Settings → Privacy & Security → Screen Recording and turn on sevn."
        case .accessibility:
            return "Open System Settings → Privacy & Security → Accessibility and turn on sevn."
        }
    }

    public func startMonitoring() {
        monitorTask?.cancel()
        monitorTask = Task { [weak self] in
            while !Task.isCancelled {
                guard let self else { return }
                try? await Task.sleep(for: self.checkInterval)
                if Task.isCancelled { return }
                self.refresh()
            }
        }
    }

    public func stopMonitoring() {
        monitorTask?.cancel()
        monitorTask = nil
    }
}

public struct PermissionsGuideView: View {
    @ObservedObject public var model: PermissionsModel

    public init(model: PermissionsModel) {
        self.model = model
    }

    public var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: SevnBrand.Spacing.lg) {
                Text("Permissions")
                    .font(.title2)
                    .foregroundStyle(SevnBrand.bodyText)
                Text("Bots only see the screen or control apps after you grant these in System Settings.")
                    .foregroundStyle(SevnBrand.mutedText)
                ForEach(PermissionKind.allCases, id: \.rawValue) { kind in
                    PermissionRow(model: model, kind: kind)
                }
            }
            .padding(SevnBrand.Spacing.lg)
        }
        .onAppear {
            model.refresh()
            model.startMonitoring()
        }
        .onDisappear { model.stopMonitoring() }
    }
}

private struct PermissionRow: View {
    @ObservedObject var model: PermissionsModel
    let kind: PermissionKind

    var body: some View {
        VStack(alignment: .leading, spacing: SevnBrand.Spacing.sm) {
            HStack {
                Text(kind.title)
                    .font(.headline)
                    .foregroundStyle(SevnBrand.bodyText)
                Spacer()
                Text(label)
                    .font(.caption)
                    .foregroundStyle(SevnBrand.mutedText)
            }
            if state == .denied {
                Text(model.steps(for: kind))
                    .font(.caption)
                    .foregroundStyle(SevnBrand.mutedText)
            }
            HStack(spacing: SevnBrand.Spacing.sm) {
                if state == .notDetermined {
                    Button("Request") { model.request(kind) }
                }
                Button("Open System Settings") { model.openSystemSettings(kind) }
                Button("Check again") { model.checkAgain() }
            }
        }
        .padding(SevnBrand.Spacing.md)
        .background(SevnBrand.surfaceRaised)
        .clipShape(RoundedRectangle(cornerRadius: SevnBrand.Radius.lg))
    }

    private var state: PermissionState { model.state(for: kind) }

    private var label: String {
        switch state {
        case .notDetermined: return "Not determined"
        case .granted: return "Granted"
        case .denied: return "Denied"
        }
    }
}
