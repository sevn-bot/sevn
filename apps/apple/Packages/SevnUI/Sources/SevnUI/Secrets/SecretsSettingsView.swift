import Foundation
import SevnContracts
import SevnKit
import SwiftUI

public struct SecretKey: Hashable, Sendable {
    public let scope: String
    public let ownerID: String
    public let name: String

    public init(scope: String, ownerID: String, name: String) {
        self.scope = scope
        self.ownerID = ownerID
        self.name = name
    }

    public init(_ secret: SecretMetadata) {
        self.init(scope: secret.scope, ownerID: secret.owner_id, name: secret.name)
    }
}

public extension SecretMetadata {
    var secretKey: SecretKey { SecretKey(self) }
}

@MainActor
public final class SecretsModel: ObservableObject {
    public let session: Session
    @Published public var secrets: [SecretMetadata] = []
    @Published public var pendingRotations: [SecretKey: String] = [:]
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
            pendingRotations.removeValue(forKey: secret.secretKey)
            await load()
        } catch {
            errorMessage = String(describing: error)
        }
    }

    @discardableResult
    public func rotate(_ secret: SecretMetadata) async -> String? {
        do {
            let receipt = try await session.calls.secretsRotate(
                name: secret.name,
                scope: secret.scope,
                ownerID: secret.owner_id
            )
            pendingRotations[secret.secretKey] = receipt.request_id
            errorMessage = nil
            return receipt.request_id
        } catch {
            errorMessage = String(describing: error)
            return nil
        }
    }

    public func submitRotation(
        _ secret: SecretMetadata,
        value: String
    ) async -> Bool {
        guard let requestID = pendingRotations[secret.secretKey] else { return false }
        do {
            let receipt = try await session.submitSecret(requestID: requestID, value: value)
            pendingRotations.removeValue(forKey: secret.secretKey)
            await load()
            errorMessage = nil
            return receipt.status == "saved"
        } catch {
            errorMessage = String(describing: error)
            return false
        }
    }

    public func cancelRotation(_ secret: SecretMetadata) {
        pendingRotations.removeValue(forKey: secret.secretKey)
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
            List(model.secrets, id: \.secretKey) { secret in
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
                    if model.pendingRotations[secret.secretKey] != nil {
                        SecretFieldCardView(
                            name: secret.name,
                            label: "New value for \(secret.name)",
                            kind: secret.kind,
                            isSaved: false,
                            onSubmit: { value in
                                await model.submitRotation(secret, value: value)
                            },
                            onCancel: { model.cancelRotation(secret) }
                        )
                    } else {
                        HStack {
                            if secret.kind != "oauth" {
                                Button("Rotate") { Task { await model.rotate(secret) } }
                            }
                            Button("Remove") { Task { await model.remove(secret) } }
                        }
                        .font(.caption)
                    }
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
