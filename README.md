AI Claude

# Favorites: favorites tree for gedit

gedit plugin (Python, libpeas) that adds a favorites tree to the side panel,
plus a Nautilus extension that feeds it. Favorites are GIO URIs, so local
paths and anything GVfs can mount (`sftp://`, `smb://`, ...) work alike.
Targets gedit 48 on Ubuntu 26.04.

## Install

    sh install.sh

Restart gedit, enable the plugin under **Preferences > Plugins > Favorites**,
then pick **Favorites** in the side panel switcher (F9 toggles the panel).

Runtime deps: `python3-gi`, and `gvfs-backends` for remote locations. Both
ship with a stock Ubuntu desktop.

## Usage

| Action | How |
|---|---|
| Bookmark the active document | star button in the panel, or Ctrl+Alt+F |
| Toggle a tab's favorite state | right-click the tab > Toggle Favorite |
| Add a path or URI | plus button in the panel |
| Create a folder | folder button, or right-click a folder > New Folder Here |
| Rename, move, delete | right-click a favorite or folder |
| Open document without a favorite | listed under "Open"; right-click to add |

Single click activates a row: it switches to the tab if the location is
already loaded, otherwise it loads it. Open documents render bold with a
bullet marker, and the active document's row is selected.

The location entry accepts:

    sftp://web1/etc/nginx/nginx.conf
    web1:/etc/nginx/nginx.conf        (scp-style, rewritten to sftp://)
    jan@web1:/var/www/                (trailing slash = directory)
    /etc/hosts   or   ~/notes.txt

Host resolution goes through GVfs' sftp backend, which shells out to OpenSSH,
so `~/.ssh/config` applies: host aliases, `ProxyJump`, identity files.
A favorite directory is an expandable node, enumerated lazily and async.

## On-disk format

State lives in `~/.config/gedit-favorites/` (override with
`$GEDIT_FAVORITES_DIR`). There is no database: a subdirectory is a folder
node, and a favorite is one of:

1. a `.desktop` link file (what the plugin writes):

       [Desktop Entry]
       Type=Link
       Name=nginx.conf
       URL=sftp://web1/etc/nginx/nginx.conf

2. a `.link` file whose first non-comment line is a path or URI:

       echo 'web1:/etc/nginx/' > ~/.config/gedit-favorites/nginx.link

3. a symlink to a local file or directory.

A trailing `/` on the URL marks a directory. The panel watches the tree with
GFileMonitor, so out-of-band edits show up without a reload. The store root
may itself be a symlink, e.g. into a git working tree. Dotfiles and
dot-directories are ignored.

Expander state is cached in `~/.cache/gedit-favorites-expanded.json`.

## Nautilus extension

    sudo apt install python3-nautilus
    sh install-nautilus.sh
    nautilus -q

Adds **Add to gedit Favorites** to the selection context menu, with a
submenu to pick the destination folder, and an entry on the background menu
for the current directory. Works on GVfs mounts browsed in Nautilus. It only
writes link files into the store; the gedit panel picks them up via its file
monitor. Duplicate URIs within one folder are skipped.

## Layout

    favorites.plugin                     libpeas plugin descriptor
    favorites/__init__.py                GeditWindowActivatable + panel widget
    favorites/storage.py                 persistence layer (no GTK)
    nautilus/gedit_favorites_nautilus.py    Nautilus.MenuProvider

## Implementation notes

- **Side panel**: gedit 48 exposes a `Tepl.Panel`; the widget is wrapped in a
  `Tepl.PanelItem`. Fallbacks cover the gedit 45/46 signature and the legacy
  `Gtk.Stack`.
- **Tab popup menu**: gedit has no extension point for it. The plugin injects
  an item into the app-global `notebook-menu` GMenuModel and registers the
  matching GAction in the popup's private action group on `show-popup-menu`.
  If a gedit update breaks this, the item stays insensitive and everything
  else keeps working.
- **Delete** moves link files to the trash via GIO; targets are never touched.
- Tested against gedit 46.2; the 48.1 code paths follow the 48.1 sources.

## Upgrading from 1.0 (Dutch naming)

The module was renamed from `favorieten` to `favorites`, so gedit sees a new
plugin: re-enable it under Preferences > Plugins. Both install scripts remove
the old files. The store directory `~/.config/gedit-favorieten/` is renamed to
`~/.config/gedit-favorites/` automatically on first start, unless the new
directory already exists. `$GEDIT_FAVORIETEN_DIR` is no longer read; use
`$GEDIT_FAVORITES_DIR`.
