import SevnContracts
import SwiftUI

/// Approval card (§5.1): Approve / Deny on a pending request, or a device-grant card's options.
public struct ApprovalCardView: View {
    public let pending: PendingRecord
    public let onApprove: () -> Void
    public let onDeny: () -> Void
    public let onOption: ((String) -> Void)?

    public init(
        pending: PendingRecord,
        onApprove: @escaping () -> Void,
        onDeny: @escaping () -> Void,
        onOption: ((String) -> Void)? = nil
    ) {
        self.pending = pending
        self.onApprove = onApprove
        self.onDeny = onDeny
        self.onOption = onOption
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: SevnBrand.Spacing.sm) {
            if let card = pending.card {
                Text(card.text)
                    .font(.headline)
                    .foregroundStyle(SevnBrand.bodyText)
                Text(pending.name.isEmpty ? pending.kind : pending.name)
                    .font(.caption)
                    .foregroundStyle(SevnBrand.mutedText)
                ForEach(Array(summaryLines.enumerated()), id: \.offset) { _, line in
                    Text(line)
                        .font(.caption)
                        .foregroundStyle(SevnBrand.mutedText)
                }
                Text("Risk: \(card.risk)")
                    .font(.caption)
                    .foregroundStyle(SevnBrand.warning)
                VStack(alignment: .leading, spacing: SevnBrand.Spacing.sm) {
                    ForEach(card.options, id: \.id) { option in
                        Button(option.label) {
                            onOption?(option.id)
                        }
                        .accessibilityIdentifier("option-\(option.id)")
                    }
                }
            } else {
                Text(pending.name.isEmpty ? pending.kind : pending.name)
                    .font(.headline)
                    .foregroundStyle(SevnBrand.bodyText)
                ForEach(Array(summaryLines.enumerated()), id: \.offset) { _, line in
                    Text(line)
                        .font(.caption)
                        .foregroundStyle(SevnBrand.mutedText)
                }
                HStack(spacing: SevnBrand.Spacing.sm) {
                    Button("Approve", action: onApprove)
                        .accessibilityIdentifier("approve-\(pending.id)")
                    Button("Deny", action: onDeny)
                        .accessibilityIdentifier("deny-\(pending.id)")
                }
            }
        }
        .padding(SevnBrand.Spacing.md)
        .background(SevnBrand.surfaceRaised)
        .clipShape(RoundedRectangle(cornerRadius: SevnBrand.Radius.lg))
    }

    public var summaryLines: [String] {
        pending.args.keys.sorted().map { key in
            let value = pending.args[key]?.canonicalString ?? "null"
            let cleaned = value.count > 160 ? String(value.prefix(160)) + "…" : value
            return "\(key): \(cleaned)"
        }
    }
}

/// Question card for `user.ask` prompts: one-click option answers and a text answer.
public struct QuestionCardView: View {
    public let questionID: String
    public let questionText: String
    public let options: [(id: String, label: String)]
    public let onAnswer: (String?, String?) -> Void
    @State private var draft: String = ""

    public init(
        questionID: String,
        text: String,
        options: [(id: String, label: String)],
        onAnswer: @escaping (String?, String?) -> Void
    ) {
        self.questionID = questionID
        self.questionText = text
        self.options = options
        self.onAnswer = onAnswer
    }

    public init(
        pending: PendingRecord,
        options: [(id: String, label: String)],
        onAnswer: @escaping (String?, String?) -> Void
    ) {
        let text = pending.args["text"]?.stringValue
            ?? pending.args["question"]?.stringValue
            ?? pending.name
        self.init(questionID: pending.id, text: text, options: options, onAnswer: onAnswer)
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: SevnBrand.Spacing.sm) {
            Text(questionText)
                .foregroundStyle(SevnBrand.bodyText)
            ForEach(options, id: \.id) { option in
                Button(option.label) {
                    onAnswer(option.id, nil)
                }
                .accessibilityIdentifier("question-\(option.id)")
            }
            HStack(spacing: SevnBrand.Spacing.sm) {
                TextField("Or type an answer", text: $draft)
                    .textFieldStyle(.roundedBorder)
                    .accessibilityIdentifier("question-answer-\(questionID)")
                Button("Send answer") {
                    let answer = draft.trimmingCharacters(in: .whitespacesAndNewlines)
                    guard !answer.isEmpty else { return }
                    draft = ""
                    onAnswer(nil, answer)
                }
                .accessibilityIdentifier("question-send-\(questionID)")
            }
        }
        .padding(SevnBrand.Spacing.md)
        .background(SevnBrand.surfaceRaised)
        .clipShape(RoundedRectangle(cornerRadius: SevnBrand.Radius.lg))
    }
}
