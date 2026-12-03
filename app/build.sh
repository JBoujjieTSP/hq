#!/bin/zsh
# Builds HQ.app (native Mac window around the local hub) and installs it to ~/Applications.
set -euo pipefail
cd "${0:A:h}"
B=build/HQ.app
rm -rf build && mkdir -p $B/Contents/{MacOS,Resources}

# icon: 1024 master -> .iconset -> .icns
[[ -f icon-1024.png ]] || ${HQ_PY:-python3} make_icon.py icon-1024.png   # needs Pillow
I=build/HQ.iconset; mkdir -p $I
for s in 16 32 128 256 512; do
  sips -z $s $s icon-1024.png --out $I/icon_${s}x${s}.png >/dev/null
  sips -z $((s*2)) $((s*2)) icon-1024.png --out $I/icon_${s}x${s}@2x.png >/dev/null
done
iconutil -c icns $I -o $B/Contents/Resources/HQ.icns

swiftc -O -o $B/Contents/MacOS/HQ main.swift -framework AppKit -framework WebKit

cat > $B/Contents/Info.plist <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>HQ</string>
  <key>CFBundleDisplayName</key><string>HQ</string>
  <key>CFBundleIdentifier</key><string>local.hq.app</string>
  <key>CFBundleExecutable</key><string>HQ</string>
  <key>CFBundleIconFile</key><string>HQ</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>LSApplicationCategoryType</key><string>public.app-category.productivity</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSMicrophoneUsageDescription</key><string>HQ uses the microphone only while you hold the talk button. Speech is turned into text on this Mac.</string>
  <key>NSAppTransportSecurity</key><dict><key>NSAllowsLocalNetworking</key><true/></dict>
</dict></plist>
PLIST

codesign --force --sign - $B >/dev/null   # ad-hoc signature, fine for an app built on this Mac
mkdir -p ~/Applications
rm -rf ~/Applications/HQ.app && cp -R $B ~/Applications/HQ.app
touch ~/Applications/HQ.app
echo "installed: ~/Applications/HQ.app"
