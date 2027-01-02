import AppKit
import Darwin
import SwiftUI
import UserNotifications

private let support = FileManager.default.homeDirectoryForCurrentUser
    .appendingPathComponent("Library/Application Support/Day8Gateway")
struct Route: Decodable, Identifiable {
    let id: String
    let name: String
    let available: Bool
}

struct Reply: Decodable {
    var traffic: TrafficReport?
    var query: TrafficQueryResult?
    var trafficAlerts: TrafficAlertsState?
    var residual: ResidualFields?
    var domainRules: [DomainRule]?
    var protectedDomains: [String]?
    var revision: String?
    var events: [ConnectionEvent]?
    var activeID: String?
    var activeName: String?
    var routes: [Route]?
    var delays: [String: Int]?
    var minutes: Int?
    var running: Bool?
    var measuredAt: Double?
    var origin: String?
    var probeFailed: Bool?
    struct Probe: Decodable { let online: Bool; let ms: Int?; let failures: Int? }
    var ok: Bool
    var nodes: [String: Probe]?
    var checkedAt: Double?
    var degraded: Bool?
    var degradedNodes: [String]?
    var degradedSince: Double?
    var connections: Int?
    var systemTunnel: String?
    var upload: Int?
    var download: Int?
    var routingMode: String?
    var enabled: Bool?
    var port: Int?
    var allowedNetworks: [String]?
    struct LANClient: Decodable, Identifiable {
        let ip: String
        let connections: Int
        var id: String { ip }
    }
    var clients: [LANClient]?
    var targets: [String]?
    var identities: [String: String]?
    var contexts: [String]?
    var current: String?
    var error: String?
}

func runBridge(_ arguments: [String], input: Data? = nil) async throws -> Reply {
    try await Task.detached {
        let process = Process()
        process.executableURL = support.appendingPathComponent(".venv/bin/python")
        if arguments == ["traffic-report"] {
            guard let script = Bundle.main.url(forResource: "traffic_report", withExtension: "py") else {
                throw CocoaError(.fileNoSuchFile)
            }
            process.arguments = ["-I", script.path]
        } else {
            process.arguments = ["-m", "day8_gateway.desktop"] + arguments
        }
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        process.environment = ["HOME": home, "PYTHONPATH": support.appendingPathComponent("src").path,
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/Applications/Docker.app/Contents/Resources/bin:/usr/bin:/bin",
            "SSH_AUTH_SOCK": ProcessInfo.processInfo.environment["SSH_AUTH_SOCK"] ?? ""]
        let pipe = Pipe()
        process.standardOutput = pipe
        process.standardError = FileHandle.nullDevice
        let inputPipe = input.map { _ in Pipe() }
        if let inputPipe { process.standardInput = inputPipe }
        try process.run()
        if let input, let inputPipe {
            defer { try? inputPipe.fileHandleForWriting.close() }
            try inputPipe.fileHandleForWriting.write(contentsOf: input)
        }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        return try JSONDecoder().decode(Reply.self, from: data)
    }.value
}

@MainActor final class Dashboard: ObservableObject {
    @Published var selectedTab = 0
    @Published var trafficAlerts: TrafficAlertsState?
    @Published var pendingTrafficFocus: TrafficFocusTarget?
    @Published var savedRoutes = [Route]()
    @Published var official: [VendorRoute]?
    @Published var officialTime: Date?
    @Published var activeID: String?
    @Published var activeName: String?
    @Published var delays = [String: Int]()
    @Published var routeMessage = ""
    @Published var measuringRoutes = false
    @Published var measuredAt: Date?
    @Published var interval: Int?
    @Published var scheduledRunning = false
    @Published var lastOrigin: String?
    @Published var probeFailed = false
    @Published var snapshot: Reply?
    @Published var checked: Date?
    @Published var serviceReachable = true
    @Published var degradedNodes = [String]()
    @Published var degradedSince: Date?
    @Published var busy = false
    @Published var checking = false
    @Published var changingRouting = false
    @Published var routingMode: String?
    @Published var routingError = ""
    @Published var info = ""
    @Published var exitStatus = "尚未核验"
    @Published var containers = [String]()
    @Published var selected = ""
    var identities = [String: String]()
    var listedContext = ""
    @Published var history = [String: [Int?]]()
    private var monitorTask: Task<Void, Never>?
    private var lastSampleAt: Double?

    var isDirectMode: Bool { routingMode == "direct" }
    var isDay8Degraded: Bool { !isDirectMode && degradedNodes.contains("Day8-native") }
    var isResidualDegraded: Bool { !isDirectMode && degradedNodes.contains("Residual-egress") }
    var trafficUnreadCount: Int { trafficAlerts?.unreadCount ?? 0 }
    var hasTrafficAlert: Bool { trafficUnreadCount > 0 }
    var hasCriticalTrafficAlert: Bool {
        trafficAlerts?.activeAlerts.contains(where: \.isCritical) ?? false
    }
    var topActiveTrafficAlert: TrafficAlertEvent? {
        guard let active = trafficAlerts?.activeAlerts, !active.isEmpty else { return nil }
        return active.first(where: \.isCritical) ?? active.first
    }
    var hasHealthAlert: Bool { !serviceReachable || (!isDirectMode && !degradedNodes.isEmpty) }
    var hasAlert: Bool { hasHealthAlert || hasTrafficAlert }

    var visibleRoutes: [Route] {
        guard let official else { return savedRoutes }
        let available = Set(savedRoutes.filter(\.available).map(\.id))
        return official.map { Route(id: $0.id, name: $0.name, available: available.contains($0.id)) }
    }

    func readRoutes() async {
        let reply = try? await runBridge(["routes"])
        if let rows = reply?.routes { savedRoutes = rows }
        activeID = reply?.activeID
        activeName = reply?.activeName
    }

    func displaySchedule(_ reply: Reply) {
        guard let minutes = reply.minutes else { return }
        interval = minutes
        scheduledRunning = reply.running ?? false
        measuredAt = reply.measuredAt.map(Date.init(timeIntervalSince1970:))
        delays = reply.delays ?? [:]
        lastOrigin = reply.origin
        probeFailed = reply.probeFailed ?? false
    }

    func readSchedule() async {
        if let reply = try? await runBridge(["probe-status"]), reply.ok { displaySchedule(reply) }
    }

    func setInterval(_ minutes: Int) async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        if let reply = try? await runBridge(["probe-interval", String(minutes)]), reply.ok {
            displaySchedule(reply)
        } else { routeMessage = "保存定时间隔失败，请检查登录服务。" }
    }

    func refreshOfficial() async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        await readRoutes()
        do {
            official = try await Task.detached { try VendorPanel.read() }.value
            officialTime = Date()
            routeMessage = ""
        } catch {
            routeMessage = (error as? VendorPanel.Failure)?.rawValue ?? "读取官方面板失败。"
        }
    }

    func manageRoutes(_ args: [String]) async {
        guard !busy else { return }
        busy = true
        measuringRoutes = args.first == "route-delays"
        defer { busy = false; measuringRoutes = false }
        routeMessage = measuringRoutes ? "" : "正在验证线路…"
        do {
            let reply = try await runBridge(args)
            if args.first == "route-delays" { displaySchedule(reply) }
            if args.first == "import-routes" && reply.ok { delays = [:]; measuredAt = nil }
            await readRoutes()
            if !reply.ok { routeMessage = "操作失败，请核对线路参数和住宅出口。"; return }
            if args.first == "select-route" {
                routeMessage = "已验证住宅出口，当前线路为 " + (activeName ?? "未知")
                await refresh()
            } else {
                routeMessage = args.first == "route-delays" ? "" : "已更新加密连接参数。"
            }
        } catch { routeMessage = "管理服务未响应，请检查后台服务。" }
    }

    private func applyHealth(_ reply: Reply?) {
        guard let reply, reply.ok else {
            serviceReachable = false
            return
        }
        serviceReachable = true
        snapshot = reply
        if !changingRouting, let mode = reply.routingMode { routingMode = mode }
        degradedNodes = reply.degradedNodes ?? []
        degradedSince = reply.degradedSince.map(Date.init(timeIntervalSince1970:))
        let isNewSample: Bool
        if let ts = reply.checkedAt {
            checked = Date(timeIntervalSince1970: ts)
            isNewSample = lastSampleAt != ts
            lastSampleAt = ts
        } else {
            checked = Date()
            isNewSample = true
        }
        guard isNewSample, let nodes = reply.nodes else { return }
        for name in ["Day8-native", "Residual-egress"] {
            var samples = history[name] ?? []
            guard let probe = nodes[name] else { continue }
            samples.append(probe.ms)
            history[name] = Array(samples.suffix(20))
        }
    }

    func pollHealthStatus() async {
        let reply = try? await runBridge(["health-status"])
        applyHealth(reply)
    }

    func pollTrafficAlerts(evaluate: Bool = false) async {
        let args = evaluate ? ["traffic-alerts", "--evaluate"] : ["traffic-alerts"]
        if let reply = try? await runBridge(args), reply.ok, let state = reply.trafficAlerts {
            trafficAlerts = state
            TrafficNotificationManager.shared.notifyIfNeeded(state: state)
        }
    }

    func applyTrafficAlertAction(_ payload: [String: Any]) async -> String? {
        do {
            let body = try JSONSerialization.data(withJSONObject: payload)
            let reply = try await runBridge(["traffic-alerts-action"], input: body)
            if reply.ok, let state = reply.trafficAlerts {
                trafficAlerts = state
                TrafficNotificationManager.shared.notifyIfNeeded(state: state)
                return nil
            }
            return reply.error ?? "告警操作失败。"
        } catch {
            return "无法连接后台网关服务。"
        }
    }

    func saveTrafficAlertRules(_ payload: [String: Any]) async -> String? {
        do {
            let body = try JSONSerialization.data(withJSONObject: payload)
            let reply = try await runBridge(["traffic-alerts-rules"], input: body)
            if reply.ok, let state = reply.trafficAlerts {
                trafficAlerts = state
                TrafficNotificationManager.shared.notifyIfNeeded(state: state)
                return nil
            }
            return reply.error ?? "保存规则失败。"
        } catch {
            return "无法连接后台网关服务。"
        }
    }

    func openTrafficMonitor(focus: TrafficFocusTarget? = nil) {
        selectedTab = 6
        if let focus {
            pendingTrafficFocus = focus
        }
    }

    func startBackgroundMonitor() {
        guard monitorTask == nil else { return }
        monitorTask = Task { @MainActor [weak self] in
            guard let self else { return }
            await self.pollHealthStatus()
            await self.pollTrafficAlerts()
            await self.readRoutes()
            while !Task.isCancelled {
                do { try await Task.sleep(nanoseconds: 10_000_000_000) } catch { return }
                await self.pollHealthStatus()
                await self.pollTrafficAlerts()
            }
        }
    }

    func refresh() async {
        guard !checking else { return }
        checking = true
        defer { checking = false }
        let reply = try? await runBridge(["health"])
        applyHealth(reply)
    }

    func setRoutingMode(_ mode: String) async {
        guard !changingRouting else { return }
        changingRouting = true
        defer { changingRouting = false }
        routingError = ""
        if let reply = try? await runBridge(["set-routing-mode", mode]), reply.ok {
            routingMode = reply.routingMode
            exitStatus = "尚未核验"
            snapshot = nil
            checked = nil
            degradedNodes = []
            degradedSince = nil
            lastSampleAt = nil
            history.removeAll()
        } else {
            routingError = "切换失败，请检查网关后台服务。"
        }
    }

    func action(_ args: [String]) async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        info = ""
        if args.first == "verify" { exitStatus = "核验中…" }
        do {
            let result = try await runBridge(args)
            switch args.first {
            case "verify":
                exitStatus = result.ok ? "出口匹配" : "核验失败"
            case "targets":
                listedContext = args[1]
                identities = result.identities ?? [:]
                containers = result.targets ?? []
                selected = containers.first ?? ""
                info = result.ok ? (containers.isEmpty ? "该 Context 没有运行中的 Day8 网关容器。" : "") : "无法连接该 Docker Context。"
            case "sync-official" where result.error == "NoExportedNode":
                info = "这版 Day8 的本地配置没有可导入的 Muon 节点。当前网关继续使用原节点。"
            case "push":
                info = result.ok ? "容器线路已更新，ChatGPT 出口核验通过。" : "容器更新失败，请检查 SSH 连接、容器版本和 vault 是否匹配。"
            case "sync-official", "import":
                info = result.ok ? "配置已生效，ChatGPT 出口核验通过。" : "更新失败。请检查节点文件、容器版本和 vault 是否匹配。"
                await refresh()
            default: break
            }
        } catch {
            if args.first == "verify" { exitStatus = "核验失败" }
            info = "未连接管理服务。请检查本机原生部署和登录服务。"
        }
    }
    func vendor() {
        guard let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: "com.niceax.d8-desktop") else {
            info = "未找到 Day8 官方桌面客户端。"; return
        }
        NSWorkspace.shared.openApplication(at: url, configuration: .init()) { _, err in
            if err != nil { Task { @MainActor in self.info = "无法前往 Day8 账号与充值。" } }
        }
    }
}

private struct RouteMeasurements: View {
    @ObservedObject var model: Dashboard
    @State private var order: Order = .latency

    private enum Order: String, CaseIterable {
        case latency = "延迟优先", catalog = "目录顺序", failures = "失败优先"
    }
    private let mint = Color(red: 0.48, green: 0.93, blue: 0.81)
    private let teal = Color(red: 0.08, green: 0.54, blue: 0.47)

    private var rows: [Route] { model.visibleRoutes }
    private var successful: [(route: Route, delay: Int)] {
        rows.compactMap { row in
            guard let ms = model.delays[row.id], ms >= 0 else { return nil }
            return (row, ms)
        }
    }
    private var sortedRows: [Route] {
        guard order != .catalog else { return rows }
        func rank(_ id: String) -> (Int, Int) {
            guard let ms = model.delays[id] else { return (2, 0) }
            if ms < 0 { return (order == .failures ? 0 : 1, 0) }
            return (order == .failures ? 1 : 0, ms)
        }
        return rows.enumerated().sorted { left, right in
            let a = rank(left.element.id), b = rank(right.element.id)
            return a == b ? left.offset < right.offset : a < b
        }.map(\.element)
    }

    private func metric(_ title: String, value: String, note: String, icon: String) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            Label(title, systemImage: icon).font(.subheadline.weight(.medium)).foregroundStyle(mint)
            Text(value).font(.system(size: 25, weight: .semibold, design: .rounded)).monospacedDigit()
                .foregroundStyle(.white).lineLimit(1).minimumScaleFactor(0.7)
            Text(note).font(.caption).foregroundStyle(Color.white.opacity(0.85)).lineLimit(1)
        }.frame(maxWidth: .infinity, alignment: .leading)
    }

    private var overview: some View {
        let best = successful.min { $0.delay < $1.delay }
        let active = model.activeID.flatMap { model.delays[$0] }
        let measured = rows.compactMap { model.delays[$0.id] }
        let failed = measured.filter { $0 < 0 }.count
        return HStack(spacing: 20) {
            metric("当前线路", value: model.activeName ?? "未知",
                   note: active.map { $0 >= 0 ? "HTTPS  \($0) ms" : "HTTPS 探测失败" } ?? "等待 HTTPS 测速",
                   icon: "antenna.radiowaves.left.and.right")
            Rectangle().fill(.white.opacity(0.20)).frame(width: 1)
            metric("最低延迟", value: best.map { "\($0.delay) ms" } ?? "—",
                   note: best?.route.name ?? "暂无成功样本", icon: "bolt.fill")
            Rectangle().fill(.white.opacity(0.20)).frame(width: 1)
            metric("探测成功", value: measured.isEmpty ? "—" : "\(successful.count) / \(measured.count)",
                   note: measured.isEmpty ? "共 \(rows.count) 条线路" : "\(failed) 条失败 · \(rows.count - measured.count) 条未测",
                   icon: "checkmark.circle")
        }
        .padding(.horizontal, 20).padding(.vertical, 15)
        .frame(height: 98)
        .background(LinearGradient(colors: [Color(red: 0.07, green: 0.18, blue: 0.22),
                                             Color(red: 0.09, green: 0.29, blue: 0.29)],
                                   startPoint: .topLeading, endPoint: .bottomTrailing),
                    in: RoundedRectangle(cornerRadius: 13))
    }

    private func dataRow(_ row: Route, maxDelay: Int) -> some View {
        let current = model.activeID == row.id
        let ms = model.delays[row.id]
        let official = model.official?.first { $0.id == row.id }?.latency
        return HStack(spacing: 12) {
            HStack(spacing: 7) {
                Image(systemName: current ? "checkmark.circle.fill" : "circle")
                    .foregroundStyle(current ? teal : Color.secondary.opacity(0.45))
                    .accessibilityHidden(true)
                Text(row.name).fontWeight(current ? .semibold : .regular).lineLimit(1)
            }.frame(maxWidth: .infinity, alignment: .leading)
            HStack(spacing: 6) {
                let good = ms.map { $0 >= 0 } ?? false
                GeometryReader { geo in
                    ZStack(alignment: .leading) {
                        Capsule().fill(Color.secondary.opacity(0.12))
                        if good, let ms {
                            Capsule().fill(current ? teal : Color.accentColor.opacity(0.70))
                                .frame(width: max(2, geo.size.width * CGFloat(ms) / CGFloat(maxDelay)))
                        }
                    }
                }.frame(width: 58, height: 4).accessibilityHidden(true)
                Text(ms.map { $0 < 0 ? "失败" : "\($0) ms" } ?? "未测")
                    .monospacedDigit().foregroundStyle(ms == nil ? Color.secondary : (good ? Color.primary : Color.red))
                    .frame(width: 68, alignment: .trailing)
            }.frame(width: 132, alignment: .trailing)
            Text(official.map { "\($0) ms" } ?? "—").monospacedDigit().foregroundStyle(.secondary)
                .frame(width: 74, alignment: .trailing)
            Group {
                if current {
                    Text("使用中").font(.caption.weight(.semibold)).foregroundStyle(teal)
                } else if row.available {
                    Button("切换") { Task { await model.manageRoutes(["select-route", row.id]) } }
                        .controlSize(.small).disabled(model.busy)
                        .accessibilityLabel("切换到" + row.name)
                } else { Text("不可切换").font(.caption).foregroundStyle(.secondary).help("缺少连接参数或线路维护中") }
            }.frame(width: 62, alignment: .trailing)
        }
        .padding(.horizontal, 14).frame(height: 35)
        .background(current ? teal.opacity(0.10) : Color.clear)
    }

    var body: some View {
        let maximum = max(1, successful.map(\.delay).max() ?? 1)
        VStack(alignment: .leading, spacing: 12) {
            overview
            HStack(spacing: 9) {
                Text("线路列表").font(.headline)
                Text("\(rows.count)").monospacedDigit().font(.caption).foregroundStyle(.secondary)
                Spacer()
                Picker("排序", selection: $order) {
                    ForEach(Order.allCases, id: \.self) { Text($0.rawValue).tag($0) }
                }.labelsHidden().fixedSize()
                Button("刷新官方列表") { Task { await model.refreshOfficial() } }.disabled(model.busy)
                Button { Task { await model.manageRoutes(["route-delays"]) } } label: {
                    Label((model.measuringRoutes || model.scheduledRunning) ? "测速中…" : "全部测速", systemImage: "waveform.path.ecg")
                }.buttonStyle(.borderedProminent).disabled(model.busy || model.scheduledRunning)
            }
            VStack(spacing: 0) {
                HStack(spacing: 12) {
                    Text("线路").frame(maxWidth: .infinity, alignment: .leading)
                    Text("HTTPS 延迟").frame(width: 132, alignment: .trailing)
                    Text("官方延迟").frame(width: 74, alignment: .trailing)
                    Text("操作").frame(width: 62, alignment: .trailing)
                }.font(.caption.weight(.medium)).foregroundStyle(.secondary)
                    .padding(.horizontal, 14).frame(height: 30)
                    .background(Color(nsColor: .controlBackgroundColor))
                Divider()
                ScrollView {
                    LazyVStack(spacing: 0) {
                        ForEach(sortedRows) { route in
                            dataRow(route, maxDelay: maximum)
                            Divider().padding(.leading, 14)
                        }
                        if rows.isEmpty { Text("暂无线路").foregroundStyle(.secondary).padding() }
                    }
                }
            }
            .background(Color(nsColor: .textBackgroundColor))
            .clipShape(RoundedRectangle(cornerRadius: 9))
            .overlay(RoundedRectangle(cornerRadius: 9).strokeBorder(Color.secondary.opacity(0.2)))
            HStack {
                if model.measuringRoutes || model.scheduledRunning { ProgressView().controlSize(.small); Text("正在探测 · 最多 4 条并发") }
                else if model.probeFailed { Text("上次探测未完成").foregroundStyle(.orange) }
                else if let time = model.measuredAt {
                    Text((model.lastOrigin == "scheduled" ? "后台测速 " : "手动测速 ") + time.formatted(date: .abbreviated, time: .standard))
                }
                Spacer()
                Menu {
                    ForEach([0, 5, 15, 30, 60], id: \.self) { minutes in
                        Button {
                            Task { await model.setInterval(minutes) }
                        } label: {
                            let title = minutes == 0 ? "关闭" : "每 " + String(minutes) + " 分钟"
                            if model.interval == minutes { Label(title, systemImage: "checkmark") }
                            else { Text(title) }
                        }
                    }
                } label: {
                    Label(model.interval.map { $0 == 0 ? "定时测速已关闭" : "每 " + String($0) + " 分钟测速" } ?? "后台定时测速",
                          systemImage: "clock")
                }.fixedSize().disabled(model.busy)
                Text(model.officialTime.map { "官方列表 " + $0.formatted(date: .omitted, time: .standard) } ?? "本机加密目录")
            }.font(.caption).foregroundStyle(.secondary)
            if !model.routeMessage.isEmpty { Text(model.routeMessage).font(.callout).textSelection(.enabled) }
        }
        .task {
            while !Task.isCancelled {
                await model.readSchedule()
                do { try await Task.sleep(nanoseconds: 5_000_000_000) } catch { return }
            }
        }
    }
}

private struct LANProxyView: View {
    @State private var endpoints = [String]()
    @State private var status = "正在读取…"
    @State private var clients: [Reply.LANClient]?

    private func readEndpoints() async {
        guard let reply = try? await runBridge(["lan-monitor"]), reply.ok,
              let enabled = reply.enabled, let port = reply.port, let networks = reply.allowedNetworks else {
            endpoints = []
            clients = nil
            status = "无法读取代理状态"
            return
        }
        let addresses = enabled ? Self.addresses(in: networks) : []
        endpoints = addresses.map { "\($0):\(port)" }
        clients = reply.clients?.filter { !addresses.contains($0.ip) }
        status = enabled ? "当前网络没有符合接入网段的 IPv4 地址" : "局域网代理已关闭"
    }

    private static func addresses(in networks: [String]) -> [String] {
        let subnets = networks.compactMap { value -> (UInt32, UInt32)? in
            let parts = value.split(separator: "/")
            var network = in_addr()
            guard parts.count == 2, let prefix = Int(parts[1]), (0...32).contains(prefix),
                  inet_pton(AF_INET, String(parts[0]), &network) == 1 else { return nil }
            let mask = UInt32.max << (32 - prefix)
            return (UInt32(bigEndian: network.s_addr) & mask, mask)
        }
        var first: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&first) == 0, let first else { return [] }
        defer { freeifaddrs(first) }
        var result = Set<String>()
        for node in sequence(first: first, next: { $0.pointee.ifa_next }) {
            let interface = node.pointee
            let flags = Int32(bitPattern: interface.ifa_flags)
            guard flags & (IFF_UP | IFF_RUNNING) == (IFF_UP | IFF_RUNNING),
                  flags & (IFF_LOOPBACK | IFF_POINTOPOINT) == 0,
                  let address = interface.ifa_addr, address.pointee.sa_family == AF_INET else { continue }
            var ip = address.withMemoryRebound(to: sockaddr_in.self, capacity: 1) { $0.pointee.sin_addr }
            let number = UInt32(bigEndian: ip.s_addr)
            guard number >> 24 != 127, subnets.contains(where: { number & $0.1 == $0.0 }) else { continue }
            var buffer = [CChar](repeating: 0, count: Int(INET_ADDRSTRLEN))
            if inet_ntop(AF_INET, &ip, &buffer, socklen_t(buffer.count)) != nil {
                result.insert(String(cString: buffer))
            }
        }
        return result.sorted()
    }

    var body: some View {
        GroupBox {
            VStack(alignment: .leading, spacing: 6) {
                Text("局域网接入").font(.headline)
                if endpoints.isEmpty {
                    Text(status).foregroundStyle(.secondary)
                } else {
                    ForEach(endpoints, id: \.self) { endpoint in
                        HStack {
                            Text(endpoint).font(.body.monospaced()).textSelection(.enabled)
                            Text("HTTP / SOCKS5").foregroundStyle(.secondary)
                            Spacer()
                            Button("复制地址") {
                                NSPasteboard.general.clearContents()
                                NSPasteboard.general.setString(endpoint, forType: .string)
                            }
                            .accessibilityLabel("复制地址 \(endpoint)")
                        }
                    }
                    Divider()
                    if let clients {
                        if clients.isEmpty {
                            Text("当前无活跃客户端").foregroundStyle(.secondary)
                        } else {
                            Text("活跃客户端（\(clients.count)）").font(.subheadline.bold())
                            ScrollView {
                                LazyVStack(spacing: 0) {
                                    ForEach(clients) { client in
                                        HStack {
                                            Text(client.ip).font(.body.monospaced()).textSelection(.enabled)
                                            Spacer()
                                            Text("\(client.connections) 个 TCP 连接").monospacedDigit()
                                        }.frame(height: 24)
                                    }
                                }
                            }.frame(height: CGFloat(min(clients.count, 4)) * 24)
                        }
                    } else {
                        Text("暂时无法读取客户端连接").foregroundStyle(.secondary)
                    }
                }
            }.frame(maxWidth: .infinity, alignment: .leading).padding(6)
        }.task {
            while !Task.isCancelled {
                await readEndpoints()
                do { try await Task.sleep(nanoseconds: 5_000_000_000) } catch { return }
            }
        }
    }
}

private struct Panel: View {
    @ObservedObject var model: Dashboard
    let onHideToBackground: () -> Void
    @AppStorage("dockerContext") private var context = ""
    @State private var contexts = [String]()
    @State private var editingResidual = false
    var body: some View {
        let tab = model.selectedTab
        VStack(alignment: .leading, spacing: 16) {
            HStack(spacing: 10) {
                if let icon = NSApp.applicationIconImage {
                    Image(nsImage: icon).resizable().interpolation(.high).frame(width: 28, height: 28)
                } else {
                    Image(systemName: "point.3.connected.trianglepath.dotted").foregroundStyle(.tint)
                }
                Text("Day8 Gateway").font(.title2.bold())
                Spacer()
                Button {
                    onHideToBackground()
                } label: {
                    Label("后台常驻", systemImage: "menubar.rectangle")
                }
                .controlSize(.small)
                .help("关闭管理窗口并隐藏程序坞图标，仅保留顶部菜单栏常驻")
                Menu(model.routingMode == "direct" ? "全局直连" : (model.routingMode == "day8" ? "Day8 分流" : "全局路由")) {
                    Button("关闭 Day8，全部直连") { Task { await model.setRoutingMode("direct") } }
                    Button("恢复 Day8 分流") { Task { await model.setRoutingMode("day8") } }
                }.fixedSize().disabled(model.changingRouting)
                if model.checking || model.busy { ProgressView().controlSize(.small) }
            }
            if !model.routingError.isEmpty { Text(model.routingError).foregroundStyle(.red) }
            Picker("视图", selection: $model.selectedTab) {
                Text("线路监测").tag(0)
                Text("Day8 线路").tag(3)
                Text("域名路由").tag(4)
                Text("连接日志").tag(5)
                Text(model.trafficUnreadCount > 0 ? "流量统计 (\(model.trafficUnreadCount))" : "流量统计").tag(6)
                Text("配置与账户").tag(1)
                Text("Linux 容器").tag(2)
            }.pickerStyle(.segmented).labelsHidden()
            if tab == 0 {
                if let top = model.topActiveTrafficAlert, model.trafficUnreadCount > 0 {
                    Button {
                        model.openTrafficMonitor(focus: TrafficFocusTarget.forEvent(top))
                    } label: {
                        HStack(spacing: 8) {
                            Image(systemName: top.isCritical ? "exclamationmark.triangle.fill" : "bell.badge.fill")
                                .foregroundStyle(top.isCritical ? Color.red : Color.orange)
                            Text("流量告警（\(model.trafficUnreadCount) 条未读）：\(top.ruleName) · \(formatTrafficBytes(top.actualBytes))")
                                .font(.callout)
                                .lineLimit(1)
                            Spacer()
                            Text("查看排查 →").font(.caption).foregroundStyle(.secondary)
                        }
                        .padding(8)
                        .background((top.isCritical ? Color.red : Color.orange).opacity(0.10), in: RoundedRectangle(cornerRadius: 8))
                        .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder((top.isCritical ? Color.red : Color.orange).opacity(0.30)))
                    }
                    .buttonStyle(.plain)
                }
                LANProxyView()
                if let device = model.snapshot?.systemTunnel {
                    Label(device == "utun63" ? "整机 TUN 已接管 · " + device : "整机路由待检查 · " + device,
                          systemImage: device == "utun63" ? "network" : "exclamationmark.triangle")
                }
                if !model.serviceReachable {
                    Label("后台网关服务未响应，请检查登录服务 io.day8gateway.macos。",
                          systemImage: "exclamationmark.triangle.fill")
                        .foregroundStyle(.red)
                } else if model.isDay8Degraded {
                    Label("Day8 第一跳连续探测失败，代理与住宅出口均受影响。",
                          systemImage: "exclamationmark.triangle.fill")
                        .foregroundStyle(.red)
                } else if model.isResidualDegraded {
                    Label("住宅出口连续探测失败，Google / OpenAI / Apple 等住宅规则域名将受影响；Day8 第一跳正常。",
                          systemImage: "exclamationmark.triangle.fill")
                        .foregroundStyle(.orange)
                }
                if model.routingMode == "direct" {
                    Label("所有 TCP 使用本地出口，Day8 测速已暂停。", systemImage: "arrow.turn.up.right")
                } else {
                    ForEach([("Day8-native", "Day8", "第一跳 · Muon TCP"), ("Residual-egress", "residual", "第二跳 · 经 Day8 的住宅出口")], id: \.0) { name, title, subtitle in
                        GroupBox {
                            HStack {
                                VStack(alignment: .leading, spacing: 4) { Text(name == "Day8-native" ? "Day8 · " + (model.activeName ?? "线路未知") : title).font(.headline); Text(subtitle).foregroundStyle(.secondary) }
                                Spacer()
                                let probe = model.snapshot?.nodes?[name]
                                HStack(alignment: .bottom, spacing: 2) {
                                    ForEach(Array((model.history[name] ?? []).enumerated()), id: \.offset) { item in
                                        Rectangle().fill(item.element == nil ? Color.red : Color.teal)
                                            .frame(width: 4, height: item.element.map { min(26, max(4, CGFloat($0) / 25)) } ?? 3)
                                    }
                                }.accessibilityHidden(true)
                                Circle().fill(probe.map { $0.online ? Color.green : Color.red } ?? Color.gray).frame(width: 8, height: 8)
                                Text(probe?.ms.map { "\($0) ms" } ?? (probe == nil ? "未知" : "探测失败")).monospacedDigit()
                            }.padding(6)
                        }
                    }
                    HStack { Text("ChatGPT 住宅出口 · 最近核验"); Spacer(); Text(model.exitStatus); Button("核验出口") { Task { await model.action(["verify"]) } }.disabled(model.busy) }
                }
                Divider()
                HStack {
                    if let count = model.snapshot?.connections { Text("活跃连接  \(count)").monospacedDigit() }
                    Spacer()
                    if let date = model.checked { Text(date, style: .time).foregroundStyle(.secondary) }
                    if model.routingMode != "direct" {
                        Button("立即测速") { Task { await model.refresh() } }.disabled(model.checking)
                    }
                }
                if model.routingMode != "direct" && model.checked != nil && model.snapshot?.nodes == nil {
                    Text("本次未能读取测速结果，可点「立即测速」重试。").foregroundStyle(.secondary)
                }
            } else if tab == 6 {
                TrafficView(model: model)
            } else if tab == 4 {
                DomainRulesView()
            } else if tab == 5 {
                ConnectionEventsView()
            } else if tab == 3 {
                RouteMeasurements(model: model)
            } else if tab == 1 {
                Button("编辑 residual 配置…") { editingResidual = true }
                    .sheet(isPresented: $editingResidual) {
                        ResidualEditor {
                            model.info = "residual 出口核验通过。"
                            model.exitStatus = "出口匹配"
                        }
                    }
                Divider()
                Text("Day8 官方账户").font(.headline)
                Text("节点在官方客户端内刷新。充值入口位于「账号 → 购买会员」。").foregroundStyle(.secondary)
                Button("前往 Day8 账号与充值") { model.vendor() }
                Divider()
                Text("更新网关节点").font(.headline)
                Text("选择 Muon 节点 JSON 或本项目的加密节点包。验证住宅出口后保存。").foregroundStyle(.secondary)
                Button("读取官方客户端已刷新的配置") { Task { await model.action(["sync-official"]) } }.disabled(model.busy)
                Button("导入账号线路列表 JSON…") {
                    let panel = NSOpenPanel()
                    if panel.runModal() == .OK, let url = panel.url {
                        model.selectedTab = 3
                        Task { await model.manageRoutes(["import-routes", url.path]) }
                    }
                }.disabled(model.busy)
                Button("选择更新文件…") {
                    let panel = NSOpenPanel()
                    panel.allowsMultipleSelection = false
                    if panel.runModal() == .OK, let url = panel.url { Task { await model.action(["import", url.path]) } }
                }.disabled(model.busy)
            } else {
                Text("更新 Linux 容器线路").font(.headline)
                TextField("Docker Context", text: Binding(get: { context }, set: { value in
                    context = value
                    model.containers = []
                    model.selected = ""
                    model.identities = [:]
                })).disabled(model.busy)
                if !contexts.isEmpty {
                    Menu("选择已有 Context") {
                        ForEach(contexts, id: \.self) { name in
                            Button(name) { context = name; model.selected = ""; model.containers = [] }
                        }
                    }.disabled(model.busy)
                }
                Button("查找容器") { Task { await model.action(["targets", context]) } }.disabled(model.busy)
                if !model.containers.isEmpty {
                    Picker("目标容器", selection: $model.selected) { ForEach(model.containers, id: \.self) { Text($0) } }
                    Button("将本机当前 Day8 线路应用到此容器") {
                        if context == model.listedContext, let id = model.identities[model.selected] {
                            Task { await model.action(["push", context, id]) }
                        }
                    }.disabled(model.busy || model.selected.isEmpty)
                }
            }
            if (tab == 1 || tab == 2) && !model.info.isEmpty { Text(model.info).font(.callout).textSelection(.enabled) }
            if tab < 3 { Spacer(minLength: 0) }
        }
        .padding(22).frame(minWidth: tab >= 4 ? 790 : 660, minHeight: tab >= 3 ? 510 : 355)
        .task {
            if let reply = try? await runBridge(["contexts"]) {
                contexts = reply.contexts ?? []
                if context.isEmpty { context = reply.current ?? "default" }
            }
        }
        .task {
            model.startBackgroundMonitor()
            while !Task.isCancelled {
                if tab == 0 { await model.pollHealthStatus() }
                if tab == 0 || tab == 3 { await model.readRoutes() }
                do { try await Task.sleep(nanoseconds: 30_000_000_000) } catch { return }
            }
        }
    }
}
private func menuBarIcon() -> NSImage {
    let size = NSSize(width: 18, height: 18)
    let image = NSImage(size: size, flipped: false) { rect in
        guard let ctx = NSGraphicsContext.current?.cgContext else { return false }
        ctx.setAllowsAntialiasing(true)
        ctx.setShouldAntialias(true)
        let color = NSColor.black.cgColor
        ctx.setStrokeColor(color)
        ctx.setFillColor(color)
        ctx.setLineCap(.round)
        ctx.setLineJoin(.round)

        // Subtle outer gateway ring + crisp dual-hop split motif matching AppIcon.
        let center = CGPoint(x: rect.midX, y: rect.midY)
        ctx.setLineWidth(1.25)
        ctx.addArc(center: center, radius: 7.4, startAngle: 0, endAngle: .pi * 2, clockwise: false)
        ctx.strokePath()

        let left = CGPoint(x: 4.5, y: 9.0)
        let mid = CGPoint(x: 8.9, y: 9.0)
        let topRight = CGPoint(x: 13.3, y: 12.1)
        let bottomRight = CGPoint(x: 13.3, y: 5.9)

        ctx.setLineWidth(1.75)
        ctx.move(to: left)
        ctx.addLine(to: mid)
        ctx.addCurve(to: topRight, control1: CGPoint(x: 10.8, y: 9.0), control2: CGPoint(x: 11.2, y: 12.1))
        ctx.move(to: mid)
        ctx.addCurve(to: bottomRight, control1: CGPoint(x: 10.8, y: 9.0), control2: CGPoint(x: 11.2, y: 5.9))
        ctx.strokePath()

        for (pt, r) in [(left, CGFloat(1.75)), (mid, CGFloat(1.55)), (topRight, CGFloat(1.9)), (bottomRight, CGFloat(1.65))] {
            ctx.addArc(center: pt, radius: r, startAngle: 0, endAngle: .pi * 2, clockwise: false)
            ctx.fillPath()
        }
        return true
    }
    image.isTemplate = true
    return image
}

private enum LoginAutoStart {
    static let label = "io.day8gateway.console"
    static let configuredKey = "loginAutoStartConfigured"

    static var plistURL: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/LaunchAgents/\(label).plist")
    }

    static var executablePath: String {
        Bundle.main.executableURL?.path ?? FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Applications/Day8 Gateway.app/Contents/MacOS/Day8Console").path
    }

    @discardableResult
    private static func runLaunchctl(_ arguments: [String]) -> Int32 {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/launchctl")
        process.arguments = arguments
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        do {
            try process.run()
            process.waitUntilExit()
            return process.terminationStatus
        } catch {
            return -1
        }
    }

    static func isEnabled() -> Bool {
        guard let data = try? Data(contentsOf: plistURL),
              let dict = try? PropertyListSerialization.propertyList(from: data, format: nil) as? [String: Any]
        else { return false }
        return (dict["Label"] as? String) == label && (dict["RunAtLoad"] as? Bool) == true
    }

    static func setEnabled(_ enabled: Bool) throws {
        let target = "gui/\(getuid())/\(label)"
        if enabled {
            let dir = plistURL.deletingLastPathComponent()
            try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
            let plist: [String: Any] = [
                "Label": label,
                "ProgramArguments": [executablePath, "--background"],
                "RunAtLoad": true,
                "KeepAlive": false,
                "LimitLoadToSessionType": "Aqua",
            ]
            let data = try PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0)
            try data.write(to: plistURL, options: .atomic)
            chmod(plistURL.path, 0o600)
            runLaunchctl(["enable", target])
        } else {
            runLaunchctl(["bootout", target])
            runLaunchctl(["disable", target])
            if FileManager.default.fileExists(atPath: plistURL.path) {
                try FileManager.default.removeItem(at: plistURL)
            }
        }
    }

    static func ensureDefaultOnFirstRun() -> Bool {
        if !UserDefaults.standard.bool(forKey: configuredKey) {
            if !isEnabled() {
                try? setEnabled(true)
            }
            UserDefaults.standard.set(true, forKey: configuredKey)
        }
        return isEnabled()
    }
}

@MainActor private final class AppDelegate: NSObject, NSApplicationDelegate, UNUserNotificationCenterDelegate, ObservableObject {
    static let hideDockKey = "alwaysHideDockIcon"
    @Published var alwaysHideDockIcon = UserDefaults.standard.bool(forKey: hideDockKey)
    @Published var launchAtLogin: Bool
    @Published var launchAtLoginError = ""
    var reopenAction: (() -> Void)?
    var onOpenTrafficAlert: ((TrafficFocusTarget) -> Void)?
    private var closeObserver: NSObjectProtocol?
    private var windowShowObserver: NSObjectProtocol?
    private var suppressInitialWindow = CommandLine.arguments.contains("--background")

    var isSuppressingInitialWindow: Bool { suppressInitialWindow }

    override init() {
        // Keep the status item visible on the right side of notched MacBook menu bars
        // unless the user has explicitly repositioned it via Command-drag.
        UserDefaults.standard.register(defaults: ["NSStatusItem Preferred Position Item-0": 350.0])
        self.launchAtLogin = LoginAutoStart.ensureDefaultOnFirstRun()
        super.init()
    }

    private func mainWindows() -> [NSWindow] {
        NSApp.windows.filter {
            $0.styleMask.contains(.titled) && $0.level == .normal && $0.sheetParent == nil && !($0 is NSPanel)
        }
    }

    private func hasVisibleMainWindow(excluding closing: NSWindow? = nil) -> Bool {
        mainWindows().contains { $0 !== closing && $0.isVisible }
    }

    func hideIfSuppressed() {
        guard suppressInitialWindow else { return }
        for window in mainWindows() {
            window.orderOut(nil)
            window.close()
        }
        NSApp.setActivationPolicy(.accessory)
    }

    func applicationWillFinishLaunching(_ notification: Notification) {
        if suppressInitialWindow || alwaysHideDockIcon {
            NSApp.setActivationPolicy(.accessory)
        }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        TrafficNotificationManager.shared.configure(delegate: self)
        if alwaysHideDockIcon || suppressInitialWindow {
            NSApp.setActivationPolicy(.accessory)
        }
        if suppressInitialWindow {
            hideIfSuppressed()
            windowShowObserver = NotificationCenter.default.addObserver(
                forName: NSWindow.didBecomeKeyNotification,
                object: nil,
                queue: .main
            ) { [weak self] note in
                let window = note.object as? NSWindow
                Task { @MainActor [weak self] in
                    guard let self, self.suppressInitialWindow, let window,
                          window.styleMask.contains(.titled), window.level == .normal,
                          window.sheetParent == nil, !(window is NSPanel) else { return }
                    window.orderOut(nil)
                    window.close()
                    NSApp.setActivationPolicy(.accessory)
                }
            }
            DispatchQueue.main.async { [weak self] in
                self?.hideIfSuppressed()
            }
        }
        closeObserver = NotificationCenter.default.addObserver(
            forName: NSWindow.willCloseNotification,
            object: nil,
            queue: .main
        ) { [weak self] note in
            let closing = note.object as? NSWindow
            Task { @MainActor [weak self] in
                guard let self, let closing,
                      closing.styleMask.contains(.titled), closing.level == .normal else { return }
                if !self.hasVisibleMainWindow(excluding: closing) {
                    NSApp.setActivationPolicy(.accessory)
                }
            }
        }
    }

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        completionHandler([.banner, .list, .sound])
    }

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse,
        withCompletionHandler completionHandler: @escaping () -> Void
    ) {
        let focus = TrafficFocusTarget.fromNotification(userInfo: response.notification.request.content.userInfo)
        Task { @MainActor [weak self] in
            self?.onOpenTrafficAlert?(focus)
        }
        completionHandler()
    }

    func applicationWillTerminate(_ notification: Notification) {
        if let closeObserver {
            NotificationCenter.default.removeObserver(closeObserver)
            self.closeObserver = nil
        }
        if let windowShowObserver {
            NotificationCenter.default.removeObserver(windowShowObserver)
            self.windowShowObserver = nil
        }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        false
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag {
            reopenAction?()
        }
        return true
    }

    func showWindow(using openWindow: OpenWindowAction) {
        suppressInitialWindow = false
        if let windowShowObserver {
            NotificationCenter.default.removeObserver(windowShowObserver)
            self.windowShowObserver = nil
        }
        if !alwaysHideDockIcon {
            NSApp.setActivationPolicy(.regular)
        }
        openWindow(id: "gateway")
        NSApp.activate(ignoringOtherApps: true)
        DispatchQueue.main.async {
            NSApp.activate(ignoringOtherApps: true)
            for window in self.mainWindows() {
                window.makeKeyAndOrderFront(nil)
            }
        }
    }

    func hideToBackground() {
        for window in mainWindows() where window.isVisible {
            window.close()
        }
        NSApp.setActivationPolicy(.accessory)
    }

    func setAlwaysHideDockIcon(_ hidden: Bool) {
        alwaysHideDockIcon = hidden
        UserDefaults.standard.set(hidden, forKey: Self.hideDockKey)
        if hidden {
            NSApp.setActivationPolicy(.accessory)
        } else {
            NSApp.setActivationPolicy(hasVisibleMainWindow() ? .regular : .accessory)
        }
    }

    func setLaunchAtLogin(_ enabled: Bool) {
        launchAtLoginError = ""
        do {
            try LoginAutoStart.setEnabled(enabled)
            launchAtLogin = LoginAutoStart.isEnabled()
        } catch {
            launchAtLogin = LoginAutoStart.isEnabled()
            launchAtLoginError = enabled ? "启用开机自启失败。" : "关闭开机自启失败。"
        }
    }
}

@main struct Day8Console: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate
    @Environment(\.openWindow) private var openWindow
    @StateObject private var model: Dashboard

    init() {
        let dashboard = Dashboard()
        _model = StateObject(wrappedValue: dashboard)
        Task { @MainActor in
            dashboard.startBackgroundMonitor()
        }
    }

    @ViewBuilder private var menuStatusSection: some View {
        if !model.serviceReachable {
            Text("⚠ 后台网关服务未响应")
        } else if model.isDirectMode {
            Text("全局直连中（Day8 分流已暂停）")
        } else if model.isDay8Degraded {
            Text("⚠ Day8 第一跳异常（代理流量受影响）")
            if let fails = model.snapshot?.nodes?["Day8-native"]?.failures {
                Text("连续失败 \(fails) 次")
            }
        } else if model.isResidualDegraded {
            Text("⚠ 住宅出口异常（Google / OpenAI / Apple 受影响）")
            if let ms = model.snapshot?.nodes?["Day8-native"]?.ms {
                Text("Day8 第一跳正常 · \(ms) ms")
            } else {
                Text("Day8 第一跳正常")
            }
        } else if let nodes = model.snapshot?.nodes, !nodes.isEmpty {
            let d = nodes["Day8-native"]?.ms.map { "\($0) ms" } ?? "异常"
            let r = nodes["Residual-egress"]?.ms.map { "\($0) ms" } ?? "异常"
            Text("Day8 正常 (\(d)) · 住宅正常 (\(r))")
        } else {
            Text("正在探测网关状态…")
        }
        Button("立即重新探测") { Task { await model.refresh() } }
            .disabled(model.checking)
    }

    @ViewBuilder private var menuTrafficSection: some View {
        if let alerts = model.trafficAlerts {
            Text("本小时上传 \(formatTrafficBytes(alerts.currentHourUpload)) · 24h 上传 \(formatTrafficBytes(alerts.rolling24hUpload))")
            if model.trafficUnreadCount > 0 {
                Text("⚠ 流量告警（\(model.trafficUnreadCount) 条未读）")
                if let top = model.topActiveTrafficAlert {
                    let targetInfo = (top.topTarget.isEmpty || top.topTarget == "(unknown)") ? "" : " · \(top.topTarget)"
                    Text("\(top.ruleName) · \(formatTrafficBytes(top.actualBytes))\(targetInfo)")
                    Button("定位排查流量告警") {
                        model.openTrafficMonitor(focus: TrafficFocusTarget.forEvent(top))
                        delegate.showWindow(using: openWindow)
                    }
                }
                Button("确认全部流量告警") {
                    Task { _ = await model.applyTrafficAlertAction(["action": "ack-all"]) }
                }
                Button("静音流量告警 1 小时") {
                    Task { _ = await model.applyTrafficAlertAction(["action": "mute", "minutes": 60]) }
                }
            } else if alerts.isGloballyMuted, let until = alerts.mutedUntil {
                Text("流量告警已静音至 \(formatShortClock(until))")
                Button("取消流量告警静音") {
                    Task { _ = await model.applyTrafficAlertAction(["action": "unmute"]) }
                }
            }
        }
        Button("打开流量统计") {
            model.openTrafficMonitor(focus: TrafficFocusTarget(subtab: 0))
            delegate.showWindow(using: openWindow)
        }
    }

    var body: some Scene {
        Window("Day8 Gateway", id: "gateway") {
            Panel(model: model) {
                delegate.hideToBackground()
            }
            .onAppear {
                model.startBackgroundMonitor()
                delegate.reopenAction = { [openWindow, delegate] in
                    delegate.showWindow(using: openWindow)
                }
                delegate.onOpenTrafficAlert = { [model, openWindow, delegate] focus in
                    model.openTrafficMonitor(focus: focus)
                    delegate.showWindow(using: openWindow)
                }
                if delegate.isSuppressingInitialWindow {
                    delegate.hideIfSuppressed()
                    DispatchQueue.main.async {
                        delegate.hideIfSuppressed()
                    }
                } else if !delegate.alwaysHideDockIcon {
                    NSApp.setActivationPolicy(.regular)
                }
            }
        }
        MenuBarExtra {
            menuStatusSection
            Divider()
            menuTrafficSection
            Divider()
            Button("打开管理窗口") {
                delegate.showWindow(using: openWindow)
            }
            Button("关闭窗口，仅留后台常驻") {
                delegate.hideToBackground()
            }
            Toggle("登录时自动启动", isOn: Binding(
                get: { delegate.launchAtLogin },
                set: { delegate.setLaunchAtLogin($0) }
            ))
            if !delegate.launchAtLoginError.isEmpty {
                Text(delegate.launchAtLoginError)
            }
            Toggle("始终隐藏程序坞图标", isOn: Binding(
                get: { delegate.alwaysHideDockIcon },
                set: { delegate.setAlwaysHideDockIcon($0) }
            ))
            Divider()
            Button("关闭 Day8，全部直连") { Task { await model.setRoutingMode("direct") } }
                .disabled(model.changingRouting)
            Button("恢复 Day8 分流") { Task { await model.setRoutingMode("day8") } }
                .disabled(model.changingRouting)
            if !model.routingError.isEmpty { Text(model.routingError) }
            Divider()
            Button("退出管理界面（网关继续运行）") { NSApp.terminate(nil) }
        } label: {
            if model.hasHealthAlert || model.hasCriticalTrafficAlert {
                HStack(spacing: 2) {
                    Image(nsImage: menuBarIcon())
                    Image(systemName: "exclamationmark.triangle.fill")
                }
                .accessibilityLabel(model.hasHealthAlert ? "Day8 Gateway 异常" : "Day8 Gateway 有 \(model.trafficUnreadCount) 条流量严重告警")
            } else if model.hasTrafficAlert {
                HStack(spacing: 2) {
                    Image(nsImage: menuBarIcon())
                    Image(systemName: "bell.badge.fill")
                }
                .accessibilityLabel("Day8 Gateway 有 \(model.trafficUnreadCount) 条流量告警")
            } else {
                Image(nsImage: menuBarIcon())
                    .accessibilityLabel("Day8 Gateway")
            }
        }
    }
}

struct ResidualFields: Decodable {
    let server: String
    let port: Int
    let username: String
    let expectedExit: String
}

private struct ResidualEdit: Encodable {
    let server: String
    let port: Int
    let username: String
    let password: String
    let expectedExit: String
    let revision: String
}

private struct ResidualEditor: View {
    @Environment(\.dismiss) private var dismiss
    @State private var server = ""
    @State private var port = ""
    @State private var username = ""
    @State private var password = ""
    @State private var expected = ""
    @State private var revision = ""
    @State private var message = ""
    @State private var busy = false
    let onSaved: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("编辑 residual").font(.title2.bold())
            Form {
                TextField("SOCKS5 接入地址", text: $server)
                TextField("端口", text: $port)
                TextField("代理用户名", text: $username)
                SecureField("代理密码", text: $password, prompt: Text("留空沿用当前密码"))
                TextField("预期出口 IP", text: $expected)
            }.disabled(busy || revision.isEmpty)
            Text("更换接入地址或端口时，请重新输入密码。保存前会经 Day8 核验 ChatGPT 看到的出口。")
                .font(.callout).foregroundStyle(.secondary)
            if !message.isEmpty { Text(message).font(.callout) }
            HStack {
                if busy { ProgressView().controlSize(.small); Text("正在核验…") }
                Spacer()
                Button("取消") { dismiss() }.disabled(busy)
                Button("验证并保存") { Task { await save() } }
                    .keyboardShortcut(.defaultAction)
                    .disabled(busy || revision.isEmpty || server.isEmpty || username.isEmpty ||
                              expected.isEmpty || !(1...65535).contains(Int(port) ?? 0))
            }
        }.padding(22).frame(width: 475)
        .task {
            let reply = try? await runBridge(["get-residual"])
            guard let fields = reply?.residual, let version = reply?.revision else {
                message = reply?.error ?? "无法读取 residual 配置。"
                return
            }
            server = fields.server; port = String(fields.port); username = fields.username
            expected = fields.expectedExit; revision = version
        }
    }

    @MainActor private func save() async {
        guard !busy, let number = Int(port) else { return }
        busy = true; message = ""
        defer { busy = false }
        let fields = ResidualEdit(server: server, port: number, username: username, password: password,
                                  expectedExit: expected, revision: revision)
        do {
            let data = try JSONEncoder().encode(fields)
            let reply = try await runBridge(["save-residual"], input: data)
            if reply.ok { password = ""; onSaved(); dismiss() }
            else { message = reply.error ?? "核验失败，请检查代理配置。" }
        } catch { message = "后台服务通信中断，请重新打开编辑窗口核对当前配置。" }
    }
}
