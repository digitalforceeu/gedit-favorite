#!/bin/sh
# Per-user install of the Nautilus extension (nautilus-python).
set -e
SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="${XDG_DATA_HOME:-$HOME/.local/share}/nautilus-python/extensions"
mkdir -p "$DEST"
# drop the pre-1.1 Dutch-named extension so the menu entry is not duplicated
rm -f "$DEST/gedit_favorieten_nautilus.py"
cp "$SRC/nautilus/gedit_favorites_nautilus.py" "$DEST/"
echo "Installed to $DEST"
if ! dpkg -s python3-nautilus >/dev/null 2>&1; then
    echo "Missing dependency: python3-nautilus. Install it with:"
    echo "    sudo apt install python3-nautilus"
fi
echo "Restart Nautilus with:  nautilus -q"
