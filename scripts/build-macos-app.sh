#!/bin/sh
set -eu
repo=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
out="${1:-$HOME/Applications}"
mkdir -p "$out"
build=$(mktemp -d)
trap 'rm -rf "$build"' EXIT
app="$build/Day8 Gateway.app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources" "$build/cache"
cp "$repo/src/day8_gateway/traffic_report.py" "$app/Contents/Resources/"
xcrun swiftc -O -module-cache-path "$build/cache" "$repo/macos/MakeIcon.swift" -o "$build/MakeIcon"
"$build/MakeIcon" "$build/AppIcon.iconset"
iconutil -c icns "$build/AppIcon.iconset" -o "$app/Contents/Resources/AppIcon.icns"
xcrun swiftc -parse-as-library -O -module-cache-path "$build/cache" "$repo/macos/Day8Console.swift" "$repo/macos/OfficialRoutes.swift" "$repo/macos/DomainTools.swift" "$repo/macos/TrafficAlerts.swift" "$repo/macos/GrafanaTrafficChart.swift" "$repo/macos/TrafficView.swift" -o "$app/Contents/MacOS/Day8Console"
cat > "$app/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>CFBundleExecutable</key><string>Day8Console</string>
<key>CFBundleIconFile</key><string>AppIcon</string>
<key>CFBundleIdentifier</key><string>io.day8gateway.console</string>
<key>CFBundleName</key><string>Day8 Gateway</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleShortVersionString</key><string>1.0</string>
<key>CFBundleVersion</key><string>1</string>
<key>NSHighResolutionCapable</key><true/>
</dict></plist>
PLIST
codesign --force --sign - "$app"
codesign --verify --strict "$app"
/usr/bin/ditto "$app" "$out/Day8 Gateway.app"
touch "$out/Day8 Gateway.app"
codesign --verify --strict "$out/Day8 Gateway.app"
