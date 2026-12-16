# -*- coding: utf-8 -*-
"""Nautilus extension: add files and directories to the gedit favorites.

Adds a MenuProvider entry to the selection context menu (works on GVfs
mounts such as sftp:// too) with a submenu to pick the destination folder,
plus a background-menu entry for the current directory.

Writes the same .desktop link files as the gedit plugin into
~/.config/gedit-favorites/ (override: $GEDIT_FAVORITES_DIR). The gedit
panel picks the change up through its GFileMonitor; there is no IPC.

Deliberately self-contained (no import of the gedit plugin). Requires
python3-nautilus. Handles both the 4.0 (Nautilus 43+) and 3.0 extension API.
"""

import os
import re

from gi.repository import GLib, GObject, Nautilus

MAX_FOLDERS = 40


def fav_root():
    path = os.environ.get("GEDIT_FAVORITES_DIR")
    if not path:
        path = os.path.join(GLib.get_user_config_dir(), "gedit-favorites")
        # one-shot migration from the pre-1.1 (Dutch) directory name
        legacy = os.path.join(GLib.get_user_config_dir(), "gedit-favorieten")
        if not os.path.lexists(path) and os.path.lexists(legacy):
            try:
                os.rename(legacy, path)
            except OSError:
                pass
    path = os.path.expanduser(path)
    os.makedirs(path, exist_ok=True)
    return path


def all_folders(root):
    out = []
    for cur, dirs, _files in os.walk(root):
        dirs[:] = sorted([d for d in dirs if not d.startswith(".")
                          and not os.path.islink(os.path.join(cur, d))],
                         key=str.lower)
        for d in dirs:
            full = os.path.join(cur, d)
            out.append((os.path.relpath(full, root), full))
    return out


def _norm(uri):
    if uri.endswith("/") and not re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*://[^/]*/$", uri):
        uri = uri.rstrip("/")
    return uri


def _existing_uris(folder):
    """Collect the URL= values of the favorites already in this folder."""
    found = set()
    try:
        names = os.listdir(folder)
    except OSError:
        return found
    for name in names:
        if not name.lower().endswith(".desktop"):
            continue
        try:
            with open(os.path.join(folder, name), "r", encoding="utf-8",
                      errors="replace") as fh:
                for line in fh:
                    if line.startswith("URL="):
                        found.add(_norm(line[4:].strip()))
                        break
        except OSError:
            pass
    return found


def _unique_path(folder, name):
    base = name.strip().replace("/", "-").replace("\n", " ").lstrip(".") or "favorite"
    base = base[:120]
    cand = os.path.join(folder, base + ".desktop")
    n = 2
    while os.path.lexists(cand):
        cand = os.path.join(folder, "%s (%d).desktop" % (base, n))
        n += 1
    return cand


def add_favorite(folder, uri, name, is_dir):
    """Write the link file. Returns False if the URI is already present."""
    uri = _norm(uri)
    if uri in _existing_uris(folder):
        return False
    url = uri + "/" if is_dir and not uri.endswith("/") else uri
    with open(_unique_path(folder, name), "w", encoding="utf-8") as fh:
        fh.write("[Desktop Entry]\nType=Link\nName=%s\nURL=%s\n"
                 % (name.replace("\n", " "), url))
    return True


class GeditFavoritesExtension(GObject.GObject, Nautilus.MenuProvider):

    def _add(self, _item, entries, folder):
        for uri, name, is_dir in entries:
            try:
                add_favorite(folder, uri, name, is_dir)
            except OSError as err:
                print("gedit-favorites: could not add favorite:", err)

    def _build(self, prefix, label, entries):
        root = fav_root()
        top = Nautilus.MenuItem(
            name="GeditFavorites::%s" % prefix, label=label,
            tip="Create a favorite for the gedit Favorites side panel")
        folders = all_folders(root)
        if not folders:
            # no folders yet: flat item that adds straight to the store root
            top.connect("activate", self._add, entries, root)
            return [top]

        submenu = Nautilus.Menu()
        top.set_submenu(submenu)
        item = Nautilus.MenuItem(name="GeditFavorites::%s_root" % prefix,
                                 label="(top level)")
        item.connect("activate", self._add, entries, root)
        submenu.append_item(item)
        for i, (rel, full) in enumerate(folders[:MAX_FOLDERS]):
            item = Nautilus.MenuItem(
                name="GeditFavorites::%s_%d" % (prefix, i),
                label=rel.replace("_", "__"))
            item.connect("activate", self._add, entries, full)
            submenu.append_item(item)
        return [top]

    @staticmethod
    def _entry(f):
        uri = f.get_uri()
        if not uri or uri.startswith(("trash:", "recent:", "computer:",
                                      "network:", "burn:", "starred:",
                                      "x-nautilus-search:")):
            return None
        return (uri, f.get_name() or uri, f.is_directory())

    # API 4.0: get_file_items(files); API 3.0: get_file_items(window, files)
    def get_file_items(self, *args):
        files = args[-1]
        entries = [e for e in (self._entry(f) for f in files) if e]
        if not entries:
            return []
        label = "Add to gedit Favorites"
        if len(entries) > 1:
            label = "Add %d Items to gedit Favorites" % len(entries)
        return self._build("add", label, entries)

    # API 4.0: get_background_items(folder); 3.0: (window, folder)
    def get_background_items(self, *args):
        entry = self._entry(args[-1])
        if not entry:
            return []
        return self._build("add_bg", "Add This Folder to gedit Favorites",
                           [entry])
