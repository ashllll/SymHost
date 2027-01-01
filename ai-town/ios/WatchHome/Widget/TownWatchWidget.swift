import SwiftUI
import WidgetKit

struct WatchEntry: TimelineEntry {
    let date: Date
    let value: Summary?
    var expired = false
    var sample = false
}

struct WatchProvider: TimelineProvider {
    func placeholder(in context: Context) -> WatchEntry {
        WatchEntry(date: .now, value: .sample, sample: true)
    }

    func getSnapshot(in context: Context, completion: @escaping (WatchEntry) -> Void) {
        if context.isPreview { completion(placeholder(in: context)); return }
        Task { completion(WatchEntry(date: .now, value: try? await Summary.fetch())) }
    }

    func getTimeline(in context: Context, completion: @escaping (Timeline<WatchEntry>) -> Void) {
        Task {
            let value = try? await Summary.fetch()
            let now = Date()
            var entries = [WatchEntry(date: now, value: value)]
            if let value {
                let expiry = value.checkedAt.addingTimeInterval(1800)
                if expiry > now { entries.append(WatchEntry(date: expiry, value: value, expired: true)) }
                else { entries[0].expired = true }
            }
            completion(Timeline(entries: entries, policy: .after(now.addingTimeInterval(900))))
        }
    }
}

@main
struct TownWatchWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "TownWatch", provider: WatchProvider()) { entry in
            SummaryView(value: entry.value, expired: entry.expired, sample: entry.sample)
                .padding(14)
                .containerBackground(.background, for: .widget)
        }
        .configurationDisplayName("小镇看护")
        .description("查看内网设备与服务的最新汇总。")
        .supportedFamilies([.systemMedium])
        .contentMarginsDisabled()
    }
}
