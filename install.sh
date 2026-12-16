#!/bin/sh
# Per-user install of the gedit plugin (no root needed).
set -e
SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="${XDG_DATA_HOME:-$HOME/.local/share}/gedit/plugins"
mkdir -p "$DEST"
# drop this plugin's previous install, including the pre-1.1 Dutch-named one
rm -rf "$DEST/favorites" "$DEST/favorieten"
rm -f "$DEST/favorieten.plugin"
cp -r "$SRC/favorites" "$DEST/favorites"
cp "$SRC/favorites.plugin" "$DEST/favorites.plugin"
rm -rf "$DEST/favorites/__pycache__"
echo "Installed to $DEST"
echo "Restart gedit, then enable it under Preferences > Plugins > Favorites."
