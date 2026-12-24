import SevnKit
import SwiftUI

#if os(macOS)
    import AppKit
#else
    import UIKit
#endif

/// Holds the masked field's text; `takeAndClear()` empties it before any submit work.
public final class SecretFieldInputModel: ObservableObject {
    @Published public var value: String = ""

    public init() {}

    public func takeAndClear() -> String {
        let taken = value
        value = ""
        return taken
    }
}

/// D7 / §6.1: `SecureField` is the only control that holds the secret. The value is
/// cleared after submit and never enters a data model, action payload or log.
public struct SecretFieldCardView: View {
    public let name: String
    public let label: String
    public let help: String?
    public let link: String?
    public let kind: String
    public let isSaved: Bool
    public let onSubmit: @MainActor (String) async -> Bool
    public let onReplace: () -> Void
    public let onRemove: () -> Void
    public let onCancel: (() -> Void)?

    @StateObject private var input = SecretFieldInputModel()
    @State private var busy = false
    @State private var errorMessage: String?

    public init(
        name: String,
        label: String,
        help: String? = nil,
        link: String? = nil,
        kind: String = "api_key",
        isSaved: Bool = false,
        onSubmit: @escaping @MainActor (String) async -> Bool,
        onReplace: @escaping () -> Void = {},
        onRemove: @escaping () -> Void = {},
        onCancel: (() -> Void)? = nil
    ) {
        self.name = name
        self.label = label
        self.help = help
        self.link = link
        self.kind = kind
        self.isSaved = isSaved
        self.onSubmit = onSubmit
        self.onReplace = onReplace
        self.onRemove = onRemove
        self.onCancel = onCancel
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: SevnBrand.Spacing.sm) {
            if isSaved {
                Text("Saved \(name)")
                    .foregroundStyle(SevnBrand.bodyText)
                HStack {
                    Button("Replace", action: onReplace)
                    Button("Remove", action: onRemove)
                }
                .disabled(busy)
            } else if kind == "oauth" {
                Text(label)
                    .foregroundStyle(SevnBrand.bodyText)
                if let url = validProviderLink(link) {
                    Link("Sign in", destination: url)
                }
                if let onCancel {
                    Button("Cancel", action: onCancel)
                        .accessibilityIdentifier("secret-cancel")
                }
            } else {
                Text(label)
                    .font(.headline)
                    .foregroundStyle(SevnBrand.bodyText)
                if let help, !help.isEmpty {
                    Text(help)
                        .font(.footnote)
                        .foregroundStyle(SevnBrand.mutedText)
                }
                if let url = validProviderLink(link) {
                    Link("Provider help", destination: url)
                        .font(.footnote)
                }
                Text("Stored securely, never shown to your bot")
                    .font(.caption)
                    .foregroundStyle(SevnBrand.mutedText)
                SecureField("Secret", text: $input.value)
                    .textContentType(.password)
                    .accessibilityIdentifier("secret-field")
                HStack(spacing: SevnBrand.Spacing.sm) {
                    Button("Paste") {
                        if let pasted = clipboardText() {
                            input.value = pasted
                        }
                    }
                    .disabled(busy)
                    Button("Save securely") {
                        let value = input.takeAndClear()
                        guard !value.isEmpty else { return }
                        busy = true
                        errorMessage = nil
                        Task { @MainActor in
                            let ok = await onSubmit(value)
                            busy = false
                            if !ok {
                                errorMessage = "Could not save this secret. Enter it again to retry."
                            }
                        }
                    }
                    .disabled(busy)
                    .accessibilityIdentifier("save-secret")
                    if let onCancel {
                        Button("Cancel", action: onCancel)
                            .accessibilityIdentifier("secret-cancel")
                    }
                }
                if let errorMessage {
                    Text(errorMessage)
                        .font(.caption)
                        .foregroundStyle(SevnBrand.accent)
                        .accessibilityIdentifier("secret-error")
                }
            }
        }
        .padding(SevnBrand.Spacing.md)
        .background(SevnBrand.surfaceRaised)
        .clipShape(RoundedRectangle(cornerRadius: SevnBrand.Radius.lg))
    }

    private func validProviderLink(_ raw: String?) -> URL? {
        guard let raw, let url = URL(string: raw), url.scheme == "https", url.user == nil,
              url.password == nil else {
            return nil
        }
        return url
    }

    private func clipboardText() -> String? {
        #if os(macOS)
            return NSPasteboard.general.string(forType: .string)
        #else
            return UIPasteboard.general.string
        #endif
    }
}

/// D7 provider sign-in card (device code flow).
public struct SignInCardView: View {
    public let runtime: String
    public let url: String?
    public let code: String?
    public let status: String

    public init(runtime: String, url: String? = nil, code: String? = nil, status: String = "pending") {
        self.runtime = runtime
        self.url = url
        self.code = code
        self.status = status
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: SevnBrand.Spacing.sm) {
            if status == "complete" {
                Text("\(runtime) is signed in.")
                    .foregroundStyle(SevnBrand.bodyText)
            } else if status == "failed" {
                Text("Could not sign in to \(runtime).")
                    .foregroundStyle(SevnBrand.accent)
            } else {
                Text("Sign in to \(runtime)")
                    .foregroundStyle(SevnBrand.bodyText)
                if let raw = url, let link = URL(string: raw), link.scheme == "https" {
                    Link("Open sign-in page", destination: link)
                }
                if let code, !code.isEmpty {
                    Text(code)
                        .font(.system(.body, design: .monospaced))
                        .textSelection(.enabled)
                        .accessibilityIdentifier("signin-code")
                }
            }
        }
        .padding(SevnBrand.Spacing.md)
        .background(SevnBrand.surfaceRaised)
        .clipShape(RoundedRectangle(cornerRadius: SevnBrand.Radius.lg))
    }
}
