import AppKit
import CoreGraphics
import Foundation

guard CommandLine.arguments.count == 2 else {
    fputs("Usage: MakeIcon <output.iconset>\n", stderr)
    exit(2)
}

let outputDir = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
try FileManager.default.createDirectory(at: outputDir, withIntermediateDirectories: true)

func renderIcon(pixels: Int) -> Data {
    let size = CGFloat(pixels)
    guard let rep = NSBitmapImageRep(
        bitmapDataPlanes: nil,
        pixelsWide: pixels,
        pixelsHigh: pixels,
        bitsPerSample: 8,
        samplesPerPixel: 4,
        hasAlpha: true,
        isPlanar: false,
        colorSpaceName: .deviceRGB,
        bytesPerRow: 0,
        bitsPerPixel: 0
    ), let nsContext = NSGraphicsContext(bitmapImageRep: rep) else {
        fatalError("Unable to create bitmap context.")
    }

    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = nsContext
    let ctx = nsContext.cgContext
    ctx.setAllowsAntialiasing(true)
    ctx.setShouldAntialias(true)
    ctx.interpolationQuality = .high

    // macOS standard icon inset (~9.8% margin) with continuous rounded-rect silhouette.
    let inset = size * 0.098
    let cardRect = CGRect(x: inset, y: inset, width: size - inset * 2, height: size - inset * 2)
    let corner = cardRect.width * 0.225
    let cardPath = CGPath(roundedRect: cardRect, cornerWidth: corner, cornerHeight: corner, transform: nil)

    // Soft ambient shadow under the squircle tile.
    ctx.saveGState()
    ctx.setShadow(offset: CGSize(width: 0, height: -size * 0.022), blur: size * 0.042,
                  color: CGColor(red: 0, green: 0, blue: 0, alpha: 0.34))
    ctx.addPath(cardPath)
    ctx.setFillColor(CGColor(red: 0.05, green: 0.14, blue: 0.18, alpha: 1.0))
    ctx.fillPath()
    ctx.restoreGState()

    // Deep slate-teal to emerald diagonal gradient matching the app's native hero palette.
    let rgb = CGColorSpaceCreateDeviceRGB()
    ctx.saveGState()
    ctx.addPath(cardPath)
    ctx.clip()

    let bgColors = [
        CGColor(red: 0.04, green: 0.12, blue: 0.17, alpha: 1.0),
        CGColor(red: 0.07, green: 0.25, blue: 0.29, alpha: 1.0),
        CGColor(red: 0.08, green: 0.42, blue: 0.38, alpha: 1.0)
    ] as CFArray
    if let bgGradient = CGGradient(colorsSpace: rgb, colors: bgColors, locations: [0.0, 0.52, 1.0]) {
        ctx.drawLinearGradient(
            bgGradient,
            start: CGPoint(x: cardRect.minX, y: cardRect.minY),
            end: CGPoint(x: cardRect.maxX, y: cardRect.maxY),
            options: []
        )
    }

    // Subtle luminous mint radial glow near upper-right.
    let glowColors = [
        CGColor(red: 0.48, green: 0.94, blue: 0.82, alpha: 0.28),
        CGColor(red: 0.48, green: 0.94, blue: 0.82, alpha: 0.0)
    ] as CFArray
    if let glow = CGGradient(colorsSpace: rgb, colors: glowColors, locations: [0.0, 1.0]) {
        let glowCenter = CGPoint(x: cardRect.minX + cardRect.width * 0.68,
                                 y: cardRect.minY + cardRect.height * 0.72)
        ctx.drawRadialGradient(
            glow,
            startCenter: glowCenter, startRadius: 0,
            endCenter: glowCenter, endRadius: cardRect.width * 0.62,
            options: []
        )
    }

    // Subtle concentric gateway ring in the background.
    let center = CGPoint(x: cardRect.midX, y: cardRect.midY)
    let ringRadius = cardRect.width * 0.34
    ctx.setStrokeColor(CGColor(red: 1.0, green: 1.0, blue: 1.0, alpha: 0.14))
    ctx.setLineWidth(max(1.0, size * 0.022))
    ctx.addArc(center: center, radius: ringRadius, startAngle: 0, endAngle: .pi * 2, clockwise: false)
    ctx.strokePath()

    // Dual-hop gateway routing emblem:
    // Left ingress node splitting into an upper residential mint arc and a lower direct white arc.
    let leftNode = CGPoint(x: cardRect.minX + cardRect.width * 0.25,
                           y: cardRect.minY + cardRect.height * 0.50)
    let midNode = CGPoint(x: cardRect.minX + cardRect.width * 0.51,
                          y: cardRect.minY + cardRect.height * 0.50)
    let topRightNode = CGPoint(x: cardRect.minX + cardRect.width * 0.75,
                               y: cardRect.minY + cardRect.height * 0.68)
    let bottomRightNode = CGPoint(x: cardRect.minX + cardRect.width * 0.75,
                                  y: cardRect.minY + cardRect.height * 0.32)

    let strokeWidth = max(1.6, size * 0.058)
    ctx.setLineCap(.round)
    ctx.setLineJoin(.round)

    // Lower branch (direct / default hop) in crisp white.
    ctx.saveGState()
    ctx.setStrokeColor(CGColor(red: 0.94, green: 0.99, blue: 0.98, alpha: 0.92))
    ctx.setLineWidth(strokeWidth)
    ctx.move(to: leftNode)
    ctx.addLine(to: midNode)
    ctx.addCurve(
        to: bottomRightNode,
        control1: CGPoint(x: cardRect.minX + cardRect.width * 0.61, y: cardRect.minY + cardRect.height * 0.50),
        control2: CGPoint(x: cardRect.minX + cardRect.width * 0.63, y: cardRect.minY + cardRect.height * 0.32)
    )
    ctx.strokePath()
    ctx.restoreGState()

    // Upper branch (Day8 -> residential second hop) in luminous mint.
    ctx.saveGState()
    ctx.setShadow(offset: .zero, blur: size * 0.032,
                  color: CGColor(red: 0.45, green: 0.96, blue: 0.82, alpha: 0.55))
    ctx.setStrokeColor(CGColor(red: 0.48, green: 0.95, blue: 0.82, alpha: 1.0))
    ctx.setLineWidth(strokeWidth)
    ctx.move(to: midNode)
    ctx.addCurve(
        to: topRightNode,
        control1: CGPoint(x: cardRect.minX + cardRect.width * 0.61, y: cardRect.minY + cardRect.height * 0.50),
        control2: CGPoint(x: cardRect.minX + cardRect.width * 0.63, y: cardRect.minY + cardRect.height * 0.68)
    )
    ctx.strokePath()
    ctx.restoreGState()

    // Helper to draw crisp gateway nodes.
    func drawNode(_ point: CGPoint, radius: CGFloat, fill: CGColor, ring: CGColor? = nil) {
        if let ring {
            ctx.saveGState()
            ctx.setFillColor(ring)
            ctx.addArc(center: point, radius: radius * 1.48, startAngle: 0, endAngle: .pi * 2, clockwise: false)
            ctx.fillPath()
            ctx.restoreGState()
        }
        ctx.saveGState()
        ctx.setFillColor(fill)
        ctx.addArc(center: point, radius: radius, startAngle: 0, endAngle: .pi * 2, clockwise: false)
        ctx.fillPath()
        ctx.restoreGState()
    }

    let white = CGColor(red: 1.0, green: 1.0, blue: 1.0, alpha: 1.0)
    let mint = CGColor(red: 0.52, green: 0.97, blue: 0.84, alpha: 1.0)
    let mintHalo = CGColor(red: 0.48, green: 0.95, blue: 0.82, alpha: 0.28)
    let darkCore = CGColor(red: 0.06, green: 0.20, blue: 0.24, alpha: 1.0)

    drawNode(leftNode, radius: size * 0.062, fill: white)
    drawNode(midNode, radius: size * 0.056, fill: white)
    drawNode(midNode, radius: size * 0.024, fill: darkCore)
    drawNode(bottomRightNode, radius: size * 0.058, fill: white)
    drawNode(topRightNode, radius: size * 0.068, fill: mint, ring: mintHalo)
    drawNode(topRightNode, radius: size * 0.028, fill: white)

    // Crisp inner rim highlight.
    let rimRect = cardRect.insetBy(dx: max(0.5, size * 0.006), dy: max(0.5, size * 0.006))
    let rimPath = CGPath(roundedRect: rimRect, cornerWidth: corner * 0.98, cornerHeight: corner * 0.98, transform: nil)
    ctx.addPath(rimPath)
    ctx.setStrokeColor(CGColor(red: 1.0, green: 1.0, blue: 1.0, alpha: 0.22))
    ctx.setLineWidth(max(1.0, size * 0.012))
    ctx.strokePath()

    ctx.restoreGState()
    NSGraphicsContext.restoreGraphicsState()

    guard let png = rep.representation(using: .png, properties: [:]) else {
        fatalError("Unable to encode PNG.")
    }
    return png
}

let variants: [(String, Int)] = [
    ("icon_16x16.png", 16),
    ("icon_16x16@2x.png", 32),
    ("icon_32x32.png", 32),
    ("icon_32x32@2x.png", 64),
    ("icon_128x128.png", 128),
    ("icon_128x128@2x.png", 256),
    ("icon_256x256.png", 256),
    ("icon_256x256@2x.png", 512),
    ("icon_512x512.png", 512),
    ("icon_512x512@2x.png", 1024),
]

for (filename, pixels) in variants {
    try renderIcon(pixels: pixels).write(to: outputDir.appendingPathComponent(filename))
}
