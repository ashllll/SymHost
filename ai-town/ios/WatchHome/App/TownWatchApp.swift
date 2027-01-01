import SwiftUI
import WidgetKit

@main
struct TownWatchApp: App {
    var body: some Scene {
        WindowGroup { WatchHome() }
    }
}

struct WatchHome: View {
    @Environment(\.scenePhase) private var phase
    @State private var value: Summary?
    @State private var loading = false

    var body: some View {
        NavigationStack {
            Form {
                Section("主屏小组件预览") {
                    TimelineView(.periodic(from: .now, by: 60)) { tick in
                        SummaryView(value: value, expired: value.map { tick.date.timeIntervalSince($0.checkedAt) > 1800 } ?? false)
                    }.frame(height: 152)
                    Button(loading ? "正在更新…" : "刷新汇总") { Task { await refresh() } }
                        .disabled(loading || Summary.endpoint == nil)
                }
                Section("添加到主屏幕") {
                    Text("在主屏幕上长按空白处，轻点「编辑」和「添加小组件」，搜索「小镇看护」，选择中号。")
                    Text("只读取设备和服务数量，不需要登录。小组件的刷新时间由 iOS 安排。")
                        .foregroundStyle(.secondary)
                }
                if Summary.endpoint == nil {
                    Section("示例数据") { SummaryView(value: .sample, sample: true) }
                }
            }
            .navigationTitle("AI 小镇")
            .task(id: phase) { if phase == .active { await refresh() } }
        }
    }

    @MainActor private func refresh() async {
        guard !loading, Summary.endpoint != nil else { return }
        loading = true
        defer { loading = false }
        value = try? await Summary.fetch()
        WidgetCenter.shared.reloadTimelines(ofKind: "TownWatch")
    }
}
