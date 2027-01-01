import SwiftUI

struct SummaryView: View {
    let value: Summary?
    var expired = false
    var sample = false

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Label("小镇看护", systemImage: "house.and.flag.fill")
                    .font(.subheadline.weight(.semibold)).foregroundStyle(.blue)
                Spacer()
                if sample { Text("示例") }
                else if let value, !expired, !value.stale {
                    Text(value.checkedAt, style: .time)
                } else {
                    Text(value == nil ? "未连接" : "数据已过期").foregroundStyle(.orange)
                }
            }.font(.caption).foregroundStyle(.secondary)
            if let value, !expired, !value.stale {
                HStack(spacing: 16) {
                    metric("设备在线", "\(value.online)/\(value.devices)", value.online < value.devices)
                    metric("服务正常", "\(value.healthy)/\(value.services)", false)
                    metric("异常", "\(value.failed)", value.failed > 0)
                }
                ProgressView(value: Double(value.healthy), total: Double(max(1, value.services)))
                    .tint(value.failed + value.unknown > 0 ? .orange : .blue)
                Text(value.unknown > 0 ? "另有 \(value.unknown) 项服务状态未知" : "内网服务 · 最近一次探测")
                    .font(.caption2).foregroundStyle(.secondary)
            } else {
                Spacer()
                if let value {
                    Text("上次探测 \(value.checkedAt, style: .relative)前")
                } else {
                    Text(Summary.endpoint == nil ? "请先配置看护地址" : "请连接家庭 Wi-Fi 并允许本地网络访问")
                }
                Spacer()
            }
        }.monospacedDigit().minimumScaleFactor(0.75)
    }

    private func metric(_ name: String, _ count: String, _ warning: Bool) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(count).font(.title2.bold()).foregroundStyle(warning ? Color.orange : .primary)
            Text(name).font(.caption).foregroundStyle(.secondary)
        }.frame(maxWidth: .infinity, alignment: .leading).lineLimit(1)
    }
}
