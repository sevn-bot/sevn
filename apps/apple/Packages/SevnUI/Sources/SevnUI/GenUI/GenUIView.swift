import A2UISwiftUI
import SevnContracts
import SevnKit
import SwiftUI

/// Renders one A2UI surface with the sevn catalog.
public struct GenUIView: View {
    @ObservedObject public var engine: GenUIEngine

    public init(engine: GenUIEngine) {
        self.engine = engine
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: SevnBrand.Spacing.sm) {
            ForEach(engine.surfaceModels, id: \.surfaceID) { model in
                Surface(viewModel: model, catalog: engine.catalog)
                    .environment(\.sevnSurfaceID, model.surfaceID)
            }
            ForEach(engine.unsupported, id: \.self) { name in
                Text("Unsupported: \(name)")
                    .font(.caption)
                    .foregroundStyle(SevnBrand.warning)
            }
            ForEach(Array(engine.errors.enumerated()), id: \.offset) { _, error in
                Text(error)
                    .font(.caption)
                    .foregroundStyle(SevnBrand.accent)
            }
        }
        .padding(SevnBrand.Spacing.sm)
    }
}

/// Convenience view that owns an engine for a surface's message list.
public struct GenUISurfaceHost: View {
    @StateObject private var engine = GenUIEngine()
    public let messages: [JSONObject]
    public let onAction: ((GenUIAction) -> Void)?
    public let onSecret: GenUIEngine.SecretSubmitHandler?
    public let onSecretMaintain: GenUIEngine.SecretMaintainHandler?

    public init(
        messages: [JSONObject],
        onAction: ((GenUIAction) -> Void)? = nil,
        onSecret: GenUIEngine.SecretSubmitHandler? = nil,
        onSecretMaintain: GenUIEngine.SecretMaintainHandler? = nil
    ) {
        self.messages = messages
        self.onAction = onAction
        self.onSecret = onSecret
        self.onSecretMaintain = onSecretMaintain
    }

    public var body: some View {
        GenUIView(engine: engine)
            .onAppear {
                engine.onAction = onAction
                engine.onSecret = onSecret
                engine.onSecretMaintain = onSecretMaintain
                engine.load(messages: messages)
            }
            .onChange(of: messages) { _, _ in
                engine.reset()
                engine.load(messages: messages)
            }
    }
}

/// One A2UI surface from the session projection, wired to the host's `ui.action` and
/// `secret.submit` methods.
public struct SurfaceMessageView: View {
    @StateObject private var engine = GenUIEngine()
    public let surfaceID: String
    public let session: Session

    public init(surfaceID: String, session: Session) {
        self.surfaceID = surfaceID
        self.session = session
    }

    public var body: some View {
        GenUIView(engine: engine)
            .onAppear { wireAndLoad() }
            .onChange(of: surfaceState) { _, _ in wireAndLoad() }
    }

    private var surfaceState: [JSONObject] {
        session.surfaces[surfaceID] ?? []
    }

    private func wireAndLoad() {
        engine.onAction = { action in
            Task { @MainActor in
                if action.action == "browser.assist.done",
                   let assistID = action.data["assist_id"]?.stringValue,
                   !assistID.isEmpty {
                    _ = try? await session.calls.browserAssistDone(assistID: assistID)
                } else {
                    _ = try? await session.act(
                        surfaceID: action.surfaceID.isEmpty ? surfaceID : action.surfaceID,
                        action: action.action,
                        data: action.data
                    )
                }
            }
        }
        engine.onSecret = { request, _, value, surface in
            let fallback = (surface?.isEmpty ?? true) ? surfaceID : (surface ?? surfaceID)
            let target = request.isEmpty ? fallback : request
            _ = try await session.submitSecret(requestID: target, value: value)
        }
        engine.onSecretMaintain = { action, name, scope, ownerID in
            if action == "rotate" {
                let receipt = try await session.calls.secretsRotate(
                    name: name,
                    scope: scope ?? "host",
                    ownerID: ownerID
                )
                return receipt.request_id
            } else if action == "remove" {
                try await session.calls.secretsRemove(
                    name: name,
                    scope: scope ?? "host",
                    ownerID: ownerID
                )
            }
            return nil
        }
        let messages = session.surfaces[surfaceID] ?? []
        engine.load(messages: messages)
    }
}
