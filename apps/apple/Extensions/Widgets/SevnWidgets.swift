import ActivityKit
import SevnKit
import SwiftUI
import WidgetKit

/// Live Activity widget: renders only the non-sensitive content state (plan 0090 D5).
struct SevnLiveActivityView: View {
    let context: ActivityViewContext<SevnActivityAttributes>

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(context.state.botName).font(.headline)
            Text(context.state.status).font(.subheadline)
            Text("\(context.state.runningCount) running")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
        .padding()
    }
}

@main
struct SevnWidgetsBundle: WidgetBundle {
    var body: some Widget {
        SevnLiveActivityWidget()
    }
}

struct SevnLiveActivityWidget: Widget {
    var body: some WidgetConfiguration {
        ActivityConfiguration(for: SevnActivityAttributes.self) { context in
            SevnLiveActivityView(context: context)
        } dynamicIsland: { context in
            DynamicIsland {
                DynamicIslandExpandedRegion(.leading) {
                    Text(context.state.botName)
                }
                DynamicIslandExpandedRegion(.trailing) {
                    Text("\(context.state.runningCount)")
                }
                DynamicIslandExpandedRegion(.bottom) {
                    Text(context.state.status)
                }
            } compactLeading: {
                Image(systemName: "sparkles")
            } compactTrailing: {
                Text("\(context.state.runningCount)")
            } minimal: {
                Image(systemName: "sparkles")
            }
        }
    }
}
