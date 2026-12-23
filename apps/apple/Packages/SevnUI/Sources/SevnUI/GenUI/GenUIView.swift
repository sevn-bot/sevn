import A2UISwiftUI
import SevnContracts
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
    public let onSecret: ((String, String, String, String?) -> Void)?

    public init(
        messages: [JSONObject],
        onAction: ((GenUIAction) -> Void)? = nil,
        onSecret: ((String, String, String, String?) -> Void)? = nil
    ) {
        self.messages = messages
        self.onAction = onAction
        self.onSecret = onSecret
    }

    public var body: some View {
        GenUIView(engine: engine)
            .onAppear {
                engine.onAction = onAction
                engine.onSecret = onSecret
                engine.load(messages: messages)
            }
            .onChange(of: messages.count) { _, _ in
                engine.reset()
                engine.load(messages: messages)
            }
    }
}
