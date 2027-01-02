import Foundation
import SwiftUI

struct NiceAxisScale {
    let niceMax: Double
    let ticks: [Int64]
}

func computeNiceScale(_ maxValue: Int64, targetTicks: Int = 4) -> NiceAxisScale {
    if maxValue <= 0 {
        let base = max(1, targetTicks)
        let step: Int64 = 1_000_000
        let ticks = (0...base).map { Int64($0) * step }
        return NiceAxisScale(niceMax: Double(base) * Double(step), ticks: ticks)
    }
    let roughStep = Double(maxValue) / Double(max(1, targetTicks))
    let pow10 = pow(10.0, floor(log10(roughStep)))
    let frac = roughStep / pow10
    let niceFrac: Double
    if frac <= 1.0 {
        niceFrac = 1.0
    } else if frac <= 2.0 {
        niceFrac = 2.0
    } else if frac <= 2.5 {
        niceFrac = 2.5
    } else if frac <= 5.0 {
        niceFrac = 5.0
    } else {
        niceFrac = 10.0
    }
    let step = max(1.0, niceFrac * pow10)
    let niceMax = ceil(Double(maxValue) / step) * step
    var ticks = [Int64]()
    var current = 0.0
    while current <= niceMax + step * 0.001 && ticks.count <= targetTicks + 3 {
        ticks.append(Int64(current.rounded()))
        current += step
    }
    return NiceAxisScale(niceMax: max(1.0, niceMax), ticks: ticks)
}

func formatCompactBytes(_ value: Int64) -> String {
    if value <= 0 { return "0" }
    let d = Double(value)
    if d >= 1_000_000_000 {
        return String(format: "%.1fG", d / 1_000_000_000)
    }
    if d >= 1_000_000 {
        let mb = d / 1_000_000
        return mb >= 10 ? String(format: "%.0fM", mb) : String(format: "%.1fM", mb)
    }
    if d >= 1_000 {
        return String(format: "%.0fK", d / 1_000)
    }
    return "\(value)"
}

func formatAxisTime(_ value: TimeInterval, includeDate: Bool) -> String {
    let comps = Calendar.current.dateComponents([.month, .day, .hour, .minute], from: Date(timeIntervalSince1970: value))
    let hh = String(format: "%02d", comps.hour ?? 0)
    let mm = String(format: "%02d", comps.minute ?? 0)
    if !includeDate {
        return "\(hh):\(mm)"
    }
    return "\(comps.month ?? 1)/\(comps.day ?? 1) \(hh):\(mm)"
}

private let grafanaUploadColor = Color(red: 0.078, green: 0.722, blue: 0.651)   // #14b8a6
private let grafanaDownloadColor = Color(red: 0.231, green: 0.510, blue: 0.965) // #3b82f6

private struct PlotInsets {
    let left: CGFloat
    let right: CGFloat
    let top: CGFloat
    let bottom: CGFloat
}

private func bucketIndex(at x: CGFloat, size: CGSize, insets: PlotInsets, count: Int) -> Int? {
    guard count > 0 else { return nil }
    let plotW = size.width - insets.left - insets.right
    guard plotW > 0, x >= insets.left, x <= insets.left + plotW else { return nil }
    let raw = Int(((x - insets.left) / plotW) * CGFloat(count))
    return max(0, min(count - 1, raw))
}

private func drawGrafanaPlot(
    context: inout GraphicsContext,
    size: CGSize,
    insets: PlotInsets,
    buckets: [TrafficQueryResult.Bucket],
    showUpload: Bool,
    showDownload: Bool,
    lockedStart: TimeInterval?,
    hoverIndex: Int?,
    showAllLabels: Bool,
    includeDate: Bool,
    targetTicks: Int,
    xTickGoal: Int
) {
    let plotW = size.width - insets.left - insets.right
    let plotH = size.height - insets.top - insets.bottom
    guard plotW > 40, plotH > 30 else { return }

    let visibleTotals = buckets.map { (showUpload ? $0.upload : 0) + (showDownload ? $0.download : 0) }
    let maxVal = visibleTotals.max() ?? 0
    let scale = computeNiceScale(maxVal, targetTicks: targetTicks)
    let niceMax = scale.niceMax
    let baseY = insets.top + plotH

    let axisColor = Color.secondary.opacity(0.75)
    let gridColor = Color.secondary.opacity(0.22)
    let axisFont = Font.system(size: 11, design: .monospaced)

    // 1. Horizontal grid lines & Y axis labels
    for (idx, tick) in scale.ticks.enumerated() {
        let ratio = CGFloat(Double(tick) / niceMax)
        let y = baseY - ratio * plotH
        var line = Path()
        line.move(to: CGPoint(x: insets.left, y: y))
        line.addLine(to: CGPoint(x: size.width - insets.right, y: y))
        let style = idx == 0
            ? StrokeStyle(lineWidth: 1.0)
            : StrokeStyle(lineWidth: 0.75, dash: [3, 3])
        context.stroke(line, with: .color(idx == 0 ? gridColor.opacity(1.5) : gridColor), style: style)

        let labelText = Text(tick == 0 ? "0" : formatCompactBytes(tick))
            .font(axisFont)
            .foregroundStyle(axisColor)
        context.draw(
            context.resolve(labelText),
            at: CGPoint(x: insets.left - 6, y: y),
            anchor: .trailing
        )
    }

    guard !buckets.isEmpty else { return }
    let count = buckets.count
    let stepW = plotW / CGFloat(count)
    let gap: CGFloat = stepW > 18 ? 4 : (stepW > 9 ? 2 : 1)
    let barW = max(2, stepW - gap)

    // 2. X axis evenly spaced time labels
    let tickCount = min(count + 1, size.width < 460 ? max(3, xTickGoal - 2) : xTickGoal)
    if tickCount >= 2 {
        for i in 0..<tickCount {
            let frac = Double(i) / Double(tickCount - 1)
            let isLast = i == tickCount - 1
            let x: CGFloat
            let labelStr: String
            let anchor: UnitPoint
            if i == 0 {
                x = insets.left
                labelStr = formatAxisTime(buckets[0].start, includeDate: includeDate)
                anchor = .bottomLeading
            } else if isLast {
                x = size.width - insets.right
                labelStr = formatAxisTime(buckets[count - 1].end, includeDate: includeDate)
                anchor = .bottomTrailing
            } else {
                let idx = min(count - 1, Int((frac * Double(count - 1)).rounded()))
                x = insets.left + (CGFloat(idx) + 0.5) * stepW
                labelStr = formatAxisTime(buckets[idx].start, includeDate: includeDate)
                anchor = .bottom
            }
            let txt = Text(labelStr).font(axisFont).foregroundStyle(axisColor)
            context.draw(context.resolve(txt), at: CGPoint(x: x, y: size.height - 4), anchor: anchor)
        }
    }

    // 3. Bars, peak marker, hover/lock bands
    var peakIdx = -1
    var peakVal: Int64 = 0
    for (idx, val) in visibleTotals.enumerated() where val > peakVal {
        peakVal = val
        peakIdx = idx
    }

    for i in 0..<count {
        let bucket = buckets[i]
        let up = showUpload ? bucket.upload : 0
        let down = showDownload ? bucket.download : 0
        let total = up + down
        let cx = insets.left + (CGFloat(i) + 0.5) * stepW
        let x = cx - barW / 2
        let isSelected = lockedStart.map { bucket.start <= $0 && $0 < bucket.end } ?? false
        let isHovered = hoverIndex == i
        let dimmed = lockedStart != nil && !isSelected
        let barOpacity = dimmed ? 0.35 : 1.0

        if isHovered || isSelected {
            let bandRect = CGRect(x: insets.left + CGFloat(i) * stepW, y: insets.top, width: stepW, height: plotH)
            let bandColor = isSelected ? Color.accentColor.opacity(0.14) : Color.primary.opacity(0.06)
            context.fill(Path(bandRect), with: .color(bandColor))
        }

        if total > 0 {
            let downH = showDownload && down > 0 ? max(1.5, CGFloat(Double(down) / niceMax) * plotH) : 0
            let upH = showUpload && up > 0 ? max(1.5, CGFloat(Double(up) / niceMax) * plotH) : 0

            if downH > 0 {
                let rect = CGRect(x: x, y: baseY - downH, width: barW, height: downH)
                context.fill(Path(roundedRect: rect, cornerRadius: upH > 0 ? 0 : 1), with: .color(grafanaDownloadColor.opacity(barOpacity)))
            }
            if upH > 0 {
                let rect = CGRect(x: x, y: baseY - downH - upH, width: barW, height: upH)
                context.fill(Path(roundedRect: rect, cornerRadius: 1), with: .color(grafanaUploadColor.opacity(barOpacity)))
            }
            if isSelected {
                let totalH = downH + upH
                let outline = CGRect(x: x - 1, y: baseY - totalH - 1, width: barW + 2, height: totalH + 2)
                context.stroke(Path(roundedRect: outline, cornerRadius: 2), with: .color(.accentColor), lineWidth: 1.5)
            }

            let topY = max(insets.top - 4, baseY - downH - upH - 4)
            if showAllLabels && barW >= 14 {
                let lbl = Text(formatCompactBytes(total))
                    .font(.system(size: 10.5, weight: .medium).monospacedDigit())
                    .foregroundStyle(Color.primary.opacity(barOpacity))
                context.draw(context.resolve(lbl), at: CGPoint(x: cx, y: topY), anchor: .bottom)
            } else if i == peakIdx && peakVal > 0 {
                let anchor: UnitPoint
                let tx: CGFloat
                if cx > size.width - insets.right - 64 {
                    anchor = .bottomTrailing
                    tx = min(size.width - insets.right, cx + barW / 2)
                } else if cx < insets.left + 64 {
                    anchor = .bottomLeading
                    tx = max(insets.left, cx - barW / 2)
                } else {
                    anchor = .bottom
                    tx = cx
                }
                let peakLbl = Text("▲ " + formatTrafficBytes(peakVal))
                    .font(.system(size: 11, weight: .semibold).monospacedDigit())
                    .foregroundStyle(Color.primary)
                context.draw(context.resolve(peakLbl), at: CGPoint(x: tx, y: topY), anchor: anchor)
            }
        }
    }

    // 4. Vertical dashed crosshair
    if let hoverIndex, hoverIndex >= 0 && hoverIndex < count {
        let hx = insets.left + (CGFloat(hoverIndex) + 0.5) * stepW
        var crosshair = Path()
        crosshair.move(to: CGPoint(x: hx, y: insets.top))
        crosshair.addLine(to: CGPoint(x: hx, y: baseY))
        context.stroke(
            crosshair,
            with: .color(Color.accentColor.opacity(0.85)),
            style: StrokeStyle(lineWidth: 1.0, dash: [3, 2])
        )
    }
}

private struct GrafanaHoverTooltip: View {
    let bucket: TrafficQueryResult.Bucket
    let showUpload: Bool
    let showDownload: Bool
    let includeDate: Bool
    let lockHint: String?

    var body: some View {
        let total = (showUpload ? bucket.upload : 0) + (showDownload ? bucket.download : 0)
        VStack(alignment: .leading, spacing: 4) {
            Text("\(formatAxisTime(bucket.start, includeDate: includeDate)) – \(formatAxisTime(bucket.end, includeDate: false))")
                .font(.caption.weight(.semibold))
                .monospacedDigit()
            Divider()
            HStack(spacing: 8) {
                HStack(spacing: 4) {
                    RoundedRectangle(cornerRadius: 1).fill(grafanaUploadColor).frame(width: 8, height: 3)
                    Text("上传").foregroundStyle(.secondary)
                }
                Spacer(minLength: 10)
                Text(formatTrafficBytes(bucket.upload)).fontWeight(.medium).monospacedDigit()
            }
            .font(.caption)
            .opacity(showUpload ? 1.0 : 0.45)

            HStack(spacing: 8) {
                HStack(spacing: 4) {
                    RoundedRectangle(cornerRadius: 1).fill(grafanaDownloadColor).frame(width: 8, height: 3)
                    Text("下载").foregroundStyle(.secondary)
                }
                Spacer(minLength: 10)
                Text(formatTrafficBytes(bucket.download)).fontWeight(.medium).monospacedDigit()
            }
            .font(.caption)
            .opacity(showDownload ? 1.0 : 0.45)

            Divider()
            HStack(spacing: 8) {
                Text("总计").foregroundStyle(.secondary)
                Spacer(minLength: 10)
                Text(formatTrafficBytes(total)).fontWeight(.semibold).monospacedDigit()
            }
            .font(.caption)

            if let lockHint {
                Text(lockHint)
                    .font(.caption2)
                    .foregroundStyle(.secondary)
            }
        }
        .padding(8)
        .frame(width: 192, alignment: .leading)
        .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 7))
        .overlay(RoundedRectangle(cornerRadius: 7).strokeBorder(Color.secondary.opacity(0.28)))
        .shadow(color: .black.opacity(0.14), radius: 6, y: 2)
    }
}

private enum BarLabelMode: String, CaseIterable {
    case auto = "自动"
    case all = "全显"
    case peak = "仅峰值"
}

struct GrafanaTrafficChart: View {
    let result: TrafficQueryResult
    @Binding var lockedStart: TimeInterval?
    let fallbackNote: String?

    @State private var showUpload = true
    @State private var showDownload = true
    @State private var labelMode: BarLabelMode = .auto
    @State private var hoverIndex: Int?
    @State private var hoverLocation: CGPoint = .zero

    private let insets = PlotInsets(left: 54, right: 14, top: 22, bottom: 24)

    private var effectiveMinutes: Int {
        result.bucketMinutes ?? max(60, result.bucketHours * 60)
    }

    private var includeDate: Bool {
        (result.end - result.start) > 24 * 3600
    }

    private var showAllLabels: Bool {
        labelMode == .all || (labelMode == .auto && result.buckets.count <= 16)
    }

    private var activeLockStart: TimeInterval? {
        result.lockedStart ?? result.lockedHour ?? lockedStart
    }

    private func seriesStats(upload: Bool) -> (last: Int64, max: Int64, mean: Int64, sum: Int64) {
        let locked = activeLockStart.flatMap { ls in
            result.buckets.first { $0.start <= ls && ls < $0.end }
        }
        let scope = locked.map { [$0] } ?? result.buckets
        let vals = scope.map { upload ? $0.upload : $0.download }
        let last = vals.last ?? 0
        let peak = vals.max() ?? 0
        let sum = vals.reduce(Int64(0), +)
        let mean = vals.isEmpty ? 0 : sum / Int64(vals.count)
        return (last, peak, mean, sum)
    }

    private func legendRow(label: String, color: Color, upload: Bool, visible: Bool, action: @escaping () -> Void) -> some View {
        let st = seriesStats(upload: upload)
        return Button(action: action) {
            HStack(spacing: 12) {
                HStack(spacing: 6) {
                    RoundedRectangle(cornerRadius: 1).fill(color).frame(width: 10, height: 4)
                    Text(label)
                        .fontWeight(.medium)
                        .strikethrough(!visible)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                Text(formatTrafficBytes(st.last)).frame(width: 78, alignment: .trailing)
                Text(formatTrafficBytes(st.max)).fontWeight(.semibold).frame(width: 78, alignment: .trailing)
                Text(formatTrafficBytes(st.mean)).frame(width: 78, alignment: .trailing)
                Text(formatTrafficBytes(st.sum)).fontWeight(.semibold).frame(width: 84, alignment: .trailing)
            }
            .font(.caption)
            .monospacedDigit()
            .opacity(visible ? 1.0 : 0.45)
            .padding(.horizontal, 10)
            .padding(.vertical, 5)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }

    var body: some View {
        let lockStartVal = activeLockStart
        let lockedBucket = lockStartVal.flatMap { ls in
            result.buckets.first { $0.start <= ls && ls < $0.end }
        }
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 8) {
                Text("流量趋势").font(.headline)
                Text("每柱 \(formatGranularityLabel(effectiveMinutes)) · \(result.buckets.count) 柱")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .padding(.horizontal, 7)
                    .padding(.vertical, 2)
                    .background(Color.secondary.opacity(0.10), in: Capsule())

                if let lockedBucket {
                    HStack(spacing: 5) {
                        Text("已锁定 \(formatAxisTime(lockedBucket.start, includeDate: includeDate))–\(formatAxisTime(lockedBucket.end, includeDate: false))")
                            .font(.caption.weight(.medium))
                            .monospacedDigit()
                        Button {
                            lockedStart = nil
                        } label: {
                            Image(systemName: "xmark.circle.fill")
                        }
                        .buttonStyle(.plain)
                        .accessibilityLabel("清除锁定时间段")
                    }
                    .padding(.horizontal, 8)
                    .padding(.vertical, 2)
                    .background(Color.accentColor.opacity(0.15), in: Capsule())
                } else if let fallbackNote {
                    Text(fallbackNote)
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                        .padding(.horizontal, 7)
                        .padding(.vertical, 2)
                        .background(Color.secondary.opacity(0.10), in: Capsule())
                }

                Spacer()
                Picker("数值", selection: $labelMode) {
                    ForEach(BarLabelMode.allCases, id: \.self) { mode in
                        Text("数值：\(mode.rawValue)").tag(mode)
                    }
                }
                .labelsHidden()
                .frame(width: 112)
            }

            GeometryReader { geo in
                ZStack(alignment: .topLeading) {
                    Canvas { context, size in
                        drawGrafanaPlot(
                            context: &context,
                            size: size,
                            insets: insets,
                            buckets: result.buckets,
                            showUpload: showUpload,
                            showDownload: showDownload,
                            lockedStart: lockStartVal,
                            hoverIndex: hoverIndex,
                            showAllLabels: showAllLabels,
                            includeDate: includeDate,
                            targetTicks: 4,
                            xTickGoal: 6
                        )
                    }
                    .contentShape(Rectangle())
                    .onContinuousHover(coordinateSpace: .local) { phase in
                        switch phase {
                        case .active(let loc):
                            hoverLocation = loc
                            hoverIndex = bucketIndex(at: loc.x, size: geo.size, insets: insets, count: result.buckets.count)
                        case .ended:
                            hoverIndex = nil
                        }
                    }
                    .onTapGesture(coordinateSpace: .local) { loc in
                        guard let idx = bucketIndex(at: loc.x, size: geo.size, insets: insets, count: result.buckets.count) else {
                            return
                        }
                        let clicked = result.buckets[idx]
                        let currentlySelected = lockStartVal.map { clicked.start <= $0 && $0 < clicked.end } ?? false
                        lockedStart = currentlySelected ? nil : clicked.start
                    }

                    if let hoverIndex, hoverIndex >= 0 && hoverIndex < result.buckets.count {
                        let hovered = result.buckets[hoverIndex]
                        let isSelected = lockStartVal.map { hovered.start <= $0 && $0 < hovered.end } ?? false
                        let tooltipWidth: CGFloat = 192
                        let tooltipHeight: CGFloat = 128
                        let xPos = (hoverLocation.x + tooltipWidth + 16 > geo.size.width)
                            ? max(6, hoverLocation.x - tooltipWidth - 12)
                            : (hoverLocation.x + 12)
                        let yPos = max(6, min(geo.size.height - tooltipHeight - 6, hoverLocation.y - 24))
                        GrafanaHoverTooltip(
                            bucket: hovered,
                            showUpload: showUpload,
                            showDownload: showDownload,
                            includeDate: includeDate,
                            lockHint: isSelected ? "点击取消锁定此柱" : "点击锁定此柱"
                        )
                        .offset(x: xPos, y: yPos)
                        .allowsHitTesting(false)
                    }
                }
            }
            .frame(height: 210)
            .background(Color(nsColor: .textBackgroundColor), in: RoundedRectangle(cornerRadius: 8))
            .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(Color.secondary.opacity(0.18)))

            // Grafana-style interactive legend stats table
            VStack(spacing: 0) {
                HStack(spacing: 12) {
                    Text(
                        lockedBucket.map {
                            "锁定柱 \(formatAxisTime($0.start, includeDate: includeDate))–\(formatAxisTime($0.end, includeDate: false))（点击切换显示）"
                        } ?? "系列（点击切换显示并重算 Y 轴）"
                    )
                    .frame(maxWidth: .infinity, alignment: .leading)
                    Text("最新").frame(width: 78, alignment: .trailing)
                    Text("峰值").frame(width: 78, alignment: .trailing)
                    Text("均值").frame(width: 78, alignment: .trailing)
                    Text("合计").frame(width: 84, alignment: .trailing)
                }
                .font(.caption2.weight(.medium))
                .foregroundStyle(.secondary)
                .padding(.horizontal, 10)
                .padding(.vertical, 5)
                .background(Color(nsColor: .controlBackgroundColor))

                Divider()
                legendRow(label: "上传", color: grafanaUploadColor, upload: true, visible: showUpload) {
                    guard !(showUpload && !showDownload) else { return }
                    showUpload.toggle()
                }
                Divider().padding(.leading, 10)
                legendRow(label: "下载", color: grafanaDownloadColor, upload: false, visible: showDownload) {
                    guard !(showDownload && !showUpload) else { return }
                    showDownload.toggle()
                }
            }
            .background(Color(nsColor: .textBackgroundColor))
            .clipShape(RoundedRectangle(cornerRadius: 8))
            .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(Color.secondary.opacity(0.18)))
        }
        .padding(10)
        .background(Color(nsColor: .controlBackgroundColor).opacity(0.45), in: RoundedRectangle(cornerRadius: 10))
        .overlay(RoundedRectangle(cornerRadius: 10).strokeBorder(Color.secondary.opacity(0.16)))
    }
}

struct GrafanaMiniChart: View {
    let buckets: [TrafficQueryResult.Bucket]

    @State private var hoverIndex: Int?
    @State private var hoverLocation: CGPoint = .zero

    private let insets = PlotInsets(left: 50, right: 12, top: 18, bottom: 22)

    private var includeDate: Bool {
        guard let first = buckets.first, let last = buckets.last else { return false }
        return (last.end - first.start) > 24 * 3600
    }

    var body: some View {
        GeometryReader { geo in
            ZStack(alignment: .topLeading) {
                Canvas { context, size in
                    drawGrafanaPlot(
                        context: &context,
                        size: size,
                        insets: insets,
                        buckets: buckets,
                        showUpload: true,
                        showDownload: true,
                        lockedStart: nil,
                        hoverIndex: hoverIndex,
                        showAllLabels: false,
                        includeDate: includeDate,
                        targetTicks: 3,
                        xTickGoal: 5
                    )
                }
                .contentShape(Rectangle())
                .onContinuousHover(coordinateSpace: .local) { phase in
                    switch phase {
                    case .active(let loc):
                        hoverLocation = loc
                        hoverIndex = bucketIndex(at: loc.x, size: geo.size, insets: insets, count: buckets.count)
                    case .ended:
                        hoverIndex = nil
                    }
                }

                if let hoverIndex, hoverIndex >= 0 && hoverIndex < buckets.count {
                    let hovered = buckets[hoverIndex]
                    let tooltipWidth: CGFloat = 192
                    let tooltipHeight: CGFloat = 108
                    let xPos = (hoverLocation.x + tooltipWidth + 16 > geo.size.width)
                        ? max(6, hoverLocation.x - tooltipWidth - 12)
                        : (hoverLocation.x + 12)
                    let yPos = max(4, min(geo.size.height - tooltipHeight - 4, hoverLocation.y - 20))
                    GrafanaHoverTooltip(
                        bucket: hovered,
                        showUpload: true,
                        showDownload: true,
                        includeDate: includeDate,
                        lockHint: nil
                    )
                    .offset(x: xPos, y: yPos)
                    .allowsHitTesting(false)
                }
            }
        }
        .frame(height: 130)
        .background(Color(nsColor: .textBackgroundColor), in: RoundedRectangle(cornerRadius: 7))
        .overlay(RoundedRectangle(cornerRadius: 7).strokeBorder(Color.secondary.opacity(0.16)))
    }
}
