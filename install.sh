#!/usr/bin/env bash
# Install Lostrego for the current user, or under another prefix.
#
# The program goes to its own virtual environment in PREFIX/opt/lostrego. It
# uses the PySide6 and lmdb packages of the distribution; pip downloads the
# ones that are missing or too old.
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
if [ "$PREFIX" = "$DEFAULT_PREFIX" ]; then
    DATA_HOME="${XDG_DATA_HOME:-$PREFIX/share}"
else
    DATA_HOME="$PREFIX/share"
fi
VENV="$PREFIX/opt/$APP_ID"
LAUNCHER="$PREFIX/bin/$APP_ID"
ICON="$DATA_HOME/icons/hicolor/scalable/apps/$APP_ID.svg"
DESKTOP="$DATA_HOME/applications/$APP_ID.desktop"
# Where versions up to 0.2.0 put the program.
OLD_APP_DIR="$PREFIX/share/$APP_ID"

remove_old_version() {
    rm -rf "${OLD_APP_DIR:?}/$APP_ID"
    rmdir "$OLD_APP_DIR" 2>/dev/null || true
}

if $UNINSTALL; then
    rm -rf "${VENV:?}"
    rm -f "$LAUNCHER" "$ICON" "$DESKTOP"
    remove_old_version
else
    # Build from a copy: a build folder left in the source tree could add
    # modules that no longer exist.
    BUILD_DIR="$(mktemp -d)"
    trap 'rm -rf "$BUILD_DIR"' EXIT
    cp -r "$SOURCE_DIR"/{pyproject.toml,MANIFEST.in,README.md,LICENSE,src} \
        "$BUILD_DIR"

    python3 -m venv --clear --system-site-packages "$VENV"
    "$VENV/bin/python" -m pip install --quiet --disable-pip-version-check \
        "$BUILD_DIR"

    install -d "$(dirname "$LAUNCHER")"
    ln -sfn "$VENV/bin/$APP_ID" "$LAUNCHER"
    install -Dm644 "$SOURCE_DIR/src/$APP_ID/assets/$APP_ID.svg" "$ICON"
    install -Dm644 "$SOURCE_DIR/data/$APP_ID.desktop" "$DESKTOP"
    # Absolute path: the session PATH may not include PREFIX/bin.
    sed -i "s|^Exec=.*|Exec=\"$LAUNCHER\"|" "$DESKTOP"
    remove_old_version
fi

if command -v update-desktop-database >/dev/null; then
    update-desktop-database -q "$DATA_HOME/applications" || true
fi
if command -v kbuildsycoca6 >/dev/null; then
    kbuildsycoca6 >/dev/null 2>&1 || true
fi
if $UNINSTALL; then
    echo "Removed from $PREFIX. Your settings are kept."
else
    echo "Installed in $PREFIX. Start it from the menu or with $LAUNCHER"
fi
