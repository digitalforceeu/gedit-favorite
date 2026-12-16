# -*- coding: utf-8 -*-
"""Persistence layer: favorites are a plain directory tree on disk.

Layout:
  ~/.config/gedit-favorites/            (override: $GEDIT_FAVORITES_DIR)
      Name.desktop                       -> a favorite (Type=Link, URL=...)
      Subdir/                            -> a folder node in the tree
          Other.desktop

Also accepted as a favorite:
  * a symlink to a local file or directory
  * a *.link file whose first non-comment line is a path or URI

A trailing '/' on the URL marks the target as a directory (expandable node).
No GTK imports here, so the module is unit-testable headless.
"""

import os
import re
import shutil

from gi.repository import Gio, GLib

LINK_EXTS = (".desktop", ".link")
_SCP_RE = re.compile(r"^((?:[\w.\-]+@)?[\w.\-]+):(/.*|~.*)?$")


def fav_root():
    """Return the store root, creating it on first use."""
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


def norm_uri(uri):
    """Canonicalise a URI so it can be compared against open documents."""
    try:
        uri = Gio.File.new_for_uri(uri).get_uri()
    except Exception:
        pass
    # strip the trailing slash, except for the root (sftp://host/)
    if uri.endswith("/") and not re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*://[^/]*/$", uri):
        uri = uri.rstrip("/")
    return uri


def parse_location(text, base_dir=None):
    """Parse user input into (uri, is_dir).

    Accepts a URI (sftp://host/path), an absolute path, ~/path, and the
    scp-style host:/path or user@host:/path, which maps to sftp://.
    Returns (None, False) if the input is not a usable location.
    """
    text = (text or "").strip()
    if not text:
        return None, False
    is_dir = text.endswith("/") and text != "/"

    if "://" in text:
        return norm_uri(text), is_dir
    if text.startswith("~"):
        return Gio.File.new_for_path(os.path.expanduser(text)).get_uri(), is_dir
    if text.startswith("/"):
        return Gio.File.new_for_path(text).get_uri(), is_dir

    m = _SCP_RE.match(text)
    if m:
        host, path = m.group(1), m.group(2) or "/"
        if path.startswith("~"):
            # sftp has no tilde expansion; drop the ~ prefix
            path = "/" + path.lstrip("~/")
        return norm_uri("sftp://%s%s" % (host, path)), is_dir or path == "/"

    if base_dir:
        full = os.path.normpath(os.path.join(base_dir, text))
        return Gio.File.new_for_path(full).get_uri(), is_dir
    return None, False


def default_name(uri):
    f = Gio.File.new_for_uri(uri)
    name = f.get_basename() or ""
    if name in ("", "/"):
        # server root: fall back to the hostname
        m = re.match(r"^[a-z0-9+.\-]+://([^/]+)", uri)
        name = m.group(1) if m else uri
    return name


def _safe_filename(name):
    name = name.strip().replace("/", "-").replace("\n", " ")
    name = name.lstrip(".") or "favorite"
    return name[:120]


def unique_path(folder, name, ext=""):
    base = _safe_filename(name)
    cand = os.path.join(folder, base + ext)
    n = 2
    while os.path.lexists(cand):
        cand = os.path.join(folder, "%s (%d)%s" % (base, n, ext))
        n += 1
    return cand


class Entry:
    """One directory entry of the store: a folder or a favorite."""

    __slots__ = ("kind", "name", "path", "uri", "is_dir")

    def __init__(self, kind, name, path, uri=None, is_dir=False):
        self.kind = kind          # 'folder' or 'fav'
        self.name = name
        self.path = path          # path of the directory or link file
        self.uri = uri
        self.is_dir = is_dir

    def __repr__(self):
        return "Entry(%s, %r, %r, dir=%s)" % (self.kind, self.name, self.uri, self.is_dir)


def _read_link_file(path):
    """Parse a .desktop or .link file. Returns (name, uri, is_dir) or None."""
    name = None
    url = None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.read(65536).splitlines()
    except OSError:
        return None

    for line in lines:
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("["):
            continue
        if "=" in s and re.match(r"^[A-Za-z][A-Za-z0-9\-\[\]@_]*\s*=", s):
            key, val = s.split("=", 1)
            key, val = key.strip(), val.strip()
            if key == "URL" and url is None:
                url = val
            elif key == "Name" and name is None:
                name = val
        elif url is None:
            # bare line: a path or URI
            url = s
    if not url:
        return None
    uri, is_dir = parse_location(url, os.path.dirname(path))
    if not uri:
        return None
    return name, uri, is_dir


def list_folder(folder):
    """List one store directory (non-recursive): folders first, then favorites."""
    folders, favs = [], []
    try:
        it = sorted(os.scandir(folder), key=lambda e: e.name.lower())
    except OSError:
        return []

    for e in it:
        if e.name.startswith("."):
            continue
        try:
            if e.is_symlink():
                target = os.readlink(e.path)
                if "://" in target:
                    uri, is_dir = parse_location(target)
                else:
                    full = os.path.normpath(os.path.join(folder, target))
                    uri = Gio.File.new_for_path(full).get_uri()
                    is_dir = os.path.isdir(full)
                if uri:
                    favs.append(Entry("fav", e.name, e.path, uri, is_dir))
            elif e.is_dir():
                folders.append(Entry("folder", e.name, e.path))
            elif e.name.lower().endswith(LINK_EXTS):
                res = _read_link_file(e.path)
                if res:
                    name, uri, is_dir = res
                    stem = os.path.splitext(e.name)[0]
                    favs.append(Entry("fav", name or stem, e.path, uri, is_dir))
        except OSError:
            continue

    favs.sort(key=lambda x: x.name.lower())
    return folders + favs


def all_folders(root=None):
    """Walk the store and return every folder as (relative, absolute) path."""
    root = root or fav_root()
    out = []
    for cur, dirs, _files in os.walk(root):
        dirs[:] = sorted([d for d in dirs if not d.startswith(".")], key=str.lower)
        for d in dirs:
            full = os.path.join(cur, d)
            if not os.path.islink(full):
                out.append((os.path.relpath(full, root), full))
    return out


def find_uri_in_folder(folder, uri):
    uri = norm_uri(uri)
    for e in list_folder(folder):
        if e.kind == "fav" and e.uri == uri:
            return e
    return None


def add_favorite(folder, uri, name=None, is_dir=False):
    """Write a .desktop link file. Returns its path."""
    uri = norm_uri(uri)
    name = (name or "").strip() or default_name(uri)
    url = uri
    if is_dir and not url.endswith("/"):
        url += "/"
    path = unique_path(folder, name, ".desktop")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("[Desktop Entry]\nType=Link\nName=%s\nURL=%s\n"
                 % (name.replace("\n", " "), url))
    return path


def add_folder(parent, name):
    path = unique_path(parent, name)
    os.mkdir(path)
    return path


def rename(path, new_name):
    """Rename a folder or favorite. Returns the new path."""
    new_name = new_name.strip()
    if not new_name:
        return path
    folder = os.path.dirname(path)

    if os.path.isdir(path) and not os.path.islink(path):
        target = os.path.join(folder, _safe_filename(new_name))
        if os.path.normpath(target) == os.path.normpath(path):
            return path
        target = unique_path(folder, new_name)
        os.rename(path, target)
        return target

    ext = ""
    low = path.lower()
    for e in LINK_EXTS:
        if low.endswith(e) and not os.path.islink(path):
            ext = e
    if ext == ".desktop":
        # keep the Name= key in sync with the file name
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.read().splitlines()
        except OSError:
            lines = []
        found = False
        for i, line in enumerate(lines):
            if line.strip().startswith("Name=") or re.match(r"^\s*Name\s*=", line):
                lines[i] = "Name=%s" % new_name
                found = True
                break
        if not found:
            lines.append("Name=%s" % new_name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

    target = os.path.join(folder, _safe_filename(new_name) + ext)
    if os.path.normpath(target) != os.path.normpath(path):
        target = unique_path(folder, new_name, ext)
        os.rename(path, target)
    return target


def move(path, dest_folder):
    if os.path.normpath(os.path.dirname(path)) == os.path.normpath(dest_folder):
        return path
    # refuse to move a folder into its own subtree
    if os.path.isdir(path) and not os.path.islink(path):
        p = os.path.normpath(path) + os.sep
        if (os.path.normpath(dest_folder) + os.sep).startswith(p):
            raise ValueError("A folder cannot be moved into itself")
    base = os.path.basename(path)
    stem, ext = (base, "")
    if not os.path.isdir(path) or os.path.islink(path):
        s, e = os.path.splitext(base)
        if e.lower() in LINK_EXTS:
            stem, ext = s, e
    target = os.path.join(dest_folder, base)
    if os.path.lexists(target):
        target = unique_path(dest_folder, stem, ext)
    os.rename(path, target)
    return target


def remove(path):
    """Delete a favorite or folder: trash it via GIO, else unlink/rmtree."""
    try:
        Gio.File.new_for_path(path).trash(None)
        return
    except GLib.Error:
        pass
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.remove(path)
