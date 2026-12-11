import SwiftUI

struct TrafficReport: Decodable {
    struct Counts: Decodable {
        let upload: Int64
        let download: Int64
        var total: Int64 { upload + download }
    }
    struct Hour: Decodable {
        let start: TimeInterval
        let counts: Counts?
    }
    struct Item: Decodable {
        let name: String
        let upload: Int64
        let download: Int64
    }
    let start: TimeInterval
    let end: TimeInterval
    let asOf: TimeInterval
    let hours: [Hour]
    let current: Counts?
    let routes: [Item]
    let domains: [Item]

    var recorded: [Counts] { hours.compactMap(\.counts) }
    var sum: Counts {
        Counts(upload: recorded.reduce(0) { $0 + $1.upload },
               download: recorded.reduce(0) { $0 + $1.download })
    }
    // The cutoff divides the oldest hourly bucket. Its entire value bounds the uncertainty.
    var rolling: ClosedRange<Int64> {
        if asOf == end { return sum.total...sum.total }
        let upper = sum.total + (current?.total ?? 0)
        return (upper - (hours.first?.counts?.total ?? 0))...upper
    }
}

private func bytes(_ value: Int64) -> String {
    ByteCountFormatter.string(fromByteCount: value, countStyle: .decimal)
}

private func stamp(_ value: TimeInterval) -> String {
    Date(timeIntervalSince1970: value).formatted(date: .abbreviated, time: .shortened)
}

struct TrafficView: View {
    @State private var report: TrafficReport?
    @State private var busy = false
    @State private var failed = false

    @MainActor private func refresh() async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        let reply = try? await runBridge(["traffic-report"])
        guard !Task.isCancelled else { return }
        if let value = reply?.traffic, reply?.ok == true {
            report = value
            failed = false
        } else {
            failed = true
        }
    }

    private func metric(_ label: String, _ value: Int64) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(label).font(.subheadline).foregroundStyle(.secondary)
            Text(bytes(value)).font(.title2.weight(.semibold)).monospacedDigit()
        }.frame(maxWidth: .infinity, alignment: .leading)
    }

    private func trend(_ report: TrafficReport) -> some View {
        let peak = max(report.recorded.map(\.total).max() ?? 0, 1)
        return VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text("每小时用量").font(.headline)
                Spacer()
                Label("上传", systemImage: "square.fill").foregroundStyle(.teal)
                Label("下载", systemImage: "square.fill").foregroundStyle(.blue)
            }
            HStack(alignment: .bottom, spacing: 3) {
                ForEach(report.hours, id: \.start) { hour in
                    let description = hour.counts.map { "上传 " + bytes($0.upload) + " · 下载 " + bytes($0.download) } ?? "无记录"
                    VStack(spacing: 0) {
                        if let counts = hour.counts {
                            Rectangle().fill(Color.teal).frame(height: 76 * CGFloat(counts.upload) / CGFloat(peak))
                            Rectangle().fill(Color.blue).frame(height: 76 * CGFloat(counts.download) / CGFloat(peak))
                        } else {
                            Rectangle().fill(Color.secondary.opacity(0.35)).frame(height: 1)
                        }
                    }.frame(maxWidth: .infinity, minHeight: 76, alignment: .bottom)
                        .contentShape(Rectangle())
                        .help(stamp(hour.start) + " · " + description)
                        .accessibilityElement(children: .ignore)
                        .accessibilityLabel(stamp(hour.start) + " · " + description)
                }
            }
            HStack { Text(stamp(report.start)); Spacer(); Text(stamp(report.end)) }
                .font(.caption).foregroundStyle(.secondary)
        }
    }

    private func ranking(_ items: [TrafficReport.Item], routes: Bool) -> some View {
        Grid(alignment: .leading, horizontalSpacing: 18, verticalSpacing: 6) {
            GridRow {
                Text(routes ? "采样路径" : "采样域名 · 前 10").frame(maxWidth: .infinity, alignment: .leading)
                Text("上传")
                Text("下载")
            }.foregroundStyle(.secondary)
            ForEach(items, id: \.name) { item in
                GridRow {
                    Text(routes ? (item.name == "Day8-native" ? "Day8" : "Day8 → 住宅") : item.name)
                        .lineLimit(1).truncationMode(.middle).textSelection(.enabled)
                    Text(bytes(item.upload)).gridColumnAlignment(.trailing)
                    Text(bytes(item.download)).gridColumnAlignment(.trailing)
                }
            }
        }.monospacedDigit()
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text("Day8 流量").font(.title2.bold())
                Spacer()
                if let report { Text("读取于 " + stamp(report.asOf)).font(.caption).foregroundStyle(.secondary) }
                Button("刷新") { Task { await refresh() } }.disabled(busy)
            }
            if failed { Text("无法读取本机流量账本，请检查登录服务是否已启用流量统计。").foregroundStyle(.orange) }
            if let report {
                ScrollView {
                    VStack(alignment: .leading, spacing: 14) {
                        if !report.recorded.isEmpty || report.current != nil {
                            let range = report.rolling
                            let value = range.lowerBound == range.upperBound ? bytes(range.lowerBound) :
                                bytes(range.lowerBound) + " – " + bytes(range.upperBound)
                            Text("滚动 24 小时已记录用量  " + value).font(.headline)
                            Text("账本按整点汇总，起始小时只能给出上下界。").font(.caption).foregroundStyle(.secondary)
                        }
                        Divider()
                        Text("最近 24 个完整小时 · 有流量记录 " + String(report.recorded.count) + " 小时")
                            .font(.headline)
                        if !report.recorded.isEmpty {
                            HStack {
                                metric("总用量", report.sum.total)
                                metric("上传", report.sum.upload)
                                metric("下载", report.sum.download)
                            }
                        }
                        trend(report)
                        if report.recorded.count < 24 {
                            Text("无记录的小时可能没有 Day8 流量，也可能是采集未运行。").foregroundStyle(.secondary)
                        }
                        Divider()
                        if !report.routes.isEmpty { ranking(report.routes, routes: true) }
                        if !report.domains.isEmpty { ranking(report.domains, routes: false) }
                        Text("总量按 Day8 适配器转发的字节统计，排除 DIRECT。路径和域名来自连接采样，短连接可能遗漏。")
                            .font(.caption).foregroundStyle(.secondary)
                    }.padding(.trailing, 6)
                }
            } else if busy {
                ProgressView("正在读取流量账本…")
            }
            Spacer(minLength: 0)
        }.task {
            while !Task.isCancelled {
                await refresh()
                do { try await Task.sleep(nanoseconds: 60_000_000_000) } catch { return }
            }
        }
    }
}
