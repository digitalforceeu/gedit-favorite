# -*- coding: utf-8 -*-
"""Favorites: gedit plugin providing a favorites tree in the side panel.

Targets gedit 48 (Tepl.Panel / Tepl.PanelItem API), with fallbacks for the
older side-panel APIs. Favorites are GIO URIs, so anything GVfs can mount
(sftp://, smb://, ...) works. Persistence lives in storage.py.
"""

import json
import os

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gedit", "3.0")
try:
    gi.require_version("Tepl", "6")
    from gi.repository import Tepl
except (ValueError, ImportError):
    Tepl = None

from gi.repository import Gdk, Gedit, Gio, GLib, GObject, Gtk, Pango

from . import storage

PANEL_NAME = "GeditFavoritesPanel"
PANEL_TITLE = "Favorites"
ACTION_NAME = "favorites-add-current"
ACCEL = "<Primary><Alt>f"
TAB_ACTION = "favorite-toggle"
TAB_LABEL = "Toggle Favorite"

# TreeStore column indices
(C_ICON, C_LABEL, C_WEIGHT, C_KIND, C_URI, C_PATH, C_MARK, C_TIP, C_STYLE) = range(9)

# row kinds (C_KIND discriminator)
K_FOLDER = "folder"        # favorites folder (real directory on disk)
K_FAV = "fav"              # favorite pointing at a file
K_FAVDIR = "favdir"        # favorite pointing at a directory (local or remote)
K_CHILD = "child"          # file inside a favorite directory
K_CHILDDIR = "childdir"    # subdirectory inside a favorite directory
K_DUMMY = "dummy"          # placeholder row: loading / empty / error
K_SEP = "sep"
K_OPENHDR = "openhdr"      # header row of the open-documents section
K_OPEN = "open"            # open document without a favorite

OPEN_MARK = "●"
LISTABLE = (K_FAVDIR, K_CHILDDIR)
ATTRS = "standard::name,standard::display-name,standard::type,standard::is-backup"


def _esc(text):
    return GLib.markup_escape_text(text or "")


def _display(uri):
    try:
        return Gio.File.new_for_uri(uri).get_parse_name()
    except Exception:
        return uri


def _doc_uri(doc):
    try:
        loc = doc.get_file().get_location()
    except Exception:
        loc = None
    return loc.get_uri() if loc is not None else None


def _app(window):
    """Return the GApplication. The window is not necessarily attached to
    it yet while do_activate() runs, so fall back to the default instance."""
    app = window.get_application() if window is not None else None
    return app or Gio.Application.get_default()


class FavoritesPanel(Gtk.Box):
    def __init__(self, window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.window = window
        self.root = storage.fav_root()
        self._monitors = []
        self._rebuild_id = 0
        self._refresh_id = 0
        self._cancellable = Gio.Cancellable()
        self._open_tabs = []
        self._restoring = False
        self._state_file = os.path.join(GLib.get_user_cache_dir(),
                                        "gedit-favorites-expanded.json")
        self._expanded = self._load_state()

        self._build_toolbar()
        self._build_tree()
        self.show_all()
        self.rebuild()

    # ----------------------------------------------- widget construction

    def _build_toolbar(self):
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        bar.set_border_width(3)

        def button(icon, tip, cb):
            b = Gtk.Button.new_from_icon_name(icon, Gtk.IconSize.MENU)
            b.set_relief(Gtk.ReliefStyle.NONE)
            b.set_tooltip_text(tip)
            b.connect("clicked", lambda *_: cb())
            bar.pack_start(b, False, False, 0)
            return b

        button("starred-symbolic",
               "Add current document to favorites (Ctrl+Alt+F)",
               self.add_current_document)
        button("list-add-symbolic", "Add Path or URI…",
               lambda: self.add_location_dialog())
        button("folder-new-symbolic", "New Folder…",
               lambda: self.new_folder_dialog())

        b = Gtk.Button.new_from_icon_name("view-refresh-symbolic", Gtk.IconSize.MENU)
        b.set_relief(Gtk.ReliefStyle.NONE)
        b.set_tooltip_text("Refresh")
        b.connect("clicked", lambda *_: self.rebuild())
        bar.pack_end(b, False, False, 0)
        b = Gtk.Button.new_from_icon_name("folder-open-symbolic", Gtk.IconSize.MENU)
        b.set_relief(Gtk.ReliefStyle.NONE)
        b.set_tooltip_text("Open Favorites Folder in File Manager")
        b.connect("clicked", lambda *_: self.open_root_in_files())
        bar.pack_end(b, False, False, 0)

        self.pack_start(bar, False, False, 0)

    def _build_tree(self):
        self.store = Gtk.TreeStore(str, str, int, str, str, str, str, str, int)
        self.view = Gtk.TreeView(model=self.store)
        self.view.set_headers_visible(False)
        self.view.set_activate_on_single_click(True)
        self.view.set_enable_search(True)
        self.view.set_search_column(C_LABEL)
        self.view.set_tooltip_column(C_TIP)
        self.view.set_row_separator_func(
            lambda model, it, _d: model[it][C_KIND] == K_SEP, None)

        col = Gtk.TreeViewColumn()
        r_icon = Gtk.CellRendererPixbuf()
        col.pack_start(r_icon, False)
        col.add_attribute(r_icon, "icon-name", C_ICON)
        r_text = Gtk.CellRendererText()
        r_text.set_property("ellipsize", Pango.EllipsizeMode.END)
        col.pack_start(r_text, True)
        col.add_attribute(r_text, "text", C_LABEL)
        col.add_attribute(r_text, "weight", C_WEIGHT)
        col.add_attribute(r_text, "style", C_STYLE)
        r_mark = Gtk.CellRendererText()
        r_mark.set_property("xalign", 1.0)
        col.pack_end(r_mark, False)
        col.add_attribute(r_mark, "text", C_MARK)
        col.set_expand(True)
        self.view.append_column(col)

        self.view.connect("row-activated", self._on_row_activated)
        self.view.connect("row-expanded", self._on_row_expanded)
        self.view.connect("row-collapsed", self._on_row_collapsed)
        self.view.connect("button-press-event", self._on_button_press)
        self.view.connect("popup-menu", self._on_popup_menu_key)

        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        sw.add(self.view)
        self.pack_start(sw, True, True, 0)

    def destroy_panel(self):
        self._cancellable.cancel()
        self._clear_monitors()
        for sid in (self._rebuild_id, self._refresh_id):
            if sid:
                GLib.source_remove(sid)
        self._rebuild_id = self._refresh_id = 0

    # ---------------------------------------- expander state persistence

    def _load_state(self):
        try:
            with open(self._state_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_state(self):
        try:
            with open(self._state_file, "w", encoding="utf-8") as fh:
                json.dump(self._expanded, fh)
        except OSError:
            pass

    def _key(self, it):
        row = self.store[it]
        kind = row[C_KIND]
        if kind == K_FOLDER:
            return "F:" + os.path.relpath(row[C_PATH], self.root)
        if kind == K_FAVDIR:
            return "D:" + os.path.relpath(row[C_PATH], self.root)
        if kind == K_CHILDDIR:
            return "C:" + row[C_URI]
        if kind == K_OPENHDR:
            return "O"
        return None

    def _want_expanded(self, it):
        key = self._key(it)
        if key is None:
            return False
        default = key[0] in ("F", "O")   # folders and the open section default to expanded
        return self._expanded.get(key, default)

    # -------------------------------------------------- model population

    def schedule_rebuild(self, *_args):
        if not self._rebuild_id:
            self._rebuild_id = GLib.timeout_add(200, self._rebuild_cb)

    def _rebuild_cb(self):
        self._rebuild_id = 0
        self.rebuild()
        return False

    def _clear_monitors(self):
        for m in self._monitors:
            m.cancel()
        self._monitors = []

    def _monitor(self, folder):
        try:
            m = Gio.File.new_for_path(folder).monitor_directory(
                Gio.FileMonitorFlags.WATCH_MOVES, None)
        except GLib.Error:
            return
        m.connect("changed", self.schedule_rebuild)
        self._monitors.append(m)

    def rebuild(self):
        """Rescan the store directory and rebuild the whole model from scratch."""
        self._cancellable.cancel()
        self._cancellable = Gio.Cancellable()
        self._clear_monitors()

        self._restoring = True
        self.store.clear()
        count = self._fill_folder(None, self.root)
        if count == 0:
            self.store.append(None, [
                "", "No favorites yet", Pango.Weight.NORMAL, K_DUMMY, "", "",
                "", "Click the star to add the current document",
                Pango.Style.ITALIC])
        self.store.append(None, ["", "", 0, K_SEP, "", "", "", "", 0])
        self._open_iter = self.store.append(None, [
            "", "Open", Pango.Weight.BOLD, K_OPENHDR, "", "", "",
            "Open documents that are not a favorite", Pango.Style.NORMAL])
        self._restore_expanded(None)
        self._restoring = False
        self.refresh_open_state()

    def _fill_folder(self, parent, folder):
        self._monitor(folder)
        n = 0
        for e in storage.list_folder(folder):
            n += 1
            if e.kind == "folder":
                it = self.store.append(parent, [
                    "folder", e.name, Pango.Weight.NORMAL, K_FOLDER, "", e.path,
                    "", _esc(e.path), Pango.Style.NORMAL])
                self._fill_folder(it, e.path)
            elif e.is_dir:
                local = e.uri.startswith("file://")
                it = self.store.append(parent, [
                    "folder" if local else "folder-remote", e.name,
                    Pango.Weight.NORMAL, K_FAVDIR, e.uri, e.path, "",
                    _esc(_display(e.uri)), Pango.Style.NORMAL])
                self._add_dummy(it, "Loading…", "unloaded")
            else:
                self.store.append(parent, [
                    "text-x-generic", e.name, Pango.Weight.NORMAL, K_FAV,
                    e.uri, e.path, "", _esc(_display(e.uri)), Pango.Style.NORMAL])
        return n

    def _add_dummy(self, parent, text, tag=""):
        return self.store.append(parent, [
            "", text, Pango.Weight.NORMAL, K_DUMMY, tag, "", "", _esc(text),
            Pango.Style.ITALIC])

    def _restore_expanded(self, parent):
        it = self.store.iter_children(parent)
        while it is not None:
            if self.store.iter_has_child(it) and self._want_expanded(it):
                self.view.expand_row(self.store.get_path(it), False)
                self._maybe_load(it)
                self._restore_expanded(it)
            it = self.store.iter_next(it)

    # -------------------- favorite directories (lazy async enumeration)

    def _maybe_load(self, it):
        """Kick off the async enumeration of a favorite directory on first expand."""
        if self.store[it][C_KIND] not in LISTABLE:
            return
        child = self.store.iter_children(it)
        if child is None:
            return
        crow = self.store[child]
        if crow[C_KIND] != K_DUMMY or crow[C_URI] != "unloaded":
            return
        crow[C_URI] = "loading"
        ref = Gtk.TreeRowReference.new(self.store, self.store.get_path(it))
        gfile = Gio.File.new_for_uri(self.store[it][C_URI])
        self._enumerate(gfile, ref, self._cancellable, may_mount=True)

    def _enumerate(self, gfile, ref, cancellable, may_mount):
        gfile.enumerate_children_async(
            ATTRS, Gio.FileQueryInfoFlags.NONE, GLib.PRIORITY_DEFAULT,
            cancellable, self._on_enumerate, (ref, cancellable, may_mount))

    def _on_enumerate(self, gfile, result, data):
        ref, cancellable, may_mount = data
        try:
            enumerator = gfile.enumerate_children_finish(result)
        except GLib.Error as err:
            if cancellable.is_cancelled():
                return
            if may_mount and err.matches(Gio.io_error_quark(),
                                         Gio.IOErrorEnum.NOT_MOUNTED):
                op = Gtk.MountOperation.new(self.window)
                gfile.mount_enclosing_volume(
                    Gio.MountMountFlags.NONE, op, cancellable,
                    self._on_mounted, (ref, cancellable))
                return
            self._listing_done(ref, [], err.message)
            return
        enumerator.next_files_async(
            500, GLib.PRIORITY_DEFAULT, cancellable,
            self._on_next_files, (ref, cancellable, gfile, []))

    def _on_mounted(self, gfile, result, data):
        ref, cancellable = data
        try:
            gfile.mount_enclosing_volume_finish(result)
        except GLib.Error as err:
            if cancellable.is_cancelled():
                return
            if not err.matches(Gio.io_error_quark(), Gio.IOErrorEnum.ALREADY_MOUNTED):
                self._listing_done(ref, [], err.message)
                return
        self._enumerate(gfile, ref, cancellable, may_mount=False)

    def _on_next_files(self, enumerator, result, data):
        ref, cancellable, gfile, acc = data
        try:
            infos = enumerator.next_files_finish(result)
        except GLib.Error as err:
            if not cancellable.is_cancelled():
                self._listing_done(ref, acc, err.message)
            return
        if infos:
            for info in infos:
                is_dir = info.get_file_type() == Gio.FileType.DIRECTORY
                name = info.get_name()
                acc.append((not is_dir, (info.get_display_name() or name).lower(),
                            info.get_display_name() or name,
                            gfile.get_child(name).get_uri(), is_dir))
            enumerator.next_files_async(
                500, GLib.PRIORITY_DEFAULT, cancellable,
                self._on_next_files, (ref, cancellable, gfile, acc))
            return
        enumerator.close_async(GLib.PRIORITY_DEFAULT, None, None, None)
        self._listing_done(ref, acc, None)

    def _listing_done(self, ref, entries, error):
        if not ref.valid():
            return
        parent = self.store.get_iter(ref.get_path())
        # drop stale children (the placeholder row)
        child = self.store.iter_children(parent)
        while child is not None:
            if not self.store.remove(child):
                break
        if error and not entries:
            self._add_dummy(parent, "Error: " + error, "error")
        elif not entries:
            self._add_dummy(parent, "(empty)", "empty")
        else:
            self._restoring = True
            todo = []
            for _nd, _low, name, uri, is_dir in sorted(entries):
                if is_dir:
                    it = self.store.append(parent, [
                        "folder", name, Pango.Weight.NORMAL, K_CHILDDIR, uri, "",
                        "", _esc(_display(uri)), Pango.Style.NORMAL])
                    self._add_dummy(it, "Loading…", "unloaded")
                    if self._want_expanded(it):
                        todo.append(Gtk.TreeRowReference.new(
                            self.store, self.store.get_path(it)))
                else:
                    self.store.append(parent, [
                        "text-x-generic", name, Pango.Weight.NORMAL, K_CHILD,
                        uri, "", "", _esc(_display(uri)), Pango.Style.NORMAL])
            self._restoring = False
            for r in todo:
                if r.valid():
                    self.view.expand_row(r.get_path(), False)
        self.view.expand_row(ref.get_path(), False)
        self.refresh_open_state()

    def reload_listing(self, it):
        """Invalidate and re-enumerate a favorite directory."""
        child = self.store.iter_children(it)
        while child is not None:
            if not self.store.remove(child):
                break
        self._add_dummy(it, "Loading…", "unloaded")
        self.view.expand_row(self.store.get_path(it), False)
        self._maybe_load(it)

    # ------------------------------------------ open-document state sync

    def schedule_refresh(self, *_args):
        if not self._refresh_id:
            self._refresh_id = GLib.idle_add(self._refresh_cb)

    def _refresh_cb(self):
        self._refresh_id = 0
        self.refresh_open_state()
        return False

    def refresh_open_state(self):
        """Sync weight/marker columns with the open tabs and repopulate the
        open-documents section."""
        tabs = []
        for doc in self.window.get_documents():
            tab = Gedit.Tab.get_from_document(doc)
            if tab is not None:
                tabs.append((tab, _doc_uri(doc)))
        open_uris = {u for _t, u in tabs if u}
        active = self.window.get_active_tab()
        active_uri = None
        if active is not None:
            active_uri = _doc_uri(active.get_document())

        fav_uris = set()
        active_iter = [None]

        def walk(parent):
            it = self.store.iter_children(parent)
            while it is not None:
                row = self.store[it]
                kind = row[C_KIND]
                if kind in (K_FAV, K_CHILD):
                    is_open = row[C_URI] in open_uris
                    if kind == K_FAV:
                        fav_uris.add(row[C_URI])
                    weight = Pango.Weight.BOLD if is_open else Pango.Weight.NORMAL
                    mark = OPEN_MARK if is_open else ""
                    if row[C_WEIGHT] != weight:
                        row[C_WEIGHT] = weight
                    if row[C_MARK] != mark:
                        row[C_MARK] = mark
                    if is_open and row[C_URI] == active_uri and active_iter[0] is None:
                        active_iter[0] = it.copy()
                if kind in (K_FOLDER, K_FAVDIR, K_CHILDDIR):
                    walk(it)
                it = self.store.iter_next(it)

        walk(None)

        # open section: documents that are not a direct favorite
        hdr = self._open_iter
        child = self.store.iter_children(hdr)
        while child is not None:
            if not self.store.remove(child):
                break
        self._open_tabs = []
        for tab, uri in tabs:
            if uri and uri in fav_uris:
                continue
            name = tab.get_property("name") or "Untitled Document"
            idx = len(self._open_tabs)
            self._open_tabs.append(tab)
            it = self.store.append(hdr, [
                "text-x-generic", name, Pango.Weight.BOLD, K_OPEN, uri or "",
                str(idx), OPEN_MARK,
                _esc(_display(uri)) if uri else "Not saved yet",
                Pango.Style.NORMAL])
            if tab == active and active_iter[0] is None:
                active_iter[0] = it
        self.store[hdr][C_LABEL] = "Open (%d)" % len(self._open_tabs) \
            if self._open_tabs else "Open"
        if self._want_expanded(hdr) and self.store.iter_has_child(hdr):
            self._restoring = True
            self.view.expand_row(self.store.get_path(hdr), False)
            self._restoring = False

        # select the active document's row (only if all ancestors are expanded)
        sel = self.view.get_selection()
        if active_iter[0] is not None:
            path = self.store.get_path(active_iter[0])
            parent = path.copy()
            visible = True
            while parent.up() and parent.get_depth() > 0:
                if not self.view.row_expanded(parent):
                    visible = False
                    break
            if visible:
                sel.select_path(path)
                self.view.scroll_to_cell(path, None, False, 0, 0)

    # --------------------------------------------------- signal handlers

    def _on_row_expanded(self, _view, it, _path):
        if not self._restoring:
            key = self._key(it)
            if key:
                self._expanded[key] = True
                self._save_state()
        self._maybe_load(it)

    def _on_row_collapsed(self, _view, it, _path):
        if self._restoring:
            return
        key = self._key(it)
        if key:
            self._expanded[key] = False
            self._save_state()

    def _on_row_activated(self, view, path, _col):
        row = self.store[path]
        kind = row[C_KIND]
        if kind in (K_FOLDER, K_FAVDIR, K_CHILDDIR, K_OPENHDR):
            if view.row_expanded(path):
                view.collapse_row(path)
            else:
                view.expand_row(path, False)
        elif kind in (K_FAV, K_CHILD):
            self.open_uri(row[C_URI])
        elif kind == K_OPEN:
            tab = self._tab_for_row(row)
            if tab is not None:
                self.window.set_active_tab(tab)
                self._focus_document()

    def _tab_for_row(self, row):
        try:
            return self._open_tabs[int(row[C_PATH])]
        except (ValueError, IndexError):
            return None

    def _focus_document(self):
        view = self.window.get_active_view()
        if view is not None:
            view.grab_focus()

    def open_uri(self, uri):
        """Switch to the existing tab for this location, or load it into a new one."""
        location = Gio.File.new_for_uri(uri)
        tab = self.window.get_tab_from_location(location)
        if tab is not None:
            self.window.set_active_tab(tab)
        else:
            Gedit.commands_load_location(self.window, location, None, 0, 0)
        self._focus_document()

    # ------------------------------------------ target folder resolution

    def _selected(self):
        model, it = self.view.get_selection().get_selected()
        return it

    def _target_folder(self, it=None):
        """Resolve the destination for new entries: the selected folder, else
        the parent folder of the selected favorite, else the store root."""
        it = it if it is not None else self._selected()
        while it is not None:
            row = self.store[it]
            if row[C_KIND] == K_FOLDER:
                return row[C_PATH]
            if row[C_KIND] in (K_FAV, K_FAVDIR):
                return os.path.dirname(row[C_PATH])
            it = self.store.iter_parent(it)
        return self.root

    # ----------------------------------------------------------- actions

    def _error(self, text):
        dlg = Gtk.MessageDialog(transient_for=self.window, modal=True,
                                message_type=Gtk.MessageType.ERROR,
                                buttons=Gtk.ButtonsType.CLOSE, text=text)
        dlg.run()
        dlg.destroy()

    def add_uri(self, uri, folder=None, name=None, is_dir=False):
        folder = folder or self._target_folder()
        if storage.find_uri_in_folder(folder, uri) is not None:
            return
        try:
            storage.add_favorite(folder, uri, name, is_dir)
        except OSError as err:
            self._error("Could not add favorite: %s" % err)
            return
        self._expand_folder_key(folder)
        self.rebuild()

    def _expand_folder_key(self, folder):
        rel = os.path.relpath(folder, self.root)
        while rel and rel != ".":
            self._expanded["F:" + rel] = True
            rel = os.path.dirname(rel)
        self._save_state()

    def add_tab(self, tab, folder=None):
        uri = _doc_uri(tab.get_document()) if tab is not None else None
        if not uri:
            self._error("This document has not been saved yet, so it "
                        "cannot be added to the favorites.")
            return
        self.add_uri(uri, folder)

    def add_current_document(self, folder=None):
        tab = self.window.get_active_tab()
        if tab is None:
            return
        # toolbar button / accelerator must not create duplicates; an explicit
        # per-folder add from the context menu is allowed to
        if folder is None and self.tab_is_favorite(tab):
            return
        self.add_tab(tab, folder)

    def tab_is_favorite(self, tab):
        """Return the link-file paths whose target is this tab's location."""
        uri = _doc_uri(tab.get_document())
        found = []
        if not uri:
            return found

        def walk(parent):
            it = self.store.iter_children(parent)
            while it is not None:
                row = self.store[it]
                if row[C_KIND] == K_FAV and row[C_URI] == uri:
                    found.append(row[C_PATH])
                elif row[C_KIND] == K_FOLDER:
                    walk(it)
                it = self.store.iter_next(it)
        walk(None)
        return found

    def toggle_tab(self, tab):
        """Tab popup action: toggle the favorite state of the tab's location."""
        existing = self.tab_is_favorite(tab)
        if not existing:
            self.add_tab(tab, self.root)
            return
        for path in existing:
            try:
                storage.remove(path)
            except OSError as err:
                self._error("Could not remove: %s" % err)
        self.rebuild()

    def _ask(self, title, fields, ok_label="OK"):
        """Minimal modal form. fields = [(label, initial value, placeholder)]."""
        dlg = Gtk.Dialog(title=title, transient_for=self.window, modal=True)
        dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
        ok = dlg.add_button(ok_label, Gtk.ResponseType.OK)
        ok.get_style_context().add_class("suggested-action")
        dlg.set_default_response(Gtk.ResponseType.OK)
        dlg.set_default_size(460, -1)
        grid = Gtk.Grid(row_spacing=8, column_spacing=10, border_width=12)
        entries = []
        for i, (label, value, hint) in enumerate(fields):
            lab = Gtk.Label(label=label, xalign=0)
            ent = Gtk.Entry(text=value or "", hexpand=True,
                            activates_default=True)
            if hint:
                ent.set_placeholder_text(hint)
            grid.attach(lab, 0, i, 1, 1)
            grid.attach(ent, 1, i, 1, 1)
            entries.append(ent)
        dlg.get_content_area().add(grid)
        dlg.show_all()
        resp = dlg.run()
        values = [e.get_text().strip() for e in entries]
        dlg.destroy()
        return values if resp == Gtk.ResponseType.OK else None

    def add_location_dialog(self, folder=None):
        folder = folder or self._target_folder()
        res = self._ask("Add Favorite", [
            ("Path or URI", "", "sftp://server/etc/nginx/nginx.conf  or  server:/etc/"),
            ("Name", "", "empty = file name"),
        ], "Add")
        if not res:
            return
        text, name = res
        uri, is_dir = storage.parse_location(text)
        if not uri:
            self._error("Not a valid path or URI:\n%s" % text)
            return
        if is_dir:
            self.add_uri(uri, folder, name, True)
            return
        # stat the target asynchronously; if that fails, assume a regular file
        gfile = Gio.File.new_for_uri(uri)
        gfile.query_info_async(
            "standard::type", Gio.FileQueryInfoFlags.NONE, GLib.PRIORITY_DEFAULT,
            self._cancellable, self._on_type_known, (uri, folder, name, True))

    def _on_type_known(self, gfile, result, data):
        uri, folder, name, may_mount = data
        is_dir = False
        try:
            info = gfile.query_info_finish(result)
            is_dir = info.get_file_type() == Gio.FileType.DIRECTORY
        except GLib.Error as err:
            if may_mount and err.matches(Gio.io_error_quark(),
                                         Gio.IOErrorEnum.NOT_MOUNTED):
                op = Gtk.MountOperation.new(self.window)
                gfile.mount_enclosing_volume(
                    Gio.MountMountFlags.NONE, op, None,
                    self._on_type_mounted, (uri, folder, name))
                return
        self.add_uri(uri, folder, name, is_dir)

    def _on_type_mounted(self, gfile, result, data):
        uri, folder, name = data
        try:
            gfile.mount_enclosing_volume_finish(result)
        except GLib.Error:
            self.add_uri(uri, folder, name, False)
            return
        gfile.query_info_async(
            "standard::type", Gio.FileQueryInfoFlags.NONE, GLib.PRIORITY_DEFAULT,
            None, self._on_type_known, (uri, folder, name, False))

    def new_folder_dialog(self, parent=None):
        parent = parent or self._target_folder()
        res = self._ask("New Folder", [("Name", "", "")], "Create")
        if not res or not res[0]:
            return
        try:
            path = storage.add_folder(parent, res[0])
        except OSError as err:
            self._error("Could not create folder: %s" % err)
            return
        self._expand_folder_key(path)
        self.rebuild()

    def rename_dialog(self, path, current):
        res = self._ask("Rename", [("Name", current, "")], "Rename")
        if not res or not res[0] or res[0] == current:
            return
        old_rel = os.path.relpath(path, self.root)
        try:
            new_path = storage.rename(path, res[0])
        except OSError as err:
            self._error("Could not rename: %s" % err)
            return
        if os.path.isdir(new_path) and self._expanded.get("F:" + old_rel, True):
            self._expanded["F:" + os.path.relpath(new_path, self.root)] = True
        self.rebuild()

    def remove_item(self, path, label, is_folder):
        if is_folder and os.path.isdir(path) and os.listdir(path):
            dlg = Gtk.MessageDialog(
                transient_for=self.window, modal=True,
                message_type=Gtk.MessageType.QUESTION,
                buttons=Gtk.ButtonsType.NONE,
                text="Delete folder “%s” and all favorites in it?" % label)
            dlg.format_secondary_text(
                "Only the favorites are removed; the files they point to are not touched.")
            dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
            dlg.add_button("Delete", Gtk.ResponseType.OK)
            resp = dlg.run()
            dlg.destroy()
            if resp != Gtk.ResponseType.OK:
                return
        try:
            storage.remove(path)
        except OSError as err:
            self._error("Could not remove: %s" % err)
        self.rebuild()

    def move_item(self, path, dest):
        try:
            storage.move(path, dest)
        except (OSError, ValueError) as err:
            self._error("Could not move: %s" % err)
            return
        self._expand_folder_key(dest)
        self.rebuild()

    def open_root_in_files(self, path=None):
        uri = Gio.File.new_for_path(path or self.root).get_uri()
        try:
            Gtk.show_uri_on_window(self.window, uri, Gdk.CURRENT_TIME)
        except GLib.Error as err:
            self._error("Could not open the folder: %s" % err.message)

    # ------------------------------------------------------ context menu

    def _on_button_press(self, view, event):
        if event.type == Gdk.EventType.BUTTON_PRESS and event.button == 3:
            hit = view.get_path_at_pos(int(event.x), int(event.y))
            it = None
            if hit is not None:
                view.get_selection().select_path(hit[0])
                it = self.store.get_iter(hit[0])
            else:
                view.get_selection().unselect_all()
            self._popup(it, event)
            return True
        return False

    def _on_popup_menu_key(self, _view):
        self._popup(self._selected(), None)
        return True

    def _folder_submenu(self, callback, exclude=None):
        """Build a submenu listing every folder; invokes callback(path) on activate."""
        menu = Gtk.Menu()
        item = Gtk.MenuItem(label="(top level)")
        item.connect("activate", lambda *_: callback(self.root))
        menu.append(item)
        for rel, full in storage.all_folders(self.root):
            if exclude and (full == exclude or full.startswith(exclude + os.sep)):
                continue
            item = Gtk.MenuItem(label=rel, use_underline=False)
            item.connect("activate", lambda _w, p=full: callback(p))
            menu.append(item)
        return menu

    def _popup(self, it, event):
        menu = Gtk.Menu()

        def add(label, cb, sensitive=True):
            item = Gtk.MenuItem(label=label, use_underline=False)
            item.connect("activate", lambda *_: cb())
            item.set_sensitive(sensitive)
            menu.append(item)
            return item

        def sep():
            menu.append(Gtk.SeparatorMenuItem())

        kind = self.store[it][C_KIND] if it is not None else None
        row = self.store[it] if it is not None else None

        if kind in (K_FAV, K_FAVDIR, K_FOLDER):
            path, label, uri = row[C_PATH], row[C_LABEL], row[C_URI]
            if kind == K_FAV:
                add("Open", lambda: self.open_uri(uri))
            if kind == K_FAVDIR:
                ref = Gtk.TreeRowReference.new(self.store, self.store.get_path(it))
                add("Reload Contents", lambda: ref.valid() and self.reload_listing(
                    self.store.get_iter(ref.get_path())))
            if kind == K_FOLDER:
                add("Add Current Document Here",
                    lambda: self.add_current_document(path))
                add("Add Path or URI Here…",
                    lambda: self.add_location_dialog(path))
                add("New Folder Here…", lambda: self.new_folder_dialog(path))
            sep()
            add("Rename…", lambda: self.rename_dialog(path, label))
            mv = Gtk.MenuItem(label="Move to")
            mv.set_submenu(self._folder_submenu(
                lambda dest: self.move_item(path, dest),
                exclude=path if kind == K_FOLDER else None))
            menu.append(mv)
            add("Remove from Favorites" if kind != K_FOLDER else "Delete Folder",
                lambda: self.remove_item(path, label, kind == K_FOLDER))
            if kind != K_FOLDER:
                sep()
                add("Copy Location", lambda: Gtk.Clipboard.get(
                    Gdk.SELECTION_CLIPBOARD).set_text(_display(uri), -1))
        elif kind in (K_CHILD, K_CHILDDIR):
            uri, label = row[C_URI], row[C_LABEL]
            if kind == K_CHILD:
                add("Open", lambda: self.open_uri(uri))
            fav = Gtk.MenuItem(label="Add to Favorites")
            fav.set_submenu(self._folder_submenu(
                lambda dest: self.add_uri(uri, dest, None, kind == K_CHILDDIR)))
            menu.append(fav)
            add("Copy Location", lambda: Gtk.Clipboard.get(
                Gdk.SELECTION_CLIPBOARD).set_text(_display(uri), -1))
        elif kind == K_OPEN:
            tab = self._tab_for_row(row)
            uri = row[C_URI]
            fav = Gtk.MenuItem(label="Add to Favorites")
            if uri:
                fav.set_submenu(self._folder_submenu(
                    lambda dest: self.add_uri(uri, dest)))
            else:
                fav.set_sensitive(False)
            menu.append(fav)
            if tab is not None:
                add("Close Tab", lambda: self.window.close_tab(tab))
        else:
            add("Add Current Document", self.add_current_document)
            add("Add Path or URI…", lambda: self.add_location_dialog(self.root))
            add("New Folder…", lambda: self.new_folder_dialog(self.root))
            sep()
            add("Open Favorites Folder in File Manager", self.open_root_in_files)
            add("Refresh", self.rebuild)

        menu.attach_to_widget(self.view, None)
        menu.connect("selection-done", lambda m: m.destroy())
        menu.show_all()
        if event is not None:
            menu.popup_at_pointer(event)
        else:
            menu.popup_at_widget(self.view, Gdk.Gravity.CENTER,
                                 Gdk.Gravity.CENTER, None)


class FavoritesWindowActivatable(GObject.Object, Gedit.WindowActivatable):
    __gtype_name__ = "FavoritesWindowActivatable"

    window = GObject.Property(type=Gedit.Window)

    def __init__(self):
        GObject.Object.__init__(self)
        self._panel = None
        self._panel_item = None
        self._handlers = []
        self._tab_handlers = {}
        self._mnb = None
        self._mnb_handler = 0
        self._tab_menu_installed = False

    # ---------------------------------------------- activation lifecycle

    def do_activate(self):
        self._panel = FavoritesPanel(self.window)
        self._add_to_side_panel()

        action = Gio.SimpleAction.new(ACTION_NAME, None)
        action.connect("activate", lambda *_: self._panel.add_current_document())
        self.window.add_action(action)
        app = _app(self.window)
        if app is not None:
            app.set_accels_for_action("win." + ACTION_NAME, [ACCEL])

        for sig, cb in (("tab-added", self._on_tab_added),
                        ("tab-removed", self._on_tab_removed),
                        ("active-tab-changed", self._on_active_tab_changed)):
            self._handlers.append(self.window.connect(sig, cb))
        for doc in self.window.get_documents():
            tab = Gedit.Tab.get_from_document(doc)
            if tab is not None:
                self._watch_tab(tab)

        self._hook_tab_menu()

    def do_deactivate(self):
        for hid in self._handlers:
            self.window.disconnect(hid)
        self._handlers = []
        for tab, ids in list(self._tab_handlers.items()):
            for obj, hid in ids:
                try:
                    obj.disconnect(hid)
                except Exception:
                    pass
        self._tab_handlers = {}
        if self._mnb is not None and self._mnb_handler:
            self._mnb.disconnect(self._mnb_handler)
        if self._tab_menu_installed:
            _tab_menu_uninstall(_app(self.window))
            self._tab_menu_installed = False
        self._mnb = None
        self._mnb_handler = 0

        self.window.remove_action(ACTION_NAME)
        app = _app(self.window)
        if app is not None:
            app.set_accels_for_action("win." + ACTION_NAME, [])

        self._remove_from_side_panel()
        if self._panel is not None:
            self._panel.destroy_panel()
            self._panel = None

    def do_update_state(self):
        pass

    # ------------------------------------------- side panel registration

    def _add_to_side_panel(self):
        side = self.window.get_side_panel()
        is_tepl = Tepl is not None and hasattr(Tepl, "Panel") \
            and isinstance(side, Tepl.Panel)
        # NB: call Tepl.Panel.add unbound. In gedit 45/46 the side panel is
        # also a Gtk.Container, so side.add() would resolve to the GTK method
        # via the MRO instead of the interface method.
        if is_tepl and hasattr(Tepl.PanelItem, "new"):
            # gedit 47/48+: wrap the widget in a Tepl.PanelItem first
            self._panel_item = Tepl.PanelItem.new(
                self._panel, PANEL_NAME, PANEL_TITLE, None, 1)
            Tepl.Panel.add(side, self._panel_item)
            return
        if is_tepl:
            # gedit 45/46: add(widget, name, title, icon_name) -> item
            self._panel_item = Tepl.Panel.add(
                side, self._panel, PANEL_NAME, PANEL_TITLE, None)
            return
        # legacy: the side panel is a plain Gtk.Stack
        if isinstance(side, Gtk.Stack):
            side.add_titled(self._panel, PANEL_NAME, PANEL_TITLE)

    def _remove_from_side_panel(self):
        side = self.window.get_side_panel()
        if self._panel_item is not None:
            Tepl.Panel.remove(side, self._panel_item)
            self._panel_item = None
        elif self._panel is not None:
            parent = self._panel.get_parent()
            if parent is not None:
                parent.remove(self._panel)

    # ------------------------------------------------------ tab tracking

    def _watch_tab(self, tab):
        if tab in self._tab_handlers:
            return
        ids = [(tab, tab.connect("notify::name", self._on_tab_changed)),
               (tab, tab.connect("notify::state", self._on_tab_changed))]
        self._tab_handlers[tab] = ids

    def _on_tab_added(self, _window, tab):
        self._watch_tab(tab)
        self._panel.schedule_refresh()

    def _on_tab_removed(self, _window, tab):
        for obj, hid in self._tab_handlers.pop(tab, []):
            try:
                obj.disconnect(hid)
            except Exception:
                pass
        self._panel.schedule_refresh()

    def _on_active_tab_changed(self, *_args):
        self._panel.schedule_refresh()

    def _on_tab_changed(self, *_args):
        if self._panel is not None:
            self._panel.schedule_refresh()

    # -------------------------------------- notebook tab popup menu hook
    #
    # gedit exposes no extension point for the tab popup menu. Workaround:
    # inject an item into the application-wide GMenuModel ("notebook-menu")
    # and add the matching GAction to the popup's private action group once
    # gedit has instantiated the menu (show-popup-menu, connect_after).

    def _find_by_type(self, widget, type_name):
        if GObject.type_name(widget.__gtype__) == type_name:
            return widget
        if isinstance(widget, Gtk.Container):
            for child in widget.get_children():
                found = self._find_by_type(child, type_name)
                if found is not None:
                    return found
        return None

    def _hook_tab_menu(self):
        try:
            self._mnb = self._find_by_type(self.window, "GeditMultiNotebook")
            if self._mnb is not None:
                self._mnb_handler = self._mnb.connect_after(
                    "show-popup-menu", self._on_show_tab_menu)
                _tab_menu_install(_app(self.window))
                self._tab_menu_installed = True
        except Exception as err:   # this hook must never take gedit down
            print("favorites: tab popup menu unavailable:", err)
            self._mnb = None

    def _on_show_tab_menu(self, _mnb, _event, tab):
        """gedit just popped up the tab menu: locate the GeditNotebookPopupMenu
        toplevel and register our action in its "popup" action group, which
        makes the injected menu item sensitive."""
        try:
            if self._panel is None:
                return
            panel = self._panel
            for top in Gtk.Window.list_toplevels():
                child = top.get_child() if isinstance(top, Gtk.Bin) else None
                if child is None:
                    continue
                if GObject.type_name(child.__gtype__) != "GeditNotebookPopupMenu":
                    continue
                group = child.get_action_group("popup")
                if group is None or group.has_action(TAB_ACTION):
                    continue
                action = Gio.SimpleAction.new(TAB_ACTION, None)
                action.set_enabled(_doc_uri(tab.get_document()) is not None)
                action.connect("activate",
                               lambda *_a, t=tab: panel.toggle_tab(t))
                group.add_action(action)
        except Exception as err:
            print("favorites: could not extend tab popup menu:", err)


# The tab popup's menu model is application-global. Inject the item once and
# refcount it, so it is removed when the last plugin instance deactivates.
_tab_menu_users = 0


def _tab_menu_find(menu):
    for i in range(menu.get_n_items()):
        section = menu.get_item_link(i, Gio.MENU_LINK_SECTION)
        if section is None:
            continue
        for j in range(section.get_n_items()):
            val = section.get_item_attribute_value(j, Gio.MENU_ATTRIBUTE_ACTION, None)
            if val is not None and val.get_string() == TAB_ACTION:
                return i
    return -1


def _tab_menu_install(app):
    global _tab_menu_users
    _tab_menu_users += 1
    try:
        menu = app.get_menu_by_id("notebook-menu") if app is not None else None
        if menu is None or _tab_menu_find(menu) >= 0:
            return
        section = Gio.Menu()
        section.append(TAB_LABEL, TAB_ACTION)
        # insert before the last section (Close)
        menu.insert_section(max(menu.get_n_items() - 1, 0), None, section)
    except Exception as err:
        print("favorites: tab popup menu unavailable:", err)


def _tab_menu_uninstall(app):
    global _tab_menu_users
    _tab_menu_users = max(_tab_menu_users - 1, 0)
    if _tab_menu_users > 0:
        return
    try:
        menu = app.get_menu_by_id("notebook-menu") if app is not None else None
        if menu is None:
            return
        pos = _tab_menu_find(menu)
        if pos >= 0:
            menu.remove(pos)
    except Exception as err:
        print("favorites: could not clean up tab popup menu:", err)
