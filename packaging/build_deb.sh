#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
PKG_NAME="cz-batch-store"
VERSION="$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "${PROJECT_DIR}/cz_batch_store/__init__.py")"
ARCH="arm64"
OUT_DIR="${1:-${PROJECT_DIR}/dist}"
STAGE_DIR="$(mktemp -d)"
chmod 0755 "${STAGE_DIR}"

trap 'rm -rf "${STAGE_DIR}"' EXIT

mkdir -p "${OUT_DIR}"
mkdir -p \
  "${STAGE_DIR}/DEBIAN" \
  "${STAGE_DIR}/usr/bin" \
  "${STAGE_DIR}/usr/lib/${PKG_NAME}" \
  "${STAGE_DIR}/usr/share/APPLaunch/applications" \
  "${STAGE_DIR}/usr/share/APPLaunch/icons" \
  "${STAGE_DIR}/usr/share/applications" \
  "${STAGE_DIR}/usr/share/doc/${PKG_NAME}"

# Copy Python package (excluding caches)
cp -r "${PROJECT_DIR}/cz_batch_store" "${STAGE_DIR}/usr/lib/${PKG_NAME}/"
find "${STAGE_DIR}/usr/lib/${PKG_NAME}" -name "__pycache__" -type d -exec rm -rf {} +

# Executable launcher in /usr/bin
cat > "${STAGE_DIR}/usr/bin/${PKG_NAME}" << 'EOF'
#!/usr/bin/env python3
import sys
sys.path.insert(0, "/usr/lib/cz-batch-store")
from cz_batch_store.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
EOF
chmod 0755 "${STAGE_DIR}/usr/bin/${PKG_NAME}"

# Icon
ICON_SRC="${SCRIPT_DIR}/${PKG_NAME}.png"
if [[ ! -f "${ICON_SRC}" ]]; then
  python3 "${SCRIPT_DIR}/generate_icon.py" "${ICON_SRC}"
fi
cp "${ICON_SRC}" "${STAGE_DIR}/usr/share/APPLaunch/icons/${PKG_NAME}.png"
chmod 0644 "${STAGE_DIR}/usr/share/APPLaunch/icons/${PKG_NAME}.png"

# APPLaunch .desktop entry (Terminal=false -> native 320x170 framebuffer UI; works in APPLaunch & cardputerzero-launcher)
cat > "${STAGE_DIR}/usr/share/APPLaunch/applications/${PKG_NAME}.desktop" << 'EOF'
[Desktop Entry]
Type=Application
Name=Batch Store
Comment=Bulk Store Installer for Cardputer Zero
Exec=/usr/bin/cz-batch-store --ui fb
Icon=icons/cz-batch-store.png
Terminal=false
Categories=System;PackageManager;
EOF
chmod 0644 "${STAGE_DIR}/usr/share/APPLaunch/applications/${PKG_NAME}.desktop"

# Standard XDG .desktop entry (launches curses TUI in terminal)
cat > "${STAGE_DIR}/usr/share/applications/${PKG_NAME}.desktop" << 'EOF'
[Desktop Entry]
Type=Application
Name=Batch Store
Comment=Bulk Store Installer for Cardputer Zero
Exec=/usr/bin/cz-batch-store --ui tui
Icon=/usr/share/APPLaunch/icons/cz-batch-store.png
Terminal=true
Categories=System;PackageManager;
EOF
chmod 0644 "${STAGE_DIR}/usr/share/applications/${PKG_NAME}.desktop"

# Docs
cp "${PROJECT_DIR}/README.md" "${STAGE_DIR}/usr/share/doc/${PKG_NAME}/README.md"
chmod 0644 "${STAGE_DIR}/usr/share/doc/${PKG_NAME}/README.md"

# Installed-Size in KiB
INSTALLED_SIZE="$(du -sk "${STAGE_DIR}/usr" | awk '{print $1}')"

# DEBIAN/control
cat > "${STAGE_DIR}/DEBIAN/control" << EOF
Package: ${PKG_NAME}
Version: ${VERSION}
Section: admin
Priority: optional
Architecture: ${ARCH}
Maintainer: Cardputer Zero Community <dev@cardputerzero.org>
Installed-Size: ${INSTALLED_SIZE}
Depends: python3 (>= 3.9), apt, dpkg, sudo
Description: Cardputer Zero Bulk Store Installer
 Lightweight, zero-dependency TUI, native 320x170 framebuffer UI, and CLI
 for the M5Stack Cardputer Zero to batch-install, batch-upgrade, and
 batch-remove apps from the official Cardputer Zero Store with dual-mirror
 support, apt-get simulate disk guard, structured progress, profile
 export/import, and automatic fault-tolerant fallback.
EOF
chmod 0644 "${STAGE_DIR}/DEBIAN/control"

# DEBIAN/postinst: register official Store APT repo if missing
cat > "${STAGE_DIR}/DEBIAN/postinst" << 'EOF'
#!/bin/sh
set -e
REPO_FILE="/etc/apt/sources.list.d/cardputerzero.list"
REPO_LINE="deb [trusted=yes] https://cardputer-zero-repo.oss-cn-shenzhen.aliyuncs.com/packages stable main"

if [ "$1" = "configure" ]; then
    if [ ! -f "$REPO_FILE" ] || ! grep -q "cardputer-zero-repo.oss-cn-shenzhen.aliyuncs.com/packages" "$REPO_FILE" 2>/dev/null; then
        mkdir -p /etc/apt/sources.list.d
        printf "# Official M5Stack Cardputer Zero Store APT Repository\n%s\n" "$REPO_LINE" > "$REPO_FILE"
    fi
fi
exit 0
EOF
chmod 0755 "${STAGE_DIR}/DEBIAN/postinst"

DEB_FILE="${OUT_DIR}/${PKG_NAME}_${VERSION}_${ARCH}.deb"
dpkg-deb --build --root-owner-group "${STAGE_DIR}" "${DEB_FILE}"
echo "Built: ${DEB_FILE}"
