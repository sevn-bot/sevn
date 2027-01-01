import AVFoundation
import Foundation
import SevnKit
import SwiftUI
import UIKit

@MainActor
public final class PairingModel: ObservableObject {
    @Published public var rawLink = ""
    @Published public var candidate: PairLink?
    @Published public var errorMessage: String?
    @Published public var busy = false

    public init() {}

    public func prefill(_ link: PairLink) {
        rawLink = link.rawLinkString
        candidate = link
        errorMessage = nil
    }

    public func consider(_ raw: String) {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        rawLink = trimmed
        guard !trimmed.isEmpty else {
            candidate = nil
            errorMessage = nil
            return
        }
        do {
            candidate = try PairLink.parse(trimmed)
            errorMessage = nil
        } catch {
            candidate = nil
            errorMessage = error.localizedDescription
        }
    }

    public var hostName: String {
        guard let candidate else { return "" }
        return candidate.directURL?.host ?? candidate.edgeURL?.host ?? candidate.hostID
    }

    public func confirm(deviceName: String, app: IOSAppModel) async -> RemoteHostProfile? {
        guard let candidate else { return nil }
        busy = true
        defer { busy = false }
        let profile = await app.pair(
            link: candidate,
            deviceName: deviceName.isEmpty ? UIDevice.current.name : deviceName
        )
        if profile == nil {
            errorMessage = app.errorMessage
        }
        return profile
    }
}

public struct PairingView: View {
    private enum Field: Hashable {
        case link
        case deviceName
    }

    @ObservedObject public var model: PairingModel
    @ObservedObject public var app: IOSAppModel
    @Environment(\.dismiss) private var dismiss
    @State private var deviceName = UIDevice.current.name
    @State private var scanning: Bool
    @FocusState private var focusedField: Field?

    public init(model: PairingModel, app: IOSAppModel) {
        self.model = model
        self.app = app
        // A sevn://pair link already supplies the host identity; do not start the camera.
        _scanning = State(initialValue: model.candidate == nil)
    }

    public var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    if scanning {
                        QRScannerView { code in
                            scanning = false
                            focusedField = nil
                            model.consider(code)
                        }
                        .frame(height: 260)
                        .clipShape(RoundedRectangle(cornerRadius: 12))
                        .accessibilityIdentifier("pair-scanner")
                    } else {
                        Button("Scan again") {
                            focusedField = nil
                            scanning = true
                        }
                    }
                    TextField("Paste sevn://pair link", text: Binding(
                        get: { model.rawLink },
                        set: { model.consider($0) }
                    ))
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    .textFieldStyle(.roundedBorder)
                    .focused($focusedField, equals: .link)
                    .accessibilityIdentifier("pair-link-field")
                    if let error = model.errorMessage {
                        Text(error).foregroundStyle(.red)
                    }
                    if let candidate = model.candidate {
                        VStack(alignment: .leading, spacing: 8) {
                            Text("Host: \(model.hostName)").font(.headline)
                            Text("Host ID: \(candidate.hostID)").font(.caption).monospaced()
                            Text("Fingerprint: \(candidate.hostFingerprint)")
                                .font(.caption)
                                .monospaced()
                            Button("Confirm") {
                                focusedField = nil
                                Task {
                                    if await model.confirm(deviceName: deviceName, app: app) != nil {
                                        dismiss()
                                    }
                                }
                            }
                            .buttonStyle(.borderedProminent)
                            .disabled(model.busy)
                            .accessibilityIdentifier("pair-confirm")
                            TextField("Device name", text: $deviceName)
                                .textFieldStyle(.roundedBorder)
                                .focused($focusedField, equals: .deviceName)
                                .accessibilityIdentifier("pair-device-name")
                        }
                    }
                }
                .padding()
            }
            .scrollDismissesKeyboard(.interactively)
            .onAppear {
                focusedField = nil
                if model.candidate != nil {
                    scanning = false
                }
            }
            .onChange(of: model.candidate) { _, candidate in
                if candidate != nil {
                    scanning = false
                    focusedField = nil
                }
            }
            .navigationTitle("Pair a host")
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { dismiss() }
                }
            }
        }
    }
}

public struct QRScannerView: UIViewControllerRepresentable {
    public let onCode: (String) -> Void

    public init(onCode: @escaping (String) -> Void) {
        self.onCode = onCode
    }

    public func makeUIViewController(context: Context) -> QRScannerController {
        let controller = QRScannerController()
        controller.onCode = onCode
        return controller
    }

    public func updateUIViewController(_ controller: QRScannerController, context: Context) {}
}

public final class QRScannerController: UIViewController, AVCaptureMetadataOutputObjectsDelegate {
    public var onCode: ((String) -> Void)?
    private let session = AVCaptureSession()
    private var previewLayer: AVCaptureVideoPreviewLayer?
    private var delivered = false

    override public func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = .black
        guard let device = AVCaptureDevice.default(for: .video),
              let input = try? AVCaptureDeviceInput(device: device),
              session.canAddInput(input) else {
            return
        }
        session.addInput(input)
        let output = AVCaptureMetadataOutput()
        guard session.canAddOutput(output) else { return }
        session.addOutput(output)
        output.setMetadataObjectsDelegate(self, queue: .main)
        if output.availableMetadataObjectTypes.contains(.qr) {
            output.metadataObjectTypes = [.qr]
        }
        let layer = AVCaptureVideoPreviewLayer(session: session)
        layer.videoGravity = .resizeAspectFill
        view.layer.addSublayer(layer)
        previewLayer = layer
        DispatchQueue.global(qos: .userInitiated).async { [session] in
            session.startRunning()
        }
    }

    override public func viewDidLayoutSubviews() {
        super.viewDidLayoutSubviews()
        previewLayer?.frame = view.bounds
    }

    override public func viewWillDisappear(_ animated: Bool) {
        super.viewWillDisappear(animated)
        session.stopRunning()
    }

    nonisolated public func metadataOutput(
        _ output: AVCaptureMetadataOutput,
        didOutput metadataObjects: [AVMetadataObject],
        from connection: AVCaptureConnection
    ) {
        let value = metadataObjects
            .compactMap { $0 as? AVMetadataMachineReadableCodeObject }
            .first(where: { $0.type == .qr })?
            .stringValue
        guard let value, value.hasPrefix("sevn://") else { return }
        Task { @MainActor [weak self] in
            guard let self, !self.delivered else { return }
            self.delivered = true
            self.session.stopRunning()
            self.onCode?(value)
        }
    }
}
