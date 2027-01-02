import Foundation
import SwiftUI
import UserNotifications

let trafficMB: Int64 = 1_000_000

func formatTrafficBytes(_ value: Int64) -> String {
    ByteCountFormatter.string(fromByteCount: value, countStyle: .decimal)
}

func formatTrafficStamp(_ value: TimeInterval) -> String {
    Date(timeIntervalSince1970: value).formatted(date: .abbreviated, time: .shortened)
}

func formatShortClock(_ value: TimeInterval) -> String {
    Date(timeIntervalSince1970: value).formatted(date: .omitted, time: .shortened)
}

func formatGranularityLabel(_ minutes: Int) -> String {
    if minutes >= 1440 {
        return "\(minutes / 1440) 天"
    }
    if minutes >= 60 {
        return "\(minutes / 60) 小时"
    }
    return "\(minutes) 分钟"
}

func formatRouteLabel(_ route: String) -> String {
    switch route {
    case "Day8-native": return "Day8"
    case "Residual-egress": return "Day8 → 住宅"
    case "all": return "全部链路"
    case "mixed": return "混合链路"
    default: return route
    }
}

func formatDirectionLabel(_ direction: String) -> String {
    switch direction {
    case "upload": return "上传"
    case "download": return "下载"
    case "total": return "总流量"
    default: return direction
    }
}

func formatTargetModeLabel(_ mode: String) -> String {
    mode == "per_target" ? "单目标" : "聚合总计"
}

struct TrafficQueryRequest: Encodable {
    var preset: String
    var start: Int64?
    var end: Int64?
    var includeCurrent: Bool
    var bucketMinutes: Int?
    var query: String
    var targetKind: String
    var route: String
    var source: String
    var sortBy: String
    var limit: Int
    var lockedStart: Int64?
    var lockedHour: Int64?
    var drilldownTarget: String?
}

struct TrafficQueryResult: Decodable {
    struct Counts: Decodable {
        let upload: Int64
        let download: Int64
        var total: Int64 { upload + download }
    }

    struct Summary: Decodable {
        let upload: Int64
        let download: Int64
        let total: Int64
        let residualUpload: Int64
        let residualDownload: Int64
        let recordedHours: Int
        let targetCount: Int
    }

    struct RollingRange: Decodable {
        let lower: Int64
        let upper: Int64
    }

    struct Bucket: Decodable, Identifiable {
        let start: TimeInterval
        let end: TimeInterval
        let hours: Int
        let minutes: Int?
        let upload: Int64
        let download: Int64
        let total: Int64
        let recorded: Bool
        var id: TimeInterval { start }
    }

    struct RouteRow: Decodable, Identifiable {
        let name: String
        let upload: Int64
        let download: Int64
        var id: String { name }
        var total: Int64 { upload + download }
    }

    struct TargetRow: Decodable, Identifiable {
        let name: String
        let kind: String
        let routes: [String]
        let sources: [String]
        let upload: Int64
        let download: Int64
        let total: Int64
        var id: String { name }
    }

    struct Drilldown: Decodable {
        let target: String
        let kind: String
        let upload: Int64
        let download: Int64
        let total: Int64
        let peakBucket: Bucket?
        let routes: [RouteRow]
        let sources: [RouteRow]
        let buckets: [Bucket]
    }

    let preset: String
    let start: TimeInterval
    let end: TimeInterval
    let asOf: TimeInterval
    let includeCurrent: Bool
    let bucketHours: Int
    let bucketMinutes: Int?
    let autoBucketMinutes: Int?
    let availableBuckets: [Int]?
    let granularityFallback: Bool?
    let granularityReason: String?
    let minuteDataSince: TimeInterval?
    let spanHours: Int
    let lockedStart: TimeInterval?
    let lockedHour: TimeInterval?
    let lockedEnd: TimeInterval?
    let totalsSource: String
    let summary: Summary
    let current: Counts?
    let rolling: RollingRange?
    let buckets: [Bucket]
    let routes: [RouteRow]
    let targets: [TargetRow]
    let availableSources: [String]
    let drilldown: Drilldown?
}

struct AlertCulprit: Decodable, Hashable {
    let target: String
    let bytes: Int64
    let route: String
}

struct TrafficAlertEvent: Decodable, Identifiable {
    let id: Int
    let createdAt: TimeInterval
    let ruleId: String
    let ruleName: String
    let level: String
    let window: String
    let bucketHour: TimeInterval
    let actualBytes: Int64
    let thresholdBytes: Int64
    let route: String
    let topTarget: String
    let topBytes: Int64
    let culprits: [AlertCulprit]
    let status: String

    var isCritical: Bool { level == "critical" }
    var isUnread: Bool { status == "unread" }
}

struct TrafficAlertRule: Codable, Identifiable, Equatable {
    var id: String
    var builtin: Bool
    var name: String
    var enabled: Bool
    var window: String
    var direction: String
    var route: String
    var targetMode: String
    var targetPattern: String
    var warnBytes: Int64
    var critBytes: Int64
    var cooldownMinutes: Int
}

struct TrafficAlertsState: Decodable {
    let unreadCount: Int
    let activeAlerts: [TrafficAlertEvent]
    let events: [TrafficAlertEvent]
    let rules: [TrafficAlertRule]
    let mutedUntil: TimeInterval?
    let ruleMutedUntil: [String: TimeInterval]
    let currentHourUpload: Int64
    let rolling24hUpload: Int64
    let topCulprit: String?
    let latestEventId: Int
    let evaluatedAt: TimeInterval?

    var isGloballyMuted: Bool {
        guard let mutedUntil else { return false }
        return mutedUntil > Date().timeIntervalSince1970
    }
}

struct TrafficFocusTarget: Equatable, Sendable {
    var subtab: Int
    var preset: String?
    var bucketMinutes: Int?
    var lockedHour: TimeInterval?
    var drilldownTarget: String?
    var includeCurrent: Bool?

    static func forEvent(_ event: TrafficAlertEvent) -> TrafficFocusTarget {
        let usableTarget = (event.topTarget.isEmpty || event.topTarget == "(unknown)") ? nil : event.topTarget
        let currentHour = floor(Date().timeIntervalSince1970 / 3600) * 3600
        let includesCurrent = event.bucketHour >= currentHour
        return TrafficFocusTarget(
            subtab: 0,
            preset: "24h",
            bucketMinutes: event.window == "1h" ? 60 : nil,
            lockedHour: event.window == "1h" ? event.bucketHour : nil,
            drilldownTarget: usableTarget,
            includeCurrent: includesCurrent
        )
    }

    static func fromNotification(userInfo: [AnyHashable: Any]) -> TrafficFocusTarget {
        let window = userInfo["window"] as? String
        let bucketHour = userInfo["bucketHour"] as? Double
        let rawTarget = userInfo["topTarget"] as? String
        let usableTarget = (rawTarget?.isEmpty == false && rawTarget != "(unknown)") ? rawTarget : nil
        let currentHour = floor(Date().timeIntervalSince1970 / 3600) * 3600
        let includesCurrent = bucketHour.map { $0 >= currentHour }
        return TrafficFocusTarget(
            subtab: 0,
            preset: "24h",
            bucketMinutes: window == "1h" ? 60 : nil,
            lockedHour: window == "1h" ? bucketHour : nil,
            drilldownTarget: usableTarget,
            includeCurrent: includesCurrent
        )
    }
}

@MainActor final class TrafficNotificationManager {
    static let shared = TrafficNotificationManager()
    private static let lastIdKey = "lastNotifiedTrafficAlertId"
    private var configured = false

    private var canUseNotifications: Bool {
        Bundle.main.bundleURL.pathExtension == "app" && Bundle.main.bundleIdentifier != nil
    }

    func configure(delegate: UNUserNotificationCenterDelegate) {
        guard canUseNotifications, !configured else { return }
        configured = true
        let center = UNUserNotificationCenter.current()
        center.delegate = delegate
        center.requestAuthorization(options: [.alert, .sound, .badge]) { _, _ in }
    }

    func notifyIfNeeded(state: TrafficAlertsState) {
        guard canUseNotifications else { return }
        let defaults = UserDefaults.standard
        let now = Date().timeIntervalSince1970
        let hasKey = defaults.object(forKey: Self.lastIdKey) != nil
        let lastId = hasKey ? defaults.integer(forKey: Self.lastIdKey) : -1

        let candidates: [TrafficAlertEvent]
        if !hasKey {
            // Avoid flooding historical alerts on first launch; only notify fresh unread events.
            candidates = state.activeAlerts
                .filter { $0.isUnread && (now - $0.createdAt) <= 300 }
                .sorted { $0.id < $1.id }
            defaults.set(state.latestEventId, forKey: Self.lastIdKey)
        } else {
            candidates = state.activeAlerts
                .filter { $0.isUnread && $0.id > lastId }
                .sorted { $0.id < $1.id }
            let nextId = max(lastId, state.latestEventId)
            if nextId != lastId {
                defaults.set(nextId, forKey: Self.lastIdKey)
            }
        }

        guard !candidates.isEmpty else { return }
        let center = UNUserNotificationCenter.current()

        if candidates.count > 3 {
            let first = candidates[candidates.count - 1]
            let content = UNMutableNotificationContent()
            content.title = "⚠ Day8 流量告警（新增 \(candidates.count) 条）"
            content.body = "最新：\(first.ruleName) · \(formatTrafficBytes(first.actualBytes)) / 阈值 \(formatTrafficBytes(first.thresholdBytes))"
            content.sound = candidates.contains(where: \.isCritical) ? .defaultCritical : .default
            content.userInfo = [
                "window": first.window,
                "bucketHour": first.bucketHour,
                "topTarget": first.topTarget,
                "eventId": first.id,
            ]
            let request = UNNotificationRequest(
                identifier: "traffic-alert-batch-\(first.id)",
                content: content,
                trigger: nil
            )
            center.add(request)
            return
        }

        for event in candidates {
            let content = UNMutableNotificationContent()
            content.title = event.isCritical
                ? "⚠ 流量严重告警 · \(event.ruleName)"
                : "流量预警 · \(event.ruleName)"
            let targetSuffix = (event.topTarget.isEmpty || event.topTarget == "(unknown)")
                ? ""
                : " · 主要目标 \(event.topTarget)"
            content.body = "\(event.window) 窗口 \(formatTrafficBytes(event.actualBytes))（阈值 \(formatTrafficBytes(event.thresholdBytes))）\(targetSuffix)"
            content.sound = event.isCritical ? .defaultCritical : .default
            content.userInfo = [
                "window": event.window,
                "bucketHour": event.bucketHour,
                "topTarget": event.topTarget,
                "eventId": event.id,
            ]
            let request = UNNotificationRequest(
                identifier: "traffic-alert-\(event.id)",
                content: content,
                trigger: nil
            )
            center.add(request)
        }
    }
}

struct AlertRuleEditorSheet: View {
    @Environment(\.dismiss) private var dismiss
    let existing: TrafficAlertRule?
    let prefillPattern: String?
    let onSaved: (TrafficAlertsState) -> Void

    @State private var name = ""
    @State private var enabled = true
    @State private var window = "1h"
    @State private var direction = "upload"
    @State private var route = "all"
    @State private var targetMode = "aggregate"
    @State private var targetPattern = ""
    @State private var warnMB = "150"
    @State private var critMB = "400"
    @State private var cooldown = "60"
    @State private var message = ""
    @State private var busy = false

    private var isBuiltin: Bool { existing?.builtin ?? false }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text(existing == nil ? "新增告警规则" : (isBuiltin ? "编辑内置规则" : "编辑告警规则"))
                .font(.title2.bold())
            Form {
                TextField("规则名称", text: $name)
                Toggle("启用此规则", isOn: $enabled)
                Picker("统计窗口", selection: $window) {
                    Text("1 小时（按整点）").tag("1h")
                    Text("24 小时（滚动窗口）").tag("24h")
                }
                Picker("统计方向", selection: $direction) {
                    Text("上传").tag("upload")
                    Text("下载").tag("download")
                    Text("总流量（上传 + 下载）").tag("total")
                }
                Picker("监控链路", selection: $route) {
                    Text("全部链路").tag("all")
                    Text("Day8 → 住宅").tag("Residual-egress")
                    Text("Day8").tag("Day8-native")
                }
                Picker("目标模式", selection: $targetMode) {
                    Text("聚合总计").tag("aggregate")
                    Text("单目标独立触发").tag("per_target")
                }
                TextField("目标过滤（可选）", text: $targetPattern,
                          prompt: Text("域名关键词、* 通配符或 CIDR，如 74.125.0.0/16"))
                TextField("预警阈值（MB）", text: $warnMB)
                TextField("严重阈值（MB）", text: $critMB)
                TextField("冷却时间（分钟，1–1440）", text: $cooldown)
            }
            .disabled(busy)
            Text("阈值按十进制 MB（1 MB = 1,000,000 字节）计算。内置规则不可删除，但可调整阈值或停用。")
                .font(.caption)
                .foregroundStyle(.secondary)
            if !message.isEmpty {
                Text(message).font(.callout).foregroundStyle(.red)
            }
            HStack {
                if busy {
                    ProgressView().controlSize(.small)
                    Text("正在保存并评估…").font(.caption).foregroundStyle(.secondary)
                }
                Spacer()
                Button("取消") { dismiss() }.disabled(busy)
                Button("保存规则") { Task { await save() } }
                    .buttonStyle(.borderedProminent)
                    .keyboardShortcut(.defaultAction)
                    .disabled(busy || name.trimmingCharacters(in: .whitespaces).isEmpty)
            }
        }
        .padding(22)
        .frame(width: 500)
        .onAppear {
            if let existing {
                name = existing.name
                enabled = existing.enabled
                window = existing.window
                direction = existing.direction
                route = existing.route
                targetMode = existing.targetMode
                targetPattern = existing.targetPattern
                warnMB = String(max(1, existing.warnBytes / trafficMB))
                critMB = String(max(1, existing.critBytes / trafficMB))
                cooldown = String(existing.cooldownMinutes)
            } else if let prefillPattern, !prefillPattern.isEmpty {
                name = "目标异常 · \(prefillPattern)"
                targetMode = "per_target"
                targetPattern = prefillPattern
                warnMB = "100"
                critMB = "300"
                cooldown = "60"
            }
        }
    }

    @MainActor private func save() async {
        guard !busy else { return }
        guard let w = Int64(warnMB.trimmingCharacters(in: .whitespaces)), w >= 1 else {
            message = "预警阈值须为不小于 1 的整数（MB）。"
            return
        }
        guard let c = Int64(critMB.trimmingCharacters(in: .whitespaces)), c >= w else {
            message = "严重阈值须为不小于预警阈值的整数（MB）。"
            return
        }
        guard let cd = Int(cooldown.trimmingCharacters(in: .whitespaces)), (1...1440).contains(cd) else {
            message = "冷却时间须在 1 到 1440 分钟之间。"
            return
        }
        busy = true
        message = ""
        defer { busy = false }

        var rulePayload: [String: Any] = [
            "name": name.trimmingCharacters(in: .whitespaces),
            "enabled": enabled,
            "window": window,
            "direction": direction,
            "route": route,
            "targetMode": targetMode,
            "targetPattern": targetPattern.trimmingCharacters(in: .whitespaces),
            "warnBytes": w * trafficMB,
            "critBytes": c * trafficMB,
            "cooldownMinutes": cd,
        ]
        if let existing {
            rulePayload["id"] = existing.id
            rulePayload["builtin"] = existing.builtin
        }
        do {
            let body = try JSONSerialization.data(withJSONObject: ["op": "upsert", "rule": rulePayload])
            let reply = try await runBridge(["traffic-alerts-rules"], input: body)
            if reply.ok, let state = reply.trafficAlerts {
                onSaved(state)
                dismiss()
            } else {
                message = reply.error ?? "保存规则失败，请检查输入参数。"
            }
        } catch {
            message = "无法连接后台网关服务。"
        }
    }
}

struct TrafficAlertsCenterView: View {
    let state: TrafficAlertsState?
    let busy: Bool
    let onRefresh: (_ evaluate: Bool) -> Void
    let onAction: ([String: Any]) -> Void
    let onSaveRuleOp: ([String: Any]) -> Void
    let onInspectEvent: (TrafficAlertEvent) -> Void
    let onEditRule: (TrafficAlertRule?) -> Void

    @State private var onlyUnread = false
    @State private var pendingDeleteRule: TrafficAlertRule?

    private var filteredEvents: [TrafficAlertEvent] {
        let all = state?.events ?? []
        return onlyUnread ? all.filter(\.isUnread) : all
    }

    private func levelBadge(_ event: TrafficAlertEvent) -> some View {
        Text(event.isCritical ? "严重" : "预警")
            .font(.caption2.weight(.semibold))
            .padding(.horizontal, 6)
            .padding(.vertical, 2)
            .foregroundStyle(.white)
            .background(event.isCritical ? Color.red : Color.orange, in: Capsule())
    }

    private func statusBadge(_ status: String) -> some View {
        let (label, color): (String, Color) = {
            switch status {
            case "unread": return ("未读", .red)
            case "muted": return ("已静音", .secondary)
            default: return ("已确认", .teal)
            }
        }()
        return Text(label)
            .font(.caption2.weight(.medium))
            .padding(.horizontal, 6)
            .padding(.vertical, 2)
            .foregroundStyle(color)
            .background(color.opacity(0.12), in: Capsule())
    }

    private func ruleSummary(_ rule: TrafficAlertRule) -> String {
        let pattern = rule.targetPattern.isEmpty ? "不限目标" : "匹配 \(rule.targetPattern)"
        return "\(rule.window) · \(formatDirectionLabel(rule.direction)) · \(formatRouteLabel(rule.route)) · \(formatTargetModeLabel(rule.targetMode)) · \(pattern) · 预警 \(rule.warnBytes / trafficMB) MB / 严重 \(rule.critBytes / trafficMB) MB · 冷却 \(rule.cooldownMinutes) 分"
    }

    private func eventCardColors(_ event: TrafficAlertEvent) -> (fill: Color, border: Color) {
        guard event.isUnread else {
            return (Color(nsColor: .textBackgroundColor), Color.secondary.opacity(0.16))
        }
        let base: Color = event.isCritical ? .red : .orange
        return (base.opacity(0.06), base.opacity(0.35))
    }

    private func eventRow(_ event: TrafficAlertEvent) -> some View {
        let colors = eventCardColors(event)
        let topCulprits = Array(event.culprits.prefix(3))
        return VStack(alignment: .leading, spacing: 5) {
            HStack(spacing: 8) {
                levelBadge(event)
                statusBadge(event.status)
                Text(event.ruleName).fontWeight(.semibold)
                Spacer()
                Text(formatTrafficStamp(event.createdAt))
                    .font(.caption).foregroundStyle(.secondary)
            }
            HStack(spacing: 12) {
                Text("\(event.window) 实际 \(formatTrafficBytes(event.actualBytes)) / 阈值 \(formatTrafficBytes(event.thresholdBytes))")
                    .font(.callout).monospacedDigit()
                Text(formatRouteLabel(event.route))
                    .font(.caption).foregroundStyle(.secondary)
                Spacer()
            }
            if !topCulprits.isEmpty {
                HStack(spacing: 6) {
                    Text("主要目标：").font(.caption).foregroundStyle(.secondary)
                    ForEach(Array(topCulprits.enumerated()), id: \.offset) { _, c in
                        Text("\(c.target) (\(formatTrafficBytes(c.bytes)))")
                            .font(.caption.monospaced())
                            .lineLimit(1)
                            .truncationMode(.middle)
                            .padding(.horizontal, 6).padding(.vertical, 2)
                            .background(Color.secondary.opacity(0.10), in: Capsule())
                    }
                }
            }
            HStack(spacing: 8) {
                Button("定位分析") { onInspectEvent(event) }
                    .controlSize(.small)
                if event.isUnread {
                    Button("确认") { onAction(["action": "ack", "eventId": event.id]) }
                        .controlSize(.small).disabled(busy)
                }
                Button("静音此规则 1h") {
                    onAction(["action": "mute", "ruleId": event.ruleId, "minutes": 60])
                }
                .controlSize(.small).disabled(busy)
                Spacer()
            }
        }
        .padding(10)
        .background(colors.fill, in: RoundedRectangle(cornerRadius: 8))
        .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(colors.border))
    }

    private func ruleRow(_ rule: TrafficAlertRule) -> some View {
        let mutedExp = state?.ruleMutedUntil[rule.id]
        let isRuleMuted = mutedExp.map { $0 > Date().timeIntervalSince1970 } ?? false
        let toggleBinding = Binding<Bool>(
            get: { rule.enabled },
            set: { next in
                let dict: [String: Any] = [
                    "id": rule.id,
                    "builtin": rule.builtin,
                    "name": rule.name,
                    "enabled": next,
                    "window": rule.window,
                    "direction": rule.direction,
                    "route": rule.route,
                    "targetMode": rule.targetMode,
                    "targetPattern": rule.targetPattern,
                    "warnBytes": rule.warnBytes,
                    "critBytes": rule.critBytes,
                    "cooldownMinutes": rule.cooldownMinutes,
                ]
                onSaveRuleOp(["op": "upsert", "rule": dict])
            }
        )
        return HStack(alignment: .center, spacing: 10) {
            Toggle("", isOn: toggleBinding)
                .labelsHidden()
                .toggleStyle(.switch)
                .controlSize(.small)
                .disabled(busy)
            VStack(alignment: .leading, spacing: 3) {
                HStack(spacing: 6) {
                    Text(rule.name).fontWeight(.medium)
                    Text(rule.builtin ? "内置" : "自定义")
                        .font(.caption2)
                        .padding(.horizontal, 5).padding(.vertical, 1)
                        .background(Color.secondary.opacity(0.14), in: Capsule())
                    if isRuleMuted, let mutedExp {
                        Text("静音至 \(formatShortClock(mutedExp))")
                            .font(.caption2)
                            .foregroundStyle(.orange)
                    }
                }
                Text(ruleSummary(rule))
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .monospacedDigit()
            }
            Spacer()
            if isRuleMuted {
                Button("取消静音") {
                    onAction(["action": "unmute", "ruleId": rule.id])
                }.controlSize(.small).disabled(busy)
            }
            Button("编辑") { onEditRule(rule) }
                .controlSize(.small).disabled(busy)
            if !rule.builtin {
                Button("删除", role: .destructive) {
                    pendingDeleteRule = rule
                }.controlSize(.small).disabled(busy)
            }
        }
        .padding(9)
        .background(Color(nsColor: .textBackgroundColor), in: RoundedRectangle(cornerRadius: 8))
        .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(Color.secondary.opacity(0.16)))
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                GroupBox {
                    VStack(alignment: .leading, spacing: 10) {
                        HStack(spacing: 8) {
                            Text("告警记录").font(.headline)
                            if let unread = state?.unreadCount, unread > 0 {
                                Text("\(unread) 条未读")
                                    .font(.caption.weight(.semibold))
                                    .padding(.horizontal, 7).padding(.vertical, 2)
                                    .foregroundStyle(.white)
                                    .background(Color.red, in: Capsule())
                            }
                            if let state, state.isGloballyMuted, let until = state.mutedUntil {
                                Text("已静音至 \(formatShortClock(until))")
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                            }
                            Spacer()
                            Picker("过滤", selection: $onlyUnread) {
                                Text("全部").tag(false)
                                Text("仅未读").tag(true)
                            }.pickerStyle(.segmented).labelsHidden().frame(width: 120)
                            Button("全部确认") {
                                onAction(["action": "ack-all"])
                            }.disabled(busy || (state?.unreadCount ?? 0) == 0)
                            Menu("静音") {
                                Button("静音 1 小时") { onAction(["action": "mute", "minutes": 60]) }
                                Button("静音 4 小时") { onAction(["action": "mute", "minutes": 240]) }
                                Button("静音 24 小时") { onAction(["action": "mute", "minutes": 1440]) }
                                if state?.isGloballyMuted == true {
                                    Divider()
                                    Button("取消全局静音") { onAction(["action": "unmute"]) }
                                }
                            }.disabled(busy)
                            Button("立即检测") { onRefresh(true) }.disabled(busy)
                        }

                        if filteredEvents.isEmpty {
                            Text(onlyUnread ? "当前没有未读告警。" : "暂无历史告警记录。")
                                .font(.callout)
                                .foregroundStyle(.secondary)
                                .padding(.vertical, 8)
                        } else {
                            LazyVStack(alignment: .leading, spacing: 8) {
                                ForEach(filteredEvents) { event in
                                    eventRow(event)
                                }
                            }
                        }
                    }.padding(6)
                }

                GroupBox {
                    VStack(alignment: .leading, spacing: 10) {
                        HStack {
                            Text("告警规则（\(state?.rules.count ?? 0)）").font(.headline)
                            Spacer()
                            Button("恢复内置默认") {
                                onSaveRuleOp(["op": "reset-defaults"])
                            }.disabled(busy)
                            Button {
                                onEditRule(nil)
                            } label: {
                                Label("新增规则", systemImage: "plus")
                            }
                            .buttonStyle(.borderedProminent)
                            .disabled(busy)
                        }

                        if let rules = state?.rules, !rules.isEmpty {
                            LazyVStack(alignment: .leading, spacing: 8) {
                                ForEach(rules) { rule in
                                    ruleRow(rule)
                                }
                            }
                        } else {
                            Text("正在加载规则或后台服务未响应。")
                                .font(.callout)
                                .foregroundStyle(.secondary)
                        }
                    }.padding(6)
                }
            }
            .padding(.trailing, 6)
        }
        .confirmationDialog(
            "确认删除此自定义规则？",
            isPresented: Binding(
                get: { pendingDeleteRule != nil },
                set: { if !$0 { pendingDeleteRule = nil } }
            ),
            presenting: pendingDeleteRule
        ) { rule in
            Button("删除「\(rule.name)」", role: .destructive) {
                onSaveRuleOp(["op": "delete", "id": rule.id])
                pendingDeleteRule = nil
            }
            Button("取消", role: .cancel) { pendingDeleteRule = nil }
        }
    }
}
