import SevnContracts
import SwiftUI

/// Task lanes (§5.1): one row per agent with its status and the Move / Start new actions.
public struct LaneListView: View {
    public let agents: [AgentRecord]
    public let selectedAgentID: String?
    public let onSelect: (String) -> Void

    public init(
        agents: [AgentRecord],
        selectedAgentID: String?,
        onSelect: @escaping (String) -> Void
    ) {
        self.agents = agents
        self.selectedAgentID = selectedAgentID
        self.onSelect = onSelect
    }

    private var laneTitleColor: Color {
        #if os(iOS)
        SevnBrand.bodyText
        #else
        Color.primary
        #endif
    }

    private func laneBackground(_ agent: AgentRecord) -> Color {
        guard agent.id == selectedAgentID else { return SevnBrand.surfaceRaised }
        #if os(iOS)
        return SevnBrand.primary.opacity(0.22)
        #else
        return SevnBrand.primaryDark
        #endif
    }

    public var body: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: SevnBrand.Spacing.sm) {
                ForEach(agents, id: \.id) { agent in
                    Button {
                        onSelect(agent.id)
                    } label: {
                        VStack(alignment: .leading, spacing: 2) {
                            Text(agent.title.isEmpty ? "New task" : agent.title)
                                .font(.caption)
                                .lineLimit(1)
                                .foregroundStyle(laneTitleColor)
                            LaneStatusBadge(status: agent.status)
                        }
                        .padding(.horizontal, SevnBrand.Spacing.md)
                        .padding(.vertical, SevnBrand.Spacing.sm)
                        .background(laneBackground(agent))
                        .clipShape(RoundedRectangle(cornerRadius: SevnBrand.Radius.lg))
                    }
                    .buttonStyle(.plain)
                    .accessibilityIdentifier("lane-\(agent.id)")
                }
            }
            .padding(.vertical, SevnBrand.Spacing.xs)
        }
    }
}

public struct LaneStatusBadge: View {
    public let status: AgentStatus

    public init(status: AgentStatus) {
        self.status = status
    }

    public var body: some View {
        HStack(spacing: 4) {
            Circle()
                .fill(color)
                .frame(width: 6, height: 6)
            Text(label)
                .font(.caption2)
                .foregroundStyle(SevnBrand.mutedText)
        }
    }

    public var label: String {
        switch status {
        case .running: return "running"
        case .waiting: return "waiting"
        case .idle: return "idle"
        case .done: return "done"
        case .archived: return "archived"
        }
    }

    private var color: Color {
        switch status {
        case .running: return SevnBrand.primary
        case .waiting: return SevnBrand.warning
        case .idle: return SevnBrand.mutedText
        case .done: return SevnBrand.success
        case .archived: return SevnBrand.mutedText
        }
    }
}

@MainActor
public final class RoutingChipModel: ObservableObject {
    @Published public var showingMove = false

    public init(showingMove: Bool = false) {
        self.showingMove = showingMove
    }
}

/// Routing chip: Move to… or Start new (messages.reroute).
public struct RoutingChipView: View {
    public let messageID: String
    public let lanes: [AgentRecord]
    public let onReroute: (String?, Bool) -> Void
    @StateObject private var model: RoutingChipModel

    public init(
        messageID: String,
        lanes: [AgentRecord],
        model: RoutingChipModel = RoutingChipModel(),
        onReroute: @escaping (String?, Bool) -> Void
    ) {
        self.messageID = messageID
        self.lanes = lanes
        self.onReroute = onReroute
        _model = StateObject(wrappedValue: model)
    }

    public var body: some View {
        HStack(spacing: SevnBrand.Spacing.sm) {
            if !lanes.isEmpty {
                Button("Move to…") {
                    model.showingMove.toggle()
                }
                .accessibilityIdentifier("move-to")
                if model.showingMove {
                    ForEach(lanes, id: \.id) { lane in
                        Button(lane.title.isEmpty ? "New task" : lane.title) {
                            model.showingMove = false
                            onReroute(lane.id, false)
                        }
                        .accessibilityIdentifier("move-to-\(lane.id)")
                    }
                }
            }
            Button("Start new") {
                onReroute(nil, true)
            }
            .accessibilityIdentifier("start-new")
        }
        .font(.caption)
    }
}
