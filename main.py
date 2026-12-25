#!/usr/bin/env python3
import sys
import os
import csv
import json
import time
import shutil
import base64
import mimetypes
import threading
import http.client
import urllib.request
from html.parser import HTMLParser
from urllib.parse import urlparse, unquote

import gi

# These must be called BEFORE importing Gtk, Adw, etc.
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
gi.require_version('GdkPixbuf', '2.0')
from gi.repository import Gtk, Adw, Gio, Gdk, GObject, GLib, GdkPixbuf

VERSION = "1.1"
URI_PREFIXES = ("http://", "https://", "file://", "data:image/")
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".bmp", ".avif", ".ico", ".tif", ".tiff")
FILE_TYPES = ("application/vnd.portal.filetransfer", "application/vnd.portal.files", "text/uri-list")
TEXT_TYPES = ("text/html", "text/plain;charset=utf-8", "text/plain")
LEFTOVER_AGE = 7 * 24 * 60 * 60


def split_drop(text):
    """Split dropped text into URIs/paths, or keep it whole if it is ordinary text."""
    text = text.replace('\x00', '').strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if all(l.startswith(URI_PREFIXES) or (l.startswith("/") and os.path.exists(l)) for l in lines):
        return lines
    return [text]


def image_src(data):
    """Address of a dragged picture, or None if the markup is anything but one image.

    Browsers offer the link instead of the picture when an image is also a link;
    only the markup still has the image address.
    """
    # Chromium sends UTF-16 with a byte order mark on X11, UTF-8 on Wayland.
    encoding = "utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8"
    srcs, text = [], []
    parser = HTMLParser()
    parser.handle_starttag = lambda tag, attrs: tag == "img" and srcs.append(dict(attrs).get("src") or "")
    parser.handle_data = text.append
    parser.feed(data.decode(encoding, "replace"))
    parser.close()
    if len(srcs) == 1 and not "".join(text).strip() and srcs[0].startswith(("http://", "https://", "data:image/")):
        return srcs[0]
    return None


def image_ext(content_type):
    # strict=False: Python 3.12 lists .webp only among the non-standard types.
    return (mimetypes.guess_extension(content_type, strict=False)
            or "." + content_type.partition("/")[2].partition("+")[0])


def name_from_url(url, content_type):
    """Safe local file name for a downloaded image."""
    # Unquote before basename: "..%2F..%2Fx.png" must not escape the target folder.
    base, ext = os.path.splitext(os.path.basename(unquote(urlparse(url).path)).replace('\x00', ''))
    if ext.lower() not in IMAGE_EXTS:
        base, ext = base + ext, image_ext(content_type)
    return (base.strip(". ")[:60] or "downloaded_image") + ext


# --- DATA MODEL ---
class FileItem(GObject.Object):
    __gtype_name__ = 'FileItem'
    pinned = GObject.Property(type=bool, default=False)

    def __init__(self, path, pinned=False):
        super().__init__()
        self.path = os.path.abspath(path)
        self.filename = os.path.basename(path)
        self.pinned = pinned
        self.thumbnail = None
        self.is_image = False

        try:
            f = Gio.File.new_for_path(self.path)
            info = f.query_info(Gio.FILE_ATTRIBUTE_STANDARD_CONTENT_TYPE, Gio.FileQueryInfoFlags.NONE, None)
            content_type = info.get_content_type()
            self.gicon = Gio.content_type_get_icon(content_type)
            self.is_image = content_type.startswith("image/")
        except GLib.Error:
            self.gicon = Gio.ThemedIcon.new("text-x-generic")

# --- MAIN WINDOW ---
class DropShelfWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="DropShelf")
        self.set_default_size(350, 400)
        self.app = app 
        
        self.ctrl_pressed = False
        self.locked = False
        self.search_query = ""
        self.icon_size = 56
        
        # LOGIC FLAGS
        self.is_dragging = False   
        self.is_self_drop = False  
        self.drag_cancelled = False
        self.drag_items = []
        
        # KEYBOARD
        key_controller = Gtk.EventControllerKey()
        key_controller.connect("key-pressed", self.on_key_pressed)
        key_controller.connect("key-released", self.on_key_released)
        self.add_controller(key_controller)
        
        self.connect("close-request", self.on_close_request)
        self.connect("notify::is-active", self.on_active_changed)
        
        # STORAGE
        # In a snap, use the folder shared by all revisions: the per-revision one
        # is deleted a few updates later, and saved items would go with it.
        base_dir = os.environ.get("SNAP_USER_COMMON") or GLib.get_user_data_dir()
        self.data_dir = os.path.join(base_dir, "dropshelf")
        self.state_file = os.path.join(self.data_dir, "state.json")
        self.cache_dir = os.path.join(self.data_dir, "files")
        os.makedirs(self.cache_dir, exist_ok=True)
        
        self.settings = {
            "download_images": True,
            "csv_mode": False,
            "opacity": 1.0
        }
        # LAYOUT
        self.toolbar_view = Adw.ToolbarView()
        self.set_content(self.toolbar_view)
        self.header_bar = Adw.HeaderBar()
        self.toolbar_view.add_top_bar(self.header_bar)
        
        # LEFT CONTROLS
        self.menu_btn = Gtk.MenuButton(icon_name="open-menu-symbolic")
        self.menu_btn.add_css_class("flat")
        self.menu_btn.set_tooltip_text("Main Menu")
        self.header_bar.pack_start(self.menu_btn) 
        self.setup_menu_popover()
        self.btn_search = Gtk.ToggleButton(icon_name="system-search-symbolic")
        self.btn_search.set_tooltip_text("Toggle Search (Ctrl+F)")
        self.btn_search.add_css_class("flat")
        self.btn_search.connect("toggled", self.on_search_toggled)
        self.header_bar.pack_start(self.btn_search)
        # SEARCH BAR
        self.search_bar = Gtk.SearchBar()
        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text("Type to filter...")
        self.search_entry.connect("search-changed", self.on_search_changed)
        self.search_bar.set_child(self.search_entry)
        self.search_bar.connect_entry(self.search_entry)
        # Two-way, so closing the bar with Esc also releases the button.
        self.btn_search.bind_property("active", self.search_bar, "search-mode-enabled",
                                      GObject.BindingFlags.BIDIRECTIONAL)
        self.toolbar_view.add_top_bar(self.search_bar)
        self.scrolled_window = Gtk.ScrolledWindow()
        
        self.status_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self.status_bar.add_css_class("toolbar")
        self.status_label = Gtk.Label(label="Batch Mode (Drag All)")
        self.status_label.set_hexpand(True)
        self.status_label.set_margin_top(8)
        self.status_label.set_margin_bottom(8)
        self.status_bar.append(self.status_label)
        self.toolbar_view.add_bottom_bar(self.status_bar)
        self.store = Gio.ListStore(item_type=FileItem)
        self.filter = Gtk.CustomFilter.new(match_func=self.filter_func)
        self.filter_model = Gtk.FilterListModel(model=self.store, filter=self.filter)
        self.selection_model = Gtk.SingleSelection(model=self.filter_model)
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self.on_factory_setup)
        factory.connect("bind", self.on_factory_bind)
        factory.connect("unbind", self.on_factory_unbind)
        self.list_view = Gtk.ListView(model=self.selection_model, factory=factory)
        self.list_view.connect("activate", self.on_list_item_activated) 
        self.scrolled_window.set_child(self.list_view)

        self.empty_page = Adw.StatusPage()
        self.empty_page.add_css_class("compact")
        self.content_stack = Gtk.Stack()
        self.content_stack.add_child(self.empty_page)
        self.content_stack.add_child(self.scrolled_window)
        self.toolbar_view.set_content(self.content_stack)
        self.filter_model.connect("items-changed", lambda *_: self.update_empty_state())
        self.update_empty_state()
        self.setup_universal_drop_target()
        self.load_state()

    def update_empty_state(self):
        if self.filter_model.get_n_items():
            self.content_stack.set_visible_child(self.scrolled_window)
            return
        searching = self.store.get_n_items() > 0
        self.empty_page.set_icon_name("system-search-symbolic" if searching else "folder-download-symbolic")
        self.empty_page.set_title("No Results" if searching else "Drop Files Here")
        self.empty_page.set_description(
            "Try a different search" if searching else "Files, folders, images and text")
        self.content_stack.set_visible_child(self.empty_page)

    # --- SEARCH ---
    def on_search_toggled(self, btn):
        if btn.get_active():
            self.search_entry.grab_focus()
    def on_search_changed(self, entry):
        self.search_query = entry.get_text().lower()
        self.filter.changed(Gtk.FilterChange.DIFFERENT)
    def filter_func(self, item, user_data=None):
        if not self.search_query:
            return True
        return self.search_query in item.filename.lower()
    # --- FACTORY & UI LOGIC ---
    def on_factory_setup(self, factory, list_item):
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(12)
        box.set_margin_end(12)
        
        icon_wrapper = Gtk.Box()
        icon_wrapper.set_size_request(self.icon_size, self.icon_size) 
        
        img_display = Gtk.Image()
        img_display.set_halign(Gtk.Align.FILL)
        img_display.set_valign(Gtk.Align.FILL)
        img_display.set_pixel_size(self.icon_size)
        
        icon_wrapper.append(img_display)
        
        label = Gtk.Label()
        label.set_halign(Gtk.Align.START)
        label.set_hexpand(True)
        label.set_ellipsize(3)
        view_btn = Gtk.Button(icon_name="view-reveal-symbolic")
        view_btn.add_css_class("flat")
        view_btn.set_tooltip_text("Preview File")
        view_btn.set_visible(False) 
        view_btn.connect("clicked", self.on_view_clicked, list_item)
        pin_btn = Gtk.Button(icon_name="view-pin-symbolic")
        pin_btn.add_css_class("flat")
        pin_btn.set_tooltip_text("Pin Item (Ctrl+Shift+P)")
        pin_btn.set_visible(False) 
        pin_btn.connect("clicked", lambda _btn: self.toggle_pin(list_item.get_item()))
        
        del_btn = Gtk.Button(icon_name="user-trash-symbolic")
        del_btn.add_css_class("flat")
        del_btn.set_tooltip_text("Remove from Shelf")
        del_btn.connect("clicked", self.on_delete_clicked, list_item)
        box.append(icon_wrapper)
        box.append(label)
        box.append(view_btn) 
        box.append(pin_btn)
        box.append(del_btn)
        
        list_item.set_child(box)
        
        hover_ctrl = Gtk.EventControllerMotion()
        hover_ctrl.connect("enter", self.on_row_enter, list_item)
        hover_ctrl.connect("leave", self.on_row_leave, list_item)
        box.add_controller(hover_ctrl)
        drag_source = Gtk.DragSource()
        drag_source.set_actions(Gdk.DragAction.COPY)
        drag_source.connect("prepare", self.on_drag_prepare, list_item)
        drag_source.connect("drag-cancel", self.on_drag_cancel)
        drag_source.connect("drag-end", self.on_drag_end)
        box.add_controller(drag_source)
        list_item.widgets = (img_display, icon_wrapper, label, view_btn, pin_btn)
        list_item.hover_ctrl = hover_ctrl

    def on_factory_bind(self, factory, list_item):
        img_display, icon_wrapper, label, view_btn, pin_btn = list_item.widgets
        item = list_item.get_item()
        
        label.set_label(item.filename)
        
        list_item.pin_handler = item.connect("notify::pinned", self.update_pin_button, list_item)
        self.update_pin_button(item, None, list_item)
        # --- IMAGE THUMBNAIL LOGIC ---
        if item.is_image and item.thumbnail is None:
            item.thumbnail = self.load_thumbnail(item.path)
        if item.thumbnail:
            img_display.set_from_paintable(item.thumbnail)
            icon_wrapper.add_css_class("rounded-image")
            icon_wrapper.set_overflow(Gtk.Overflow.HIDDEN)
        else:
            img_display.set_from_gicon(item.gicon)
            icon_wrapper.remove_css_class("rounded-image")
            icon_wrapper.set_overflow(Gtk.Overflow.VISIBLE)

    def on_factory_unbind(self, factory, list_item):
        list_item.get_item().disconnect(list_item.pin_handler)

    def update_pin_button(self, item, _pspec, list_item):
        pin_btn = list_item.widgets[-1]
        if item.pinned:
            pin_btn.add_css_class("red-icon")
        else:
            pin_btn.remove_css_class("red-icon")
        pin_btn.set_visible(item.pinned or list_item.hover_ctrl.props.contains_pointer)

    def load_thumbnail(self, path):
        """Square, centre-cropped texture, or None if the image cannot be read."""
        # ponytail: decodes on the UI thread; move to a worker if big PNGs stutter
        size = self.icon_size * self.get_scale_factor()
        try:
            _fmt, w, h = GdkPixbuf.Pixbuf.get_file_info(path)
            scale = max(size / w, size / h)
            pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(
                path, max(size, round(w * scale)), max(size, round(h * scale)), False)
            pb = pb.apply_embedded_orientation() or pb
            x, y = (pb.get_width() - size) // 2, (pb.get_height() - size) // 2
            return Gdk.Texture.new_for_pixbuf(pb.new_subpixbuf(x, y, size, size))
        except (GLib.Error, TypeError, ZeroDivisionError):
            return None

    def on_row_enter(self, controller, x, y, list_item):
        if self.locked:
            return
        img, wrapper, lbl, view_btn, pin_btn = list_item.widgets
        view_btn.set_visible(True)
        pin_btn.set_visible(True)
    def on_row_leave(self, controller, list_item):
        item = list_item.get_item()
        img, wrapper, lbl, view_btn, pin_btn = list_item.widgets
        view_btn.set_visible(False)
        if item and not item.pinned:
            pin_btn.set_visible(False)
    def on_view_clicked(self, btn, list_item):
        self.preview_selected_item_obj(list_item.get_item())
    # --- DRAG LOGIC ---
    def on_drag_prepare(self, source, x, y, list_item):
        # Ask the event, not self.ctrl_pressed: the window may not have keyboard focus.
        if source.get_current_event_state() & Gdk.ModifierType.CONTROL_MASK:
            items = [list_item.get_item()]
        else:
            items = list(self.filter_model)
        items = [i for i in items if os.path.exists(i.path)]
        if not items:
            self.show_temp_status("File no longer exists")
            return None

        self.drag_items = items
        self.is_dragging = True
        self.is_self_drop = False
        self.drag_cancelled = False

        gfiles = [Gio.File.new_for_path(i.path) for i in items]
        if "SNAP" in os.environ:
            # GTK sends a FileList through the FileTransfer portal, which rejects
            # files from snaps ("Can't export file"), so the drop would do nothing.
            uris = "".join(f.get_uri() + "\r\n" for f in gfiles)
            content = Gdk.ContentProvider.new_for_bytes("text/uri-list", GLib.Bytes.new(uris.encode()))
        else:
            content = Gdk.ContentProvider.new_for_value(Gdk.FileList.new_from_list(gfiles))
        # A single text file can also be dropped into a text field as its contents.
        if len(items) == 1 and items[0].filename.endswith(('.txt', '.py', '.md', '.csv', '.json')):
            try:
                with open(items[0].path, encoding='utf-8') as f:
                    text = f.read(1024 * 1024)
                content = Gdk.ContentProvider.new_union(
                    [content, Gdk.ContentProvider.new_for_value(text)])
            except (OSError, UnicodeDecodeError):
                pass
        return content

    def on_drag_cancel(self, source, drag, reason):
        self.drag_cancelled = True
        return False

    def on_drag_end(self, source, drag, delete_data):
        self.is_dragging = False
        # Key releases during a drag never reach us.
        self.ctrl_pressed = False
        self.update_status_ui()
        if self.is_self_drop or self.drag_cancelled or self.locked:
            return
        for item in self.drag_items:
            if not item.pinned:
                self.remove_item_from_store(item)
                if item.path.startswith(self.cache_dir + os.sep):
                    # Start the clock for remove_leftovers().
                    try:
                        os.utime(item.path)
                    except OSError:
                        pass
        self.save_state()

    def remove_item_from_store(self, item):
        for i in range(self.store.get_n_items()):
            if self.store.get_item(i) == item:
                self.store.remove(i)
                break
    # --- CORE ---
    def get_selected_item(self):
        return self.selection_model.get_selected_item()
    
    def toggle_pin(self, item):
        item.pinned = not item.pinned
        self.save_state()

    def remove_item_by_index(self, index):
        if self.locked:
            return
        item = self.filter_model.get_item(index)
        if not item:
            return
        if item.path.startswith(self.cache_dir + os.sep):
            try:
                os.remove(item.path)
            except OSError:
                pass
        self.remove_item_from_store(item)
        self.save_state()
        
    def on_delete_clicked(self, btn, list_item):
        if self.locked:
            return
        pos = list_item.get_position()
        if pos != Gtk.INVALID_LIST_POSITION:
            self.remove_item_by_index(pos)
        
    def setup_universal_drop_target(self):
        # Async, because the markup has to be read before deciding what was dropped.
        formats = Gdk.ContentFormats.new(FILE_TYPES + TEXT_TYPES)
        target = Gtk.DropTargetAsync.new(formats, Gdk.DragAction.COPY)
        target.connect("drop", self.on_drop)
        self.toolbar_view.add_controller(target)

    def on_drop(self, target, drop, x, y):
        if self.locked:
            drop.finish(0)
            return True
        if self.is_dragging:
            self.is_self_drop = True
            drop.finish(Gdk.DragAction.COPY)
        elif self.settings["download_images"] and drop.get_formats().contain_mime_type("text/html"):
            drop.read_async(["text/html"], GLib.PRIORITY_DEFAULT, None, self.on_html_stream)
        else:
            self.read_drop_value(drop)
        return True

    def on_html_stream(self, drop, result):
        def on_html(out, result):
            try:
                out.splice_finish(result)
                src = image_src(out.steal_as_bytes().get_data())
            except GLib.Error:
                src = None
            if src:
                self.finish_drop(drop, [src])
            else:
                self.read_drop_value(drop)

        try:
            stream, _mime = drop.read_finish(result)
        except GLib.Error:
            self.read_drop_value(drop)
            return
        flags = Gio.OutputStreamSpliceFlags.CLOSE_SOURCE | Gio.OutputStreamSpliceFlags.CLOSE_TARGET
        Gio.MemoryOutputStream.new_resizable().splice_async(
            stream, flags, GLib.PRIORITY_DEFAULT, None, on_html)

    def read_drop_value(self, drop):
        def on_value(drop, result):
            try:
                value = drop.read_value_finish(result)
            except GLib.Error as e:
                print(f"Could not read drop: {e.message}", file=sys.stderr)
                self.show_temp_status("Could not read what was dropped")
                drop.finish(0)
                return
            if isinstance(value, Gdk.FileList):
                self.finish_drop(drop, [f.get_path() or f.get_uri() for f in value.get_files()])
            else:
                self.finish_drop(drop, split_drop(value or ""))

        has_files = any(drop.get_formats().contain_mime_type(t) for t in FILE_TYPES)
        drop.read_value_async(Gdk.FileList if has_files else str, GLib.PRIORITY_DEFAULT, None, on_value)

    def finish_drop(self, drop, uris):
        for uri in uris:
            self.add_dropped(uri)
        self.save_state()
        drop.finish(Gdk.DragAction.COPY if uris else 0)

    def add_dropped(self, uri):
        if uri.startswith("data:image/"):
            if self.settings["download_images"]:
                self.save_base64_image(uri)
        elif uri.startswith(("http://", "https://")):
            if self.settings["download_images"]:
                self.download_image(uri)
            else:
                self.add_text(uri, "saved_link.txt")
        else:
            path = Gio.File.new_for_uri(uri).get_path() if uri.startswith("file://") else uri
            if path and path.startswith("/") and os.path.exists(path):
                self.add_file_path_to_store(path)
            else:
                self.add_text(uri, "dragged_text.txt")

    def add_text(self, text, default_name):
        if self.settings["csv_mode"]:
            self.append_to_csv(text)
        else:
            self.save_file(text.encode('utf-8'), default_name)

    def append_to_csv(self, text):
        csv_path = os.path.join(self.cache_dir, "collected.csv")
        # Start a new file once the previous collection has left the shelf.
        on_shelf = any(i.path == csv_path for i in self.store)
        try:
            with open(csv_path, "a" if on_shelf else "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow([" ".join(text.split())])
        except OSError as e:
            self.show_temp_status(f"Could not save: {e.strerror}")
            return
        self.add_file_path_to_store(csv_path)
        self.show_temp_status("Added to CSV")

    def save_file(self, data, filename):
        """Write bytes to a new file in our own folder and put it on the shelf."""
        path = self.get_unique_path(filename)
        try:
            with open(path, "wb") as f:
                f.write(data)
        except OSError as e:
            self.show_temp_status(f"Could not save: {e.strerror}")
            return
        self.add_file_path_to_store(path)
        self.save_state()

    def add_file_path_to_store(self, path):
        if not any(i.path == path for i in self.store):
            self.store.append(FileItem(path))

    def save_base64_image(self, uri):
        header, _, encoded = uri.partition(",")
        ext = image_ext(header[len("data:"):].split(";")[0])
        try:
            self.save_file(base64.b64decode(encoded), "dropped_image" + ext)
        except ValueError:
            self.show_temp_status("Could not read image")

    def download_image(self, url):
        """Save the image behind a link; anything that is not an image is kept as a link."""
        self.status_label.set_label("Downloading...")

        def worker():
            data = name = None
            msg = "Link saved"
            try:
                req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
                with urllib.request.urlopen(req, timeout=30) as r:
                    content_type = r.headers.get_content_type()
                    if content_type.startswith("image/"):
                        data, name = r.read(), name_from_url(url, content_type)
            except (OSError, ValueError, http.client.HTTPException) as e:
                print(f"Download failed: {url}: {e}", file=sys.stderr)
                msg = "Download failed, link saved"
            GLib.idle_add(finish, data, name, msg)

        def finish(data, name, msg):
            if data:
                self.save_file(data, name)
                self.show_temp_status("Downloaded!")
            else:
                self.add_text(url, "saved_link.txt")
                self.save_state()
                self.show_temp_status(msg)

        threading.Thread(target=worker, daemon=True).start()

    def get_unique_path(self, filename):
        save_path = os.path.join(self.cache_dir, filename)
        base, ext = os.path.splitext(save_path)
        c = 1
        while os.path.exists(save_path):
            save_path = f"{base}_{c}{ext}"
            c += 1
        return save_path
    def show_temp_status(self, msg):
        self.status_label.set_label(msg)
        GLib.timeout_add(2000, lambda: self.update_status_ui() or False)
    def toggle_lock_mode(self):
        self.locked = not self.locked
        self.update_status_ui()
    def on_key_pressed(self, controller, keyval, keycode, state):
        if keyval == Gdk.KEY_q and (state & Gdk.ModifierType.CONTROL_MASK):
            self.app.quit()
            return True
        if keyval == Gdk.KEY_d and (state & Gdk.ModifierType.CONTROL_MASK):
            self.toggle_lock_mode()
            return True
        if keyval == Gdk.KEY_p and (state & Gdk.ModifierType.CONTROL_MASK):
            self.preview_selected()
            return True
        if keyval == Gdk.KEY_P and (state & Gdk.ModifierType.CONTROL_MASK) and (state & Gdk.ModifierType.SHIFT_MASK):
            item = self.get_selected_item()
            if item and not self.locked:
                self.toggle_pin(item)
            return True
        if keyval == Gdk.KEY_question and (state & Gdk.ModifierType.CONTROL_MASK):
            self.show_shortcuts_window()
            return True
        if keyval == Gdk.KEY_f and (state & Gdk.ModifierType.CONTROL_MASK):
            is_active = self.btn_search.get_active()
            self.btn_search.set_active(not is_active)
            return True
        
        is_del = (keyval == Gdk.KEY_Delete)
        is_back = (keyval == Gdk.KEY_BackSpace)
        if is_back or (is_del and not (state & Gdk.ModifierType.SHIFT_MASK)):
            sel_pos = self.selection_model.get_selected()
            if sel_pos != Gtk.INVALID_LIST_POSITION:
                self.remove_item_by_index(sel_pos)
            return True
        if is_del and (state & Gdk.ModifierType.SHIFT_MASK):
            if not self.locked:
                n = self.filter_model.get_n_items()
                for i in range(n-1, -1, -1):
                    self.remove_item_by_index(i)
            return True
        if keyval in [Gdk.KEY_Control_L, Gdk.KEY_Control_R]:
            self.ctrl_pressed = True
            self.update_status_ui()
        return False
    def on_key_released(self, c, k, code, s):
        if k in [Gdk.KEY_Control_L, Gdk.KEY_Control_R]:
            self.ctrl_pressed = False
            self.update_status_ui()

    def on_active_changed(self, *_):
        # Ctrl may be released while another window has the focus.
        # During a drag the mode is fixed; on_drag_end resets it.
        if not self.is_active() and self.ctrl_pressed and not self.is_dragging:
            self.ctrl_pressed = False
            self.update_status_ui()

    def update_status_ui(self):
        if self.locked:
            self.status_label.set_label("Locked (Read-Only)")
            self.status_label.add_css_class("error")
        elif self.ctrl_pressed:
            self.status_label.set_label("Single Mode (Drag One)")
            self.status_label.add_css_class("error") 
        else:
            self.status_label.set_label("Batch Mode (Drag All)")
            self.status_label.remove_css_class("error")
    def preview_selected(self):
        item = self.get_selected_item()
        self.preview_selected_item_obj(item)
    def preview_selected_item_obj(self, item):
        if item:
            Gtk.FileLauncher.new(Gio.File.new_for_path(item.path)).launch(self, None, None)

    def on_list_item_activated(self, list_view, position):
        self.preview_selected()
        
    def on_close_request(self, win):
        self.set_visible(False)
        return True

    def setup_menu_popover(self):
        popover = Gtk.Popover()
        menu_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        menu_box.set_margin_top(12)
        menu_box.set_margin_bottom(12)
        menu_box.set_margin_start(12)
        menu_box.set_margin_end(12)
        popover.set_child(menu_box)
        lbl_opacity = Gtk.Label(label="Window Opacity")
        lbl_opacity.set_halign(Gtk.Align.START)
        menu_box.append(lbl_opacity)
        scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0.2, 1.0, 0.1)
        scale.set_value(self.settings.get("opacity", 1.0))
        scale.set_size_request(150, -1)
        scale.connect("value-changed", self.on_opacity_changed)
        menu_box.append(scale)
        self.opacity_scale = scale
        menu_box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        btn_prefs = Gtk.Button(label="Preferences")
        btn_prefs.add_css_class("flat")
        btn_prefs.set_halign(Gtk.Align.FILL)
        btn_prefs.connect("clicked", self.on_prefs_clicked)
        btn_prefs.connect("clicked", lambda x: popover.popdown()) 
        menu_box.append(btn_prefs)
        btn_shortcuts = Gtk.Button(label="Shortcuts")
        btn_shortcuts.add_css_class("flat")
        btn_shortcuts.set_halign(Gtk.Align.FILL)
        btn_shortcuts.connect("clicked", lambda x: self.show_shortcuts_window())
        btn_shortcuts.connect("clicked", lambda x: popover.popdown())
        menu_box.append(btn_shortcuts)
        
        btn_about = Gtk.Button(label="About DropShelf")
        btn_about.add_css_class("flat")
        btn_about.set_halign(Gtk.Align.FILL)
        btn_about.connect("clicked", self.show_about_window)
        btn_about.connect("clicked", lambda x: popover.popdown())
        menu_box.append(btn_about)
        menu_box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        btn_quit = Gtk.Button(label="Quit")
        btn_quit.add_css_class("destructive-action") 
        btn_quit.set_halign(Gtk.Align.FILL)
        btn_quit.connect("clicked", lambda x: self.app.quit())
        menu_box.append(btn_quit)
        self.menu_btn.set_popover(popover)
    def on_opacity_changed(self, scale):
        val = scale.get_value()
        self.set_opacity(val)
        self.settings["opacity"] = val
        self.save_state()
    def show_about_window(self, btn):
        about = Adw.AboutWindow(transient_for=self)
        about.set_application_name("DropShelf")
        about.set_application_icon("dropshelf")
        about.set_version(VERSION)
        about.set_developer_name("Chandrahas Maddineni")
        about.set_comments("A transient drag-and-drop shelf")
        about.set_website("https://github.com/MChandrahas/DropShelf")
        about.set_issue_url("https://github.com/MChandrahas/DropShelf/issues")
        about.set_license_type(Gtk.License.GPL_3_0)
        about.set_copyright("© 2025 Chandrahas Maddineni")
        about.present()
    def load_state(self):
        try:
            with open(self.state_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            print(f"Could not read {self.state_file}: {e}", file=sys.stderr)
            return
        for item_data in data.get("items", []):
            path = item_data.get('path')
            if path and os.path.exists(path):
                self.store.append(FileItem(path, item_data.get('pinned', False)))
        self.settings.update(data.get("settings", {}))
        self.opacity_scale.set_value(self.settings["opacity"])
        self.remove_leftovers()

    def remove_leftovers(self):
        """Delete our own copies a week after they were dragged off the shelf."""
        # Not at once: the app they were dropped on may have opened the copy itself.
        on_shelf = {item.path for item in self.store}
        for entry in os.scandir(self.cache_dir):
            try:
                if (entry.path not in on_shelf and entry.is_file()
                        and time.time() - entry.stat().st_mtime > LEFTOVER_AGE):
                    os.remove(entry.path)
            except OSError as e:
                print(f"Could not remove {entry.path}: {e}", file=sys.stderr)

    def save_state(self):
        items_data = [{"path": i.path, "filename": i.filename, "pinned": i.pinned} for i in self.store]
        tmp = self.state_file + ".tmp"
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump({"items": items_data, "settings": self.settings}, f, indent=2)
            os.replace(tmp, self.state_file)
        except OSError as e:
            print(f"Could not save {self.state_file}: {e}", file=sys.stderr)

    def on_prefs_clicked(self, btn):
        prefs_window = Adw.PreferencesWindow(transient_for=self)
        prefs_window.set_default_size(500, 400)
        
        page = Adw.PreferencesPage(title="General", icon_name="preferences-system-symbolic")
        prefs_window.add(page)
        grp = Adw.PreferencesGroup(title="Behavior")
        page.add(grp)
        
        row_csv = Adw.SwitchRow(title="<b>Collect text as CSV</b>")
        row_csv.set_subtitle("Append text to collected.csv instead of creating files")
        row_csv.set_active(self.settings.get("csv_mode", False))
        row_csv.connect("notify::active", lambda r,p: self.update_setting("csv_mode", r.get_active()))
        grp.add(row_csv)
        
        row_dl = Adw.SwitchRow(title="<b>Download images</b>")
        row_dl.set_subtitle("Save the image when an image link is dropped")
        row_dl.set_active(self.settings.get("download_images", True))
        row_dl.connect("notify::active", lambda r,p: self.update_setting("download_images", r.get_active()))
        grp.add(row_dl)
        
        grp_app = Adw.PreferencesGroup(title="Application")
        page.add(grp_app)
        
        row_shortcuts = Adw.ActionRow(title="<b>Keyboard Shortcuts</b>")
        row_shortcuts.set_subtitle("View hotkeys and commands")
        row_shortcuts.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        row_shortcuts.set_activatable(True)
        row_shortcuts.connect("activated", lambda row: self.show_shortcuts_window())
        grp_app.add(row_shortcuts)
        
        grp_data = Adw.PreferencesGroup(title="Data Management")
        page.add(grp_data)
        
        btn_clear = Gtk.Button(label="Clear")
        btn_clear.add_css_class("destructive-action")
        btn_clear.set_valign(Gtk.Align.CENTER)
        btn_clear.connect("clicked", self.clear_cache)
        
        row_clear = Adw.ActionRow(title="<b>Clear Shelf</b>")
        row_clear.set_subtitle("Deletes saved text and downloads. Your own files are not touched.")
        row_clear.add_suffix(btn_clear)
        grp_data.add(row_clear)
        
        prefs_window.present()
    def clear_cache(self, btn):
        self.store.remove_all()
        shutil.rmtree(self.cache_dir, ignore_errors=True)
        os.makedirs(self.cache_dir, exist_ok=True)
        self.save_state()
        btn.set_label("Cleared!")
        GLib.timeout_add(2000, lambda: btn.set_label("Clear") or False)


    def update_setting(self, key, val):
        self.settings[key] = val
        self.save_state()

    def show_shortcuts_window(self):
        ui_str = """
        <interface>
          <object class="GtkShortcutsWindow" id="shortcuts_win">
            <property name="modal">True</property>
            <child>
              <object class="GtkShortcutsSection">
                <property name="section-name">main</property>
                <property name="max-height">12</property>
                <child>
                  <object class="GtkShortcutsGroup">
                    <property name="title">General</property>
                    <child>
                      <object class="GtkShortcutsShortcut">
                        <property name="title">Show Shortcuts</property>
                        <property name="accelerator">&lt;Ctrl&gt;question</property> 
                      </object>
                    </child>
                    <child>
                      <object class="GtkShortcutsShortcut">
                        <property name="title">Toggle Search</property>
                        <property name="accelerator">&lt;Ctrl&gt;f</property>
                      </object>
                    </child>
                    <child>
                      <object class="GtkShortcutsShortcut">
                        <property name="title">Toggle Lock Mode</property>
                        <property name="accelerator">&lt;Ctrl&gt;d</property>
                      </object>
                    </child>
                    <child>
                      <object class="GtkShortcutsShortcut">
                        <property name="title">Preview File</property>
                        <property name="accelerator">&lt;Ctrl&gt;p</property>
                      </object>
                    </child>
                    <child>
                      <object class="GtkShortcutsShortcut">
                        <property name="title">Pin or Unpin File</property>
                        <property name="accelerator">&lt;Ctrl&gt;&lt;Shift&gt;p</property>
                      </object>
                    </child>
                    <child>
                      <object class="GtkShortcutsShortcut">
                        <property name="title">Quit</property>
                        <property name="accelerator">&lt;Ctrl&gt;q</property>
                      </object>
                    </child>
                  </object>
                </child>
                <child>
                  <object class="GtkShortcutsGroup">
                    <property name="title">Editing</property>
                    <child>
                      <object class="GtkShortcutsShortcut">
                        <property name="title">Delete Selected</property>
                        <property name="accelerator">BackSpace</property>
                      </object>
                    </child>
                    <child>
                      <object class="GtkShortcutsShortcut">
                        <property name="title">Clear All</property>
                        <property name="accelerator">&lt;Shift&gt;Delete</property>
                      </object>
                    </child>
                  </object>
                </child>
                 <child>
                  <object class="GtkShortcutsGroup">
                    <property name="title">Mouse Actions</property>
                    <child>
                      <object class="GtkShortcutsShortcut">
                        <property name="title">Drag Single File</property>
                        <property name="subtitle">Hold key + Drag file</property>
                        <property name="accelerator">&lt;Ctrl&gt;</property>
                      </object>
                    </child>
                  </object>
                </child>
              </object>
            </child>
          </object>
        </interface>
        """
        builder = Gtk.Builder()
        builder.add_from_string(ui_str)
        win = builder.get_object("shortcuts_win")
        win.set_transient_for(self)
        win.present()
        
class DropShelfApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id='com.dropshelf.app', flags=Gio.ApplicationFlags.FLAGS_NONE)
    
    def do_activate(self):
        # --- CUSTOM CSS ---
        css_provider = Gtk.CssProvider()
        css_provider.load_from_data(b"""
            .red-icon { color: #ed333b; }
            .rounded-image { border-radius: 8px; }
            toolbarview:drop(active) { outline: 3px solid @accent_color; outline-offset: -3px; }
        """)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), 
            css_provider, 
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
        # Lets the icon load when running from a source checkout too.
        Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(
            os.path.join(os.path.dirname(os.path.realpath(__file__)), "gui"))
        Gtk.Window.set_default_icon_name("dropshelf")
        # ------------------
        win = self.props.active_window
        if not win:
            win = DropShelfWindow(self)
            win.present()
        else:
            win.set_visible(True)
            win.present()

if __name__ == '__main__':
    app = DropShelfApp()
    app.run(sys.argv)
