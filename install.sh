#!/usr/bin/env bash
# Install Lostrego for the current user, or under another prefix.
set -euo pipefail

APP_ID=lostrego
DEFAULT_PREFIX="$HOME/.local"
PREFIX="$DEFAULT_PREFIX"
UNINSTALL=false

usage() {
    echo "Usage: $0 [--prefix PREFIX] [--uninstall]"
    echo "Default prefix: $DEFAULT_PREFIX"
}

while [ $# -gt 0 ]; do
    case "$1" in
        --prefix) PREFIX="${2:?--prefix needs a value}"; shift 2 ;;
        --uninstall) UNINSTALL=true; shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done
case "$PREFIX" in
    /*) ;;
    *) echo "The prefix must be an absolute path" >&2; exit 2 ;;
esac

SOURCE_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="$PREFIX/share/$APP_ID"
LAUNCHER="$PREFIX/bin/$APP_ID"
ICON="$PREFIX/share/icons/hicolor/scalable/apps/$APP_ID.svg"
DESKTOP="$PREFIX/share/applications/$APP_ID.desktop"
PACKAGE_DIR="$SOURCE_DIR/src/$APP_ID"

if $UNINSTALL; then
    rm -f "$LAUNCHER" "$ICON" "$DESKTOP"
    rm -rf "${APP_DIR:?}/$APP_ID"
    rmdir "$APP_DIR" 2>/dev/null || true
else
    python3 -c 'import lmdb, PySide6' 2>/dev/null ||
        echo "Warning: python3 cannot import lmdb or PySide6;" \
             "see README.md" >&2
    # Start clean, so modules removed from a newer version do not linger.
    rm -rf "${APP_DIR:?}/$APP_ID"
    install -Dm644 -t "$APP_DIR/$APP_ID" "$PACKAGE_DIR"/*.py
    install -Dm644 -t "$APP_DIR/$APP_ID/assets" "$PACKAGE_DIR"/assets/*.svg
    install -Dm644 -t "$APP_DIR/$APP_ID/docs" "$PACKAGE_DIR"/docs/*.md
    install -Dm644 "$PACKAGE_DIR/assets/$APP_ID.svg" "$ICON"
    install -d "$(dirname "$LAUNCHER")" "$(dirname "$DESKTOP")"
    # -P keeps the current folder out of the module search path.
    cat > "$LAUNCHER" <<EOF_LAUNCHER
#!/bin/sh
PYTHONPATH="$APP_DIR\${PYTHONPATH:+:\$PYTHONPATH}" \\
    exec python3 -P -m $APP_ID "\$@"
EOF_LAUNCHER
    chmod 755 "$LAUNCHER"
    # Absolute path: the session PATH may not include PREFIX/bin.
    sed "s|^Exec=.*|Exec=\"$LAUNCHER\"|" \
        "$SOURCE_DIR/data/$APP_ID.desktop" > "$DESKTOP"
fi

if command -v update-desktop-database >/dev/null; then
    update-desktop-database -q "$PREFIX/share/applications" || true
fi
if command -v kbuildsycoca6 >/dev/null; then
    kbuildsycoca6 >/dev/null 2>&1 || true
fi
$UNINSTALL && echo "Removed from $PREFIX" || echo "Installed in $PREFIX"
