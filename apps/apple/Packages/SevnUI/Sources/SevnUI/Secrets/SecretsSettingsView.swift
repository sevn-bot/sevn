import Foundation
import SevnContracts
import SevnKit
import SwiftUI

@MainActor
public final class SecretsModel: ObservableObject {
    public let session: Session
    @Published public var secrets: [SecretMetadata] = []
    @Published public var errorMessage: String?

    public init(session: Session) {
        self.session = session
    }

    public func load() async {
        do {
            secrets = try await session.loadSecrets()
            errorMessage = nil
        } catch {
            errorMessage = String(describing: error)
        }
    }

    public func remove(_ secret: SecretMetadata) async {
        do {
            try await session.calls.secretsRemove(
                name: secret.name,
                scope: secret.scope,
                ownerID: secret.owner_id
            )
            await load()
        } catch {
            errorMessage = String(describing: error)
        }
    }

    public func rotate(_ secret: SecretMetadata) async {
        do {
            _ = try await session.calls.secretsRotate(
                name: secret.name,
                scope: secret.scope,
                ownerID: secret.owner_id
            )
            errorMessage = nil
        } catch {
            errorMessage = String(describing: error)
        }
    }
}

/// Settings → Secrets (§6.1): names, scope, kind, which bots use it and last used. No values.
public struct SecretsSettingsView: View {
    @ObservedObject public var model: SecretsModel

    public init(model: SecretsModel) {
        self.model = model
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: SevnBrand.Spacing.sm) {
            Text("Settings → Secrets")
                .font(.headline)
                .foregroundStyle(SevnBrand.bodyText)
            List(model.secrets, id: \.name) { secret in
                VStack(alignment: .leading, spacing: 4) {
                    Text(secret.name)
                        .foregroundStyle(SevnBrand.bodyText)
                    Text("\(secret.scope) · \(secret.kind)")
                        .font(.caption)
                        .foregroundStyle(SevnBrand.mutedText)
                    if !secret.used_by.isEmpty {
                        Text("Used by: \(secret.used_by.joined(separator: ", "))")
                            .font(.caption)
                            .foregroundStyle(SevnBrand.mutedText)
                    }
                    HStack {
                        Button("Rotate") { Task { await model.rotate(secret) } }
                        Button("Remove") { Task { await model.remove(secret) } }
                    }
                    .font(.caption)
                }
            }
            if let error = model.errorMessage {
                Text(error)
                    .font(.caption)
                    .foregroundStyle(SevnBrand.accent)
            }
        }
        .padding(SevnBrand.Spacing.lg)
        .task { await model.load() }
    }
}
