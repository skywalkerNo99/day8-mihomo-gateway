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
    var rolling: ClosedRange<Int64> {
        if asOf == end { return sum.total...sum.total }
        let upper = sum.total + (current?.total ?? 0)
        return (upper - (hours.first?.counts?.total ?? 0))...upper
    }
}

private enum TrafficPreset: String, CaseIterable {
    case fifteenMin = "15m"
    case oneHour = "1h"
    case sixHours = "6h"
    case day = "24h"
    case week = "7d"
    case month = "30d"
    case custom = "custom"

    var label: String {
        switch self {
        case .fifteenMin: return "15m"
        case .oneHour: return "1h"
        case .sixHours: return "6h"
        case .day: return "24h"
        case .week: return "7d"
        case .month: return "30d"
        case .custom: return "自定义"
        }
    }

    var autoBucketMinutes: Int {
        switch self {
        case .fifteenMin, .oneHour: return 1
        case .sixHours: return 15
        case .day: return 30
        case .week: return 360
        case .month: return 1440
        case .custom: return 30
        }
    }

    var fallbackBuckets: [Int] {
        switch self {
        case .fifteenMin: return [1, 5]
        case .oneHour: return [1, 5, 15, 60]
        case .sixHours: return [5, 15, 30, 60]
        case .day: return [15, 30, 60]
        case .week: return [60, 360, 1440]
        case .month: return [360, 1440]
        case .custom: return [1, 5, 15, 30, 60, 360, 1440]
        }
    }
}

private struct RuleEditorContext: Identifiable {
    let id = UUID()
    let rule: TrafficAlertRule?
    let prefillPattern: String?
}

struct TrafficView: View {
    @ObservedObject var model: Dashboard

    @State private var subtab = 0
    @State private var preset: TrafficPreset = .day
    @State private var customStart = Date().addingTimeInterval(-24 * 3600)
    @State private var customEnd = Date()
    @State private var includeCurrent = true
    @State private var bucketMinutes: Int = 0
    @State private var searchText = ""
    @State private var debouncedQuery = ""
    @State private var targetKind = "all"
    @State private var routeFilter = "all"
    @State private var sourceFilter = "all"
    @State private var sortBy = "upload"
    @State private var lockedStart: TimeInterval?
    @State private var drilldownTarget: String?

    @State private var result: TrafficQueryResult?
    @State private var busy = false
    @State private var alertBusy = false
    @State private var failed = false
    @State private var actionError = ""
    @State private var ruleEditor: RuleEditorContext?

    private var queryTaskKey: String {
        [
            preset.rawValue,
            String(Int64(customStart.timeIntervalSince1970 / 60)),
            String(Int64(customEnd.timeIntervalSince1970 / 60)),
            String(includeCurrent),
            String(bucketMinutes),
            debouncedQuery,
            targetKind,
            routeFilter,
            sourceFilter,
            sortBy,
            lockedStart.map { String(Int64($0)) } ?? "",
            drilldownTarget ?? "",
        ].joined(separator: "|")
    }

    @MainActor private func fetchQuery() async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        let req = TrafficQueryRequest(
            preset: preset.rawValue,
            start: preset == .custom ? Int64(customStart.timeIntervalSince1970) : nil,
            end: preset == .custom ? Int64(customEnd.timeIntervalSince1970) : nil,
            includeCurrent: includeCurrent,
            bucketMinutes: bucketMinutes > 0 ? bucketMinutes : nil,
            query: debouncedQuery,
            targetKind: targetKind,
            route: routeFilter,
            source: sourceFilter,
            sortBy: sortBy,
            limit: 80,
            lockedStart: lockedStart.map { Int64($0) },
            lockedHour: lockedStart.map { Int64($0) },
            drilldownTarget: drilldownTarget
        )
        do {
            let input = try JSONEncoder().encode(req)
            let reply = try await runBridge(["traffic-query"], input: input)
            guard !Task.isCancelled else { return }
            if reply.ok, let q = reply.query {
                result = q
                failed = false
            } else {
                failed = true
            }
        } catch {
            if !Task.isCancelled { failed = true }
        }
    }

    @MainActor private func refreshAlerts(evaluate: Bool) async {
        guard !alertBusy else { return }
        alertBusy = true
        defer { alertBusy = false }
        actionError = ""
        await model.pollTrafficAlerts(evaluate: evaluate)
    }

    @MainActor private func runAlertAction(_ payload: [String: Any]) async {
        guard !alertBusy else { return }
        alertBusy = true
        defer { alertBusy = false }
        actionError = ""
        if let err = await model.applyTrafficAlertAction(payload) {
            actionError = err
        }
    }

    @MainActor private func runRuleOp(_ payload: [String: Any]) async {
        guard !alertBusy else { return }
        alertBusy = true
        defer { alertBusy = false }
        actionError = ""
        if let err = await model.saveTrafficAlertRules(payload) {
            actionError = err
        }
    }

    @MainActor private func applyFocus(_ focus: TrafficFocusTarget) {
        subtab = focus.subtab
        if let rawPreset = focus.preset, let parsed = TrafficPreset(rawValue: rawPreset) {
            preset = parsed
        }
        if let inc = focus.includeCurrent {
            includeCurrent = inc
        }
        bucketMinutes = focus.bucketMinutes ?? 0
        lockedStart = focus.lockedHour
        drilldownTarget = focus.drilldownTarget
        model.pendingTrafficFocus = nil
        if subtab == 0 {
            Task { await fetchQuery() }
        } else {
            Task { await refreshAlerts(evaluate: false) }
        }
    }

    @MainActor private func inspectEvent(_ event: TrafficAlertEvent) {
        let focus = TrafficFocusTarget.forEvent(event)
        subtab = 0
        if let rawPreset = focus.preset, let parsed = TrafficPreset(rawValue: rawPreset) {
            preset = parsed
        }
        if let inc = focus.includeCurrent {
            includeCurrent = inc
        }
        bucketMinutes = focus.bucketMinutes ?? 0
        lockedStart = focus.lockedHour
        drilldownTarget = focus.drilldownTarget
        Task { await fetchQuery() }
    }

    private func metricCard(_ label: String, value: Int64, note: String, accent: Color) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(label).font(.caption.weight(.medium)).foregroundStyle(.secondary)
            Text(formatTrafficBytes(value))
                .font(.title3.weight(.semibold))
                .monospacedDigit()
                .foregroundStyle(accent)
                .lineLimit(1)
                .minimumScaleFactor(0.75)
            Text(note).font(.caption2).foregroundStyle(.secondary).lineLimit(1)
        }
        .padding(10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color(nsColor: .textBackgroundColor), in: RoundedRectangle(cornerRadius: 8))
        .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(Color.secondary.opacity(0.18)))
    }

    @ViewBuilder private var activeAlertBanner: some View {
        if let top = model.topActiveTrafficAlert, model.trafficUnreadCount > 0 {
            let tint: Color = top.isCritical ? .red : .orange
            HStack(spacing: 10) {
                Image(systemName: top.isCritical ? "exclamationmark.triangle.fill" : "bell.badge.fill")
                    .foregroundStyle(tint)
                VStack(alignment: .leading, spacing: 2) {
                    Text("\(top.ruleName)（共 \(model.trafficUnreadCount) 条未读）")
                        .font(.callout.weight(.semibold))
                    let targetInfo = (top.topTarget.isEmpty || top.topTarget == "(unknown)") ? "" : " · 主要目标 \(top.topTarget)"
                    Text("\(top.window) 窗口 \(formatTrafficBytes(top.actualBytes)) / 阈值 \(formatTrafficBytes(top.thresholdBytes))\(targetInfo)")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .monospacedDigit()
                }
                Spacer()
                Button("定位排查") { inspectEvent(top) }.controlSize(.small)
                Button("全部确认") {
                    Task { await runAlertAction(["action": "ack-all"]) }
                }.controlSize(.small).disabled(alertBusy)
                Button("静音 1h") {
                    Task { await runAlertAction(["action": "mute", "minutes": 60]) }
                }.controlSize(.small).disabled(alertBusy)
                Button("查看告警") { subtab = 1 }.controlSize(.small)
            }
            .padding(10)
            .background(tint.opacity(0.10), in: RoundedRectangle(cornerRadius: 9))
            .overlay(RoundedRectangle(cornerRadius: 9).strokeBorder(tint.opacity(0.35)))
        } else if let alerts = model.trafficAlerts, alerts.isGloballyMuted, let until = alerts.mutedUntil {
            HStack(spacing: 8) {
                Image(systemName: "bell.slash").foregroundStyle(.secondary)
                Text("流量告警已全局静音至 \(formatTrafficStamp(until))")
                    .font(.caption).foregroundStyle(.secondary)
                Spacer()
                Button("取消静音") {
                    Task { await runAlertAction(["action": "unmute"]) }
                }.controlSize(.small).disabled(alertBusy)
            }
            .padding(.horizontal, 10).padding(.vertical, 6)
            .background(Color.secondary.opacity(0.08), in: RoundedRectangle(cornerRadius: 8))
        }
    }

    private func fallbackNote(_ q: TrafficQueryResult) -> String? {
        if q.granularityFallback == true {
            switch q.granularityReason {
            case "minute_retention_exceeded":
                return "超出 48 小时分钟保留期，已按小时展示"
            case "no_minute_data_yet":
                return "当前时段暂无分钟明细，已按小时展示"
            case "minute_table_missing":
                return "账本尚未建立分钟表，已按小时展示"
            default:
                return "已自动回退到小时粒度"
            }
        }
        if let since = q.minuteDataSince, since > q.start {
            return "分钟明细自 \(formatShortClock(since)) 起"
        }
        return nil
    }

    private func trendChart(_ q: TrafficQueryResult) -> some View {
        let peak = max(q.buckets.map(\.total).max() ?? 0, 1)
        let effectiveMinutes = q.bucketMinutes ?? max(60, q.bucketHours * 60)
        let lockStartVal = q.lockedStart ?? q.lockedHour
        let barSpacing: CGFloat = q.buckets.count > 48 ? 1 : (q.buckets.count > 24 ? 2 : 3)
        let note = fallbackNote(q)
        return VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                Text("流量趋势（每柱 \(formatGranularityLabel(effectiveMinutes))）").font(.headline)
                if let lockStartVal {
                    let lockEnd = q.lockedEnd ?? (lockStartVal + TimeInterval(effectiveMinutes) * 60)
                    HStack(spacing: 5) {
                        Text("已锁定 \(formatTrafficStamp(lockStartVal)) – \(formatShortClock(lockEnd))")
                            .font(.caption.weight(.medium))
                        Button {
                            lockedStart = nil
                        } label: {
                            Image(systemName: "xmark.circle.fill")
                        }
                        .buttonStyle(.plain)
                        .accessibilityLabel("清除锁定时间段")
                    }
                    .padding(.horizontal, 8).padding(.vertical, 3)
                    .background(Color.accentColor.opacity(0.15), in: Capsule())
                } else if let note {
                    Text(note)
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                        .padding(.horizontal, 7).padding(.vertical, 2)
                        .background(Color.secondary.opacity(0.10), in: Capsule())
                }
                Spacer()
                Label("上传", systemImage: "square.fill").font(.caption).foregroundStyle(.teal)
                Label("下载", systemImage: "square.fill").font(.caption).foregroundStyle(.blue)
                Text("点击柱体锁定/取消锁定").font(.caption2).foregroundStyle(.secondary)
            }
            HStack(alignment: .bottom, spacing: barSpacing) {
                ForEach(q.buckets) { bucket in
                    let isSelected = lockStartVal.map { bucket.start <= $0 && $0 < bucket.end } ?? false
                    let isDimmed = lockStartVal != nil && !isSelected
                    let desc = bucket.recorded
                        ? "上传 \(formatTrafficBytes(bucket.upload)) · 下载 \(formatTrafficBytes(bucket.download))"
                        : "无记录"
                    Button {
                        lockedStart = isSelected ? nil : bucket.start
                    } label: {
                        VStack(spacing: 0) {
                            if bucket.recorded && bucket.total > 0 {
                                Rectangle().fill(Color.teal)
                                    .frame(height: max(bucket.upload > 0 ? 2 : 0, 82 * CGFloat(bucket.upload) / CGFloat(peak)))
                                Rectangle().fill(Color.blue)
                                    .frame(height: max(bucket.download > 0 ? 2 : 0, 82 * CGFloat(bucket.download) / CGFloat(peak)))
                            } else {
                                Rectangle().fill(Color.secondary.opacity(0.30)).frame(height: 2)
                            }
                        }
                        .frame(maxWidth: .infinity, minHeight: 86, alignment: .bottom)
                        .padding(.horizontal, q.buckets.count > 48 ? 0 : 1)
                        .opacity(isDimmed ? 0.40 : 1.0)
                        .background(isSelected ? Color.accentColor.opacity(0.18) : Color.clear)
                        .overlay(
                            RoundedRectangle(cornerRadius: 2)
                                .strokeBorder(isSelected ? Color.accentColor : Color.clear, lineWidth: 1.5)
                        )
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .help("\(formatTrafficStamp(bucket.start)) – \(formatShortClock(bucket.end)) · \(desc)")
                    .accessibilityLabel("\(formatTrafficStamp(bucket.start)) · \(desc)")
                }
            }
            HStack {
                Text(formatTrafficStamp(q.start))
                Spacer()
                Text("共 \(q.buckets.count) 柱")
                Spacer()
                Text(formatTrafficStamp(q.end))
            }
            .font(.caption2)
            .foregroundStyle(.secondary)
            .monospacedDigit()
        }
        .padding(10)
        .background(Color(nsColor: .textBackgroundColor), in: RoundedRectangle(cornerRadius: 9))
        .overlay(RoundedRectangle(cornerRadius: 9).strokeBorder(Color.secondary.opacity(0.16)))
    }

    private func routeSummaryView(_ routes: [TrafficQueryResult.RouteRow]) -> some View {
        let totalAll = max(routes.reduce(Int64(0)) { $0 + $1.total }, 1)
        return VStack(alignment: .leading, spacing: 6) {
            Text("采样路径汇总").font(.headline)
            ForEach(routes) { route in
                let ratio = CGFloat(route.total) / CGFloat(totalAll)
                HStack(spacing: 12) {
                    Text(formatRouteLabel(route.name))
                        .frame(width: 110, alignment: .leading)
                    GeometryReader { geo in
                        ZStack(alignment: .leading) {
                            Capsule().fill(Color.secondary.opacity(0.12))
                            Capsule()
                                .fill(route.name == "Residual-egress" ? Color.orange : Color.teal)
                                .frame(width: max(2, geo.size.width * ratio))
                        }
                    }.frame(height: 6)
                    Text("↑ \(formatTrafficBytes(route.upload))")
                        .font(.caption).monospacedDigit().frame(width: 88, alignment: .trailing)
                    Text("↓ \(formatTrafficBytes(route.download))")
                        .font(.caption).monospacedDigit().frame(width: 88, alignment: .trailing)
                }
            }
        }
        .padding(10)
        .background(Color(nsColor: .textBackgroundColor), in: RoundedRectangle(cornerRadius: 9))
        .overlay(RoundedRectangle(cornerRadius: 9).strokeBorder(Color.secondary.opacity(0.16)))
    }

    private func drilldownCard(_ d: TrafficQueryResult.Drilldown) -> some View {
        let peakVal = max(d.buckets.map(\.total).max() ?? 0, 1)
        return GroupBox {
            VStack(alignment: .leading, spacing: 10) {
                HStack(spacing: 8) {
                    Text(d.kind == "ip" ? "IP" : "域名")
                        .font(.caption2.weight(.semibold))
                        .padding(.horizontal, 6).padding(.vertical, 2)
                        .background(Color.accentColor.opacity(0.16), in: Capsule())
                    Text(d.target).font(.headline.monospaced()).textSelection(.enabled)
                        .lineLimit(1).truncationMode(.middle)
                    Spacer()
                    Button("以此目标建告警规则") {
                        ruleEditor = RuleEditorContext(rule: nil, prefillPattern: d.target)
                    }.controlSize(.small)
                    Button("关闭下钻") { drilldownTarget = nil }.controlSize(.small)
                }
                HStack(spacing: 16) {
                    Text("上传 \(formatTrafficBytes(d.upload))").monospacedDigit()
                    Text("下载 \(formatTrafficBytes(d.download))").monospacedDigit()
                    Text("总计 \(formatTrafficBytes(d.total))").monospacedDigit().fontWeight(.medium)
                    if let pk = d.peakBucket {
                        Text("峰值 \(formatTrafficStamp(pk.start)) (\(formatTrafficBytes(pk.total)))")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    Spacer()
                }
                HStack(alignment: .bottom, spacing: 2) {
                    ForEach(d.buckets) { b in
                        VStack(spacing: 0) {
                            if b.total > 0 {
                                Rectangle().fill(Color.teal)
                                    .frame(height: 36 * CGFloat(b.upload) / CGFloat(peakVal))
                                Rectangle().fill(Color.blue)
                                    .frame(height: 36 * CGFloat(b.download) / CGFloat(peakVal))
                            } else {
                                Rectangle().fill(Color.secondary.opacity(0.25)).frame(height: 1)
                            }
                        }
                        .frame(maxWidth: .infinity, minHeight: 38, alignment: .bottom)
                        .help("\(formatTrafficStamp(b.start)) – \(formatShortClock(b.end)) · ↑\(formatTrafficBytes(b.upload)) ↓\(formatTrafficBytes(b.download))")
                    }
                }
                HStack(alignment: .top, spacing: 24) {
                    VStack(alignment: .leading, spacing: 3) {
                        Text("链路分布").font(.caption.weight(.semibold)).foregroundStyle(.secondary)
                        ForEach(d.routes) { r in
                            Text("\(formatRouteLabel(r.name)) · \(formatTrafficBytes(r.total))")
                                .font(.caption).monospacedDigit()
                        }
                    }
                    VStack(alignment: .leading, spacing: 3) {
                        Text("来源分布").font(.caption.weight(.semibold)).foregroundStyle(.secondary)
                        ForEach(d.sources) { s in
                            Text("\(s.name) · \(formatTrafficBytes(s.total))")
                                .font(.caption).monospacedDigit()
                        }
                    }
                    Spacer()
                }
            }.padding(6)
        }
    }

    private func targetRanking(_ q: TrafficQueryResult) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text("目标排行（共 \(q.summary.targetCount) 项，显示前 \(q.targets.count)）").font(.headline)
                Spacer()
                Text("点击任意行查看单目标下钻趋势").font(.caption2).foregroundStyle(.secondary)
            }
            if q.targets.isEmpty {
                Text("当前筛选条件下没有采样的域名或 IP 记录。")
                    .font(.callout).foregroundStyle(.secondary).padding(.vertical, 8)
            } else {
                VStack(spacing: 0) {
                    HStack(spacing: 10) {
                        Text("目标").frame(maxWidth: .infinity, alignment: .leading)
                        Text("链路").frame(width: 98, alignment: .leading)
                        Text("来源").frame(width: 82, alignment: .leading)
                        Text("上传").frame(width: 76, alignment: .trailing)
                        Text("下载").frame(width: 76, alignment: .trailing)
                        Text("总计").frame(width: 76, alignment: .trailing)
                    }
                    .font(.caption.weight(.medium)).foregroundStyle(.secondary)
                    .padding(.horizontal, 10).frame(height: 26)
                    .background(Color(nsColor: .controlBackgroundColor))
                    Divider()
                    LazyVStack(spacing: 0) {
                        ForEach(q.targets) { row in
                            let selected = drilldownTarget == row.name
                            HStack(spacing: 10) {
                                HStack(spacing: 6) {
                                    Text(row.kind == "ip" ? "IP" : "域名")
                                        .font(.caption2)
                                        .padding(.horizontal, 4).padding(.vertical, 1)
                                        .background(
                                            (row.kind == "ip" ? Color.orange : Color.teal).opacity(0.15),
                                            in: Capsule()
                                        )
                                    Text(row.name)
                                        .lineLimit(1).truncationMode(.middle)
                                        .textSelection(.enabled)
                                }.frame(maxWidth: .infinity, alignment: .leading)
                                Text(row.routes.map(formatRouteLabel).joined(separator: ", "))
                                    .font(.caption).lineLimit(1).foregroundStyle(.secondary)
                                    .frame(width: 98, alignment: .leading)
                                Text(row.sources.joined(separator: ", "))
                                    .font(.caption).lineLimit(1).foregroundStyle(.secondary)
                                    .frame(width: 82, alignment: .leading)
                                Text(formatTrafficBytes(row.upload))
                                    .monospacedDigit().frame(width: 76, alignment: .trailing)
                                Text(formatTrafficBytes(row.download))
                                    .monospacedDigit().frame(width: 76, alignment: .trailing)
                                Text(formatTrafficBytes(row.total))
                                    .monospacedDigit().fontWeight(.medium).frame(width: 76, alignment: .trailing)
                            }
                            .font(.caption)
                            .padding(.horizontal, 10).frame(height: 28)
                            .background(selected ? Color.accentColor.opacity(0.12) : Color.clear)
                            .contentShape(Rectangle())
                            .onTapGesture {
                                drilldownTarget = selected ? nil : row.name
                            }
                            Divider().padding(.leading, 10)
                        }
                    }
                }
                .background(Color(nsColor: .textBackgroundColor))
                .clipShape(RoundedRectangle(cornerRadius: 8))
                .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(Color.secondary.opacity(0.18)))
            }
        }
    }

    @ViewBuilder private var analysisView: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                activeAlertBanner

                VStack(alignment: .leading, spacing: 8) {
                    let availableBuckets = result?.availableBuckets ?? preset.fallbackBuckets
                    let autoMin = result?.autoBucketMinutes ?? preset.autoBucketMinutes
                    HStack(spacing: 10) {
                        Picker("时间范围", selection: $preset) {
                            ForEach(TrafficPreset.allCases, id: \.self) { p in
                                Text(p.label).tag(p)
                            }
                        }
                        .pickerStyle(.segmented)
                        .labelsHidden()
                        .frame(width: 360)
                        .onChange(of: preset) { _, _ in
                            bucketMinutes = 0
                            lockedStart = nil
                        }

                        Picker("粒度", selection: $bucketMinutes) {
                            Text("自动（\(formatGranularityLabel(autoMin))）").tag(0)
                            ForEach(availableBuckets, id: \.self) { mins in
                                Text(formatGranularityLabel(mins)).tag(mins)
                            }
                        }
                        .frame(width: 145)
                        .onChange(of: bucketMinutes) { _, _ in lockedStart = nil }

                        Toggle("含当前时段", isOn: $includeCurrent)
                            .toggleStyle(.checkbox)
                            .font(.caption)
                            .onChange(of: includeCurrent) { _, _ in lockedStart = nil }
                        Spacer()
                    }
                    if preset == .custom {
                        HStack(spacing: 12) {
                            DatePicker("开始", selection: $customStart, displayedComponents: [.date, .hourAndMinute])
                                .labelsHidden()
                            Text("至").font(.caption).foregroundStyle(.secondary)
                            DatePicker("结束", selection: $customEnd, displayedComponents: [.date, .hourAndMinute])
                                .labelsHidden()
                            Spacer()
                        }
                    }
                    HStack(spacing: 8) {
                        TextField("搜索域名、* 通配符或 CIDR（如 74.125.0.0/16）", text: $searchText)
                            .textFieldStyle(.roundedBorder)
                        Picker("类型", selection: $targetKind) {
                            Text("全部目标").tag("all")
                            Text("仅域名").tag("domain")
                            Text("仅 IP").tag("ip")
                        }.labelsHidden().frame(width: 96)
                        Picker("链路", selection: $routeFilter) {
                            Text("全部链路").tag("all")
                            Text("Day8").tag("Day8-native")
                            Text("Day8 → 住宅").tag("Residual-egress")
                        }.labelsHidden().frame(width: 112)
                        Picker("来源", selection: $sourceFilter) {
                            Text("全部来源").tag("all")
                            ForEach(result?.availableSources ?? [], id: \.self) { src in
                                Text(src).tag(src)
                            }
                        }.labelsHidden().frame(width: 104)
                        Picker("排序", selection: $sortBy) {
                            Text("上传优先").tag("upload")
                            Text("下载优先").tag("download")
                            Text("总量优先").tag("total")
                        }.labelsHidden().frame(width: 96)
                    }
                }

                if failed {
                    Text("无法读取本机流量账本，请检查登录服务是否已启用流量统计。")
                        .font(.callout).foregroundStyle(.orange)
                }

                if let q = result {
                    let rollingNote: String = {
                        if let roll = q.rolling {
                            return roll.lower == roll.upper
                                ? "滚动 24h \(formatTrafficBytes(roll.lower))"
                                : "滚动 24h \(formatTrafficBytes(roll.lower)) – \(formatTrafficBytes(roll.upper))"
                        }
                        return q.totalsSource == "filtered" ? "当前为筛选采样合计" : "已记录 \(q.summary.recordedHours) / \(q.spanHours) 小时"
                    }()
                    let currentUpNote = q.current.map { "本小时 \(formatTrafficBytes($0.upload))" } ?? "本小时暂无记录"
                    HStack(spacing: 10) {
                        metricCard("总流量", value: q.summary.total, note: rollingNote, accent: .primary)
                        metricCard("上传流量", value: q.summary.upload, note: currentUpNote, accent: .teal)
                        metricCard("下载流量", value: q.summary.download,
                                   note: "目标 \(q.summary.targetCount) 项", accent: .blue)
                        metricCard("住宅出口上传", value: q.summary.residualUpload,
                                   note: "下载 \(formatTrafficBytes(q.summary.residualDownload))", accent: .orange)
                    }

                    trendChart(q)

                    if !q.routes.isEmpty {
                        routeSummaryView(q.routes)
                    }

                    if let drill = q.drilldown {
                        drilldownCard(drill)
                    }

                    targetRanking(q)

                    Text("总量按 Day8 适配器转发字节统计（排除 DIRECT）；带筛选条件时按采样连接合计。短连接可能遗漏。")
                        .font(.caption2).foregroundStyle(.secondary)
                } else if busy {
                    ProgressView("正在读取流量账本…")
                        .frame(maxWidth: .infinity, minHeight: 160)
                }
            }
            .padding(.trailing, 6)
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 10) {
                Text("Day8 流量监控").font(.title2.bold())
                Picker("流量子页", selection: $subtab) {
                    Text("流量分析").tag(0)
                    let unread = model.trafficUnreadCount
                    Text(unread > 0 ? "告警与规则 (\(unread))" : "告警与规则").tag(1)
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                .frame(width: 230)
                Spacer()
                if let result {
                    Text("读取于 \(formatTrafficStamp(result.asOf))")
                        .font(.caption).foregroundStyle(.secondary)
                }
                if busy || alertBusy { ProgressView().controlSize(.small) }
                Button("刷新") {
                    Task {
                        if subtab == 0 {
                            await fetchQuery()
                            await refreshAlerts(evaluate: false)
                        } else {
                            await refreshAlerts(evaluate: false)
                        }
                    }
                }.disabled(busy || alertBusy)
            }

            if !actionError.isEmpty {
                Text(actionError).font(.callout).foregroundStyle(.red)
            }

            if subtab == 0 {
                analysisView
            } else {
                TrafficAlertsCenterView(
                    state: model.trafficAlerts,
                    busy: alertBusy,
                    onRefresh: { eval in Task { await refreshAlerts(evaluate: eval) } },
                    onAction: { payload in Task { await runAlertAction(payload) } },
                    onSaveRuleOp: { payload in Task { await runRuleOp(payload) } },
                    onInspectEvent: { event in inspectEvent(event) },
                    onEditRule: { rule in ruleEditor = RuleEditorContext(rule: rule, prefillPattern: nil) }
                )
            }
            Spacer(minLength: 0)
        }
        .sheet(item: $ruleEditor) { ctx in
            AlertRuleEditorSheet(existing: ctx.rule, prefillPattern: ctx.prefillPattern) { state in
                model.trafficAlerts = state
                TrafficNotificationManager.shared.notifyIfNeeded(state: state)
            }
        }
        .onAppear {
            if let focus = model.pendingTrafficFocus {
                applyFocus(focus)
            }
        }
        .onChange(of: model.pendingTrafficFocus) { _, focus in
            if let focus { applyFocus(focus) }
        }
        .task(id: searchText) {
            do { try await Task.sleep(nanoseconds: 200_000_000) } catch { return }
            let trimmed = searchText.trimmingCharacters(in: .whitespaces)
            if debouncedQuery != trimmed {
                debouncedQuery = trimmed
            }
        }
        .task(id: queryTaskKey) {
            await fetchQuery()
        }
        .task {
            await model.pollTrafficAlerts(evaluate: false)
            while !Task.isCancelled {
                do { try await Task.sleep(nanoseconds: 30_000_000_000) } catch { return }
                if subtab == 0 {
                    await fetchQuery()
                }
                await model.pollTrafficAlerts(evaluate: false)
            }
        }
    }
}
