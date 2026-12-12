#!/usr/bin/env python3
"""IDC TV Player: IPTV M3U player prototype and DLNA/audio controls."""

import gettext
import ctypes
import ctypes.util
import locale
import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
import re
import socket
import subprocess
import shutil
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from urllib.parse import urljoin
from xml.sax.saxutils import escape
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gst", "1.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gtk, GLib, Gst, Gio, Gdk, GdkPixbuf

try:
    import mpv
    from OpenGL import GL as _GL
    from OpenGL import platform as _GL_platform
except ImportError:
    mpv = None
    _GL = None
    _GL_platform = None

# WebKitGTK 6 provides an embedded browser for the Radarr application tab.
try:
    gi.require_version("WebKit", "6.0")
    from gi.repository import WebKit
except (ImportError, ValueError):
    WebKit = None

Gst.init(None)

def _prefer_stable_software_decoders():
    """Prefer FFmpeg software decoders over flaky hardware decoders on IPTV streams.

    This is a conservative default: software decoding avoids driver-specific
    corruption on some systems. Hardware acceleration can be reintroduced as
    an explicit option after it is tested on the target machine.
    """
    try:
        registry = Gst.Registry.get()
        for feature in registry.get_feature_list(Gst.ElementFactory):
            name = feature.get_name()
            if name.startswith("avdec_"):
                feature.set_rank(int(Gst.Rank.PRIMARY) + 100)
    except Exception as exc:
        print(f"[IDCTV-GSTREAMER] Could not adjust decoder priority: {exc}", flush=True)

_prefer_stable_software_decoders()

APP_ID = "com.bieskholodov.IdctvPley"
gettext.bindtextdomain("idctv-pley", "/usr/share/locale")
gettext.textdomain("idctv-pley")
_ = gettext.gettext
AVTRANSPORT = "urn:schemas-upnp-org:service:AVTransport:1"
RENDERING_CONTROL = "urn:schemas-upnp-org:service:RenderingControl:1"
SSDP_REQUEST = (
    "M-SEARCH * HTTP/1.1\r\n"
    "HOST: 239.255.255.250:1900\r\n"
    'MAN: "ssdp:discover"\r\n'
    "MX: 2\r\n"
    "ST: urn:schemas-upnp-org:device:MediaRenderer:1\r\n\r\n"
)


@dataclass
class Channel:
    name: str
    url: str
    group: str = "Без категории"
    logo: str = ""
    description: str = ""


def run_command(args, timeout=3):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
        return result.stdout.strip(), result.returncode
    except (OSError, subprocess.TimeoutExpired):
        return "", 127


def parse_m3u(text):
    channels = []
    name, group, logo, description = "", "Без категории", "", ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            name = line.rsplit(",", 1)[-1].strip() or "Канал без названия"
            match = re.search(r'group-title\s*=\s*["\']([^"\']*)["\']', line, re.I)
            group = match.group(1).strip() if match else "Без категории"
            match = re.search(r'tvg-logo\s*=\s*["\']([^"\']*)["\']', line, re.I)
            logo = match.group(1).strip() if match else ""
            match = re.search(r'(?:tvg-description|description)\s*=\s*["\']([^"\']*)["\']', line, re.I)
            description = match.group(1).strip() if match else ""
        elif not line.startswith("#") and (line.startswith("http://") or line.startswith("https://") or line.startswith("rtsp://")):
            channels.append(Channel(name or line, line, group, logo, description))
            name, group, logo, description = "", "Без категории", "", ""
    return channels


class EmbeddedMPVArea(Gtk.GLArea):
    """Render libmpv into GTK's OpenGL surface, keeping video inside the app window."""

    def __init__(self):
        super().__init__()
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_auto_render(False)
        self.set_required_version(3, 2)
        self.mpv = None
        self.render_context = None
        self._proc_callback = None
        self._epoxy = None
        self.connect("realize", self._on_realize)
        self.connect("unrealize", self._on_unrealize)
        self.connect("render", self._on_render)

        # Keep keyboard and mouse interaction available when the embedded
        # GL surface covers the normal Gtk.Picture widget.
        self.set_focusable(True)
        keys = Gtk.EventControllerKey.new()
        keys.connect("key-pressed", self._on_key_pressed)
        self.add_controller(keys)

        scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", self._on_scroll)
        self.add_controller(scroll)

        clicks = Gtk.GestureClick.new()
        clicks.set_button(1)
        clicks.connect("pressed", self._on_clicked)
        self.add_controller(clicks)

        mouse_buttons = Gtk.GestureClick.new()
        mouse_buttons.set_button(0)
        mouse_buttons.connect("pressed", self._on_mouse_button)
        self.add_controller(mouse_buttons)

    def _on_key_pressed(self, _controller, keyval, _keycode, _state):
        # Keep player controls available while the video surface has focus.
        # Left/right always select the previous/next movie or channel.
        owner = getattr(self, "owner", None)
        if not owner or not self.get_visible():
            return False
        if keyval == 32:  # Space
            owner.toggle_player_pause()
            return True
        if keyval == 65307:  # Escape
            if owner.is_fullscreen:
                owner._leave_fullscreen()
                return True
            return False
        if keyval in (102, 70):  # f / F
            owner.toggle_fullscreen()
            return True
        if keyval in (109, 77):  # m / M
            owner.toggle_mute()
            return True
        if keyval in (65362, 65364):  # Up / Down
            owner.change_volume(5 if keyval == 65362 else -5)
            return True
        if keyval in (65361, 65363):  # Left / Right: previous/next item
            if owner.current_channel:
                owner.play_adjacent_channel(-1 if keyval == 65361 else 1)
            return True
        if keyval in (115, 83):  # s / S
            owner.stop_player()
            return True
        return False

    def _on_scroll(self, _controller, _dx, dy):
        owner = getattr(self, "owner", None)
        if owner and dy:
            owner.change_volume(5 if dy < 0 else -5)
            return True
        return False

    def _on_clicked(self, _gesture, n_press, _x, _y):
        owner = getattr(self, "owner", None)
        if owner:
            self.grab_focus()
            if n_press == 2:
                owner.toggle_fullscreen()

    def _on_mouse_button(self, gesture, _n_press, _x, _y):
        owner = getattr(self, "owner", None)
        if not owner:
            return
        button = gesture.get_current_button()
        if button == 8:
            owner.play_adjacent_channel(-1)
        elif button == 9:
            owner.play_adjacent_channel(1)

    def _on_realize(self, _area):
        if mpv is None or _GL is None or _GL_platform is None:
            return
        # GTK emits "realize" only after the native GL widget exists.
        # Guard explicitly so this is also safe if called during teardown.
        if not self.get_realized():
            return
        self.make_current()
        error = self.get_error()
        if error:
            print(f"[IDCTV-MPV] GTK GLArea error: {error}", flush=True)
            return
        try:
            locale.setlocale(locale.LC_NUMERIC, "C")
            # epoxy_get_proc_address is not part of libepoxy's exported ABI on
            # Debian 13. Resolve GL symbols through PyOpenGL's active platform.
            def resolve_gl_proc(_ctx, name):
                try:
                    proc = _GL_platform.PLATFORM.getExtensionProcedure(name)
                    if proc is None:
                        return None
                    if isinstance(proc, int):
                        return proc
                    return ctypes.cast(proc, ctypes.c_void_p).value
                except Exception as exc:
                    print(f"[IDCTV-MPV] Cannot resolve GL function {name!r}: {exc}", flush=True)
                    return None

            callback_type = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p)
            self._proc_callback = callback_type(resolve_gl_proc)
            self.mpv = mpv.MPV(
                vo="libmpv", hwdec="auto-safe", keep_open="yes",
                # Fill the resized player area instead of leaving black side bars.
                # MPV crops a little from the edges when the window aspect differs.
                panscan=1.0,
                cache="yes", **{"cache-secs": 30, "demuxer-readahead-secs": 30,
                                "demuxer-max-bytes": "128MiB", "sub-auto": "no",
                                "sid": "no", "input-default-bindings": "no",
                                "input-vo-keyboard": "no", "osc": "no"}
            )
            self.render_context = mpv.MpvRenderContext(
                self.mpv, "opengl",
                opengl_init_params={"get_proc_address": mpv.MpvGlGetProcAddressFn(self._proc_callback)}
            )
            self.render_context.update_cb = self._frame_ready
        except Exception as exc:
            print(f"[IDCTV-MPV] Initialization failed: {exc}", flush=True)
            if self.render_context:
                try:
                    self.render_context.free()
                except Exception:
                    pass
                self.render_context = None
            if self.mpv:
                try:
                    self.mpv.terminate()
                except Exception:
                    pass
                self.mpv = None

    def _frame_ready(self):
        GLib.idle_add(self.queue_render, priority=GLib.PRIORITY_HIGH_IDLE)

    def _on_render(self, _area, _context):
        if not self.render_context:
            return False
        try:
            # Gtk.Widget in GTK 4 exposes get_width()/get_height();
            # get_allocated_size() was removed from the GTK 4 API.
            width = max(1, self.get_width())
            height = max(1, self.get_height())
            scale = max(1, self.get_scale_factor())
            framebuffer = int(_GL.glGetIntegerv(_GL.GL_DRAW_FRAMEBUFFER_BINDING))
            self.render_context.render(
                flip_y=True,
                opengl_fbo={"fbo": framebuffer, "w": width * scale,
                            "h": height * scale}
            )
            return True
        except Exception as exc:
            print(f"[IDCTV-MPV] Render failed: {exc}", flush=True)
            return False

    def play_uri(self, uri):
        if not self.mpv:
            raise RuntimeError("Встроенный MPV не инициализирован. Проверьте пакеты python3-mpv, python3-opengl и libepoxy.")
        self.mpv.play(uri)

    def close_player(self):
        if self.render_context:
            try:
                self.render_context.free()
            except Exception:
                pass
            self.render_context = None
        if self.mpv:
            try:
                self.mpv.terminate()
            except Exception:
                pass
            self.mpv = None

    def _on_unrealize(self, _area):
        self.close_player()


class IdcTvPley(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID)
        self.channels = []
        self.visible_channels = []
        self._group_expanded = {}
        self.group_order = []
        self._channel_rows = {}
        # Limit background image work: one thread per channel caused CPU and I/O spikes.
        self._logo_executor = ThreadPoolExecutor(max_workers=6, thread_name_prefix="idctv-logo")
        self._current_logo_jobs = set()
        self.current_channel = None
        self.player_pipeline = None
        self.mpv_player = None
        self.mpv_area = None
        self.video_sink = None
        self.player_bus = None
        self.player_paused = False
        self._updating_seek = False
        self._seek_dragging = False
        self.video_positions = {}
        self._video_rows = {}
        self._video_row_widgets = {}
        self._thumbnail_scan_running = False
        self._audio_refresh_running = False
        # Remember thumbnail attempts for the current library so switching views
        # does not repeatedly stat every file on a slow SMB/GVfs share.
        self._thumbnail_processed_urls = set()
        self._video_scan_running = False
        self._video_library_loaded = False
        self._video_list_generation = 0
        self._video_rows_building = False
        self._video_rows_ready = False
        self._video_rows_query = None
        self._video_preload_saved_visible = None
        self._video_preload_visible_videos = []
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/idctv-pley-{os.getuid()}"
        os.makedirs(runtime_dir, mode=0o700, exist_ok=True)
        self.volume_event_socket = os.path.join(runtime_dir, "idctv-pley-volume.sock")
        self.volume_event_thread = None
        self.devices = []
        self.selected_renderer = None
        self._dlna_scan_in_progress = False
        self.sync_volume = True
        self.favorites = set()
        self.recent = []
        self.recent_channels = []
        self.video_folders = []
        # Preserve GVfs remote URIs so SMB shares can be mounted at startup.
        self.video_folder_uris = {}
        self._video_mount_retry_count = 0
        self.library_videos = []
        self.video_recent = []
        self.view_mode = "all"
        self.state_path = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "idctv-pley" / "state.json"
        self.playlist_cache_path = self.state_path.parent / "last-playlist.m3u"
        self.playlist_source = ""
        self.playlist_title = ""
        self.radar_server_address = ""
        self.radar_username = ""
        self.radar_api_key = ""
        self.radar_window = None
        self.saved_renderer_location = ""
        self.saved_renderer_udn = ""
        self.saved_renderer_name = ""
        self._load_state()
        # Restore the last successful video-library index immediately. This avoids
        # recursively walking an SMB share on every application launch.
        self._load_video_library_cache()
        self.window = None

    def do_activate(self):
        if self.window:
            self.window.present()
            return
        self.window = Gtk.ApplicationWindow(application=self, title="IDC TV Player")
        self.window.set_default_size(1100, 720)
        main_key_controller = Gtk.EventControllerKey.new()
        # Capture keys before child widgets can consume them, so playback
        # shortcuts remain responsive when focus moves away from the video.
        main_key_controller.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        main_key_controller.connect("key-pressed", self._player_key_pressed)
        self.window.add_controller(main_key_controller)

        # Mouse side buttons (Back/Forward, usually buttons 8/9 on Linux)
        # also switch channels in the normal application window.
        main_mouse_buttons = Gtk.GestureClick.new()
        main_mouse_buttons.set_button(0)
        main_mouse_buttons.connect("pressed", self._fullscreen_mouse_button_pressed)
        self.window.add_controller(main_mouse_buttons)
        self.window.set_size_request(900, 560)
        self.window.set_resizable(True)
        self.window.connect("close-request", self._main_close_requested)

        self.main_notebook = Gtk.Notebook()
        self.main_notebook.set_scrollable(True)
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.outer = outer
        self.main_notebook.append_page(outer, Gtk.Label(label=_("Плеер")))
        self.window.set_child(self.main_notebook)
        header = Gtk.HeaderBar()
        self.headerbar = header
        header.set_show_title_buttons(True)
        header.set_title_widget(Gtk.Label(label="IDC TV Player"))
        self.window.set_titlebar(header)

        # GTK 4 apps do not consistently inherit GNOME's color-scheme on all
        # Debian 13 setups. Mirror GNOME's preference and watch for live changes.
        self._system_interface_settings = None
        self._gtk_settings = Gtk.Settings.get_default()
        try:
            self._system_interface_settings = Gio.Settings.new("org.gnome.desktop.interface")
            self._system_interface_settings.connect("changed::color-scheme", self._on_system_color_scheme_changed)
        except (GLib.Error, TypeError):
            self._system_interface_settings = None
        self._apply_system_theme()

        self.sidebar_toggle_button = Gtk.Button(label="☰")
        self.sidebar_toggle_button.set_tooltip_text(_("Скрыть или показать боковое меню"))
        self.sidebar_toggle_button.connect("clicked", self.toggle_sidebar)
        header.pack_start(self.sidebar_toggle_button)
        self.import_button = Gtk.Button(label=_("＋ M3U"))
        self.import_button.set_tooltip_text(_("Добавить плейлист из файла"))
        self.import_button.connect("clicked", self.choose_playlist)
        header.pack_start(self.import_button)
        self.url_button = Gtk.Button(label=_("URL"))
        self.url_button.set_tooltip_text(_("Добавить плейлист по URL"))
        self.url_button.connect("clicked", self.prompt_playlist_url)
        header.pack_start(self.url_button)
        self.radar_button = Gtk.Button(label="Radarr")
        self.radar_button.set_tooltip_text(_("Подключение к локальному серверу Radarr"))
        self.radar_button.connect("clicked", self.open_radar_window)
        header.pack_start(self.radar_button)
        self.video_add_button = Gtk.Button(label=_("＋ Видео"))
        self.video_add_button.set_tooltip_text(_("Добавить папку с видео"))
        self.video_add_button.connect("clicked", self.choose_video_folder)
        self.video_add_button.set_visible(False)
        header.pack_start(self.video_add_button)
        self.video_refresh_button = Gtk.Button(label=_("Обновить"))
        self.video_refresh_button.set_tooltip_text(_("Обновить видеотеку и обложки"))
        self.video_refresh_button.connect("clicked", self.refresh_video_library)
        self.video_refresh_button.set_visible(False)
        header.pack_start(self.video_refresh_button)
        main = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        self.main = main
        outer.append(main)
        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.sidebar = sidebar
        # Keep navigation as a compact fixed-width column; otherwise some GTK themes
        # let the sidebar consume a third of the window.
        sidebar.set_size_request(160, -1)
        sidebar.set_hexpand(False)
        sidebar.set_halign(Gtk.Align.START)
        sidebar.set_margin_top(14)
        sidebar.set_margin_start(12)
        sidebar.set_margin_end(10)
        main.append(sidebar)
        brand = Gtk.Label(label="IDC TV")
        brand.add_css_class("title-1")
        brand.set_halign(Gtk.Align.START)
        sidebar.append(brand)
        for label, key in [(_("ТВ / Каналы"), "all"), (_("Видеотека"), "videos"), (_("Избранное"), "favorites"), (_("Недавно просмотренные"), "recent"), (_("Звук и DLNA"), "sound")]:
            button = Gtk.Button(label=label)
            button.set_halign(Gtk.Align.FILL)
            button.set_hexpand(True)
            button.set_size_request(-1, 38)
            button.connect("clicked", self.navigate, key)
            sidebar.append(button)
        self.network_folders_button = Gtk.Button(label=_("Сетевые папки"))
        self.network_folders_button.set_halign(Gtk.Align.FILL)
        self.network_folders_button.set_hexpand(True)
        self.network_folders_button.set_size_request(-1, 38)
        self.network_folders_button.set_tooltip_text(_("Добавить сетевой адрес, настроить авторизацию и управлять папками"))
        self.network_folders_button.connect("clicked", self.open_network_folders_dialog)
        sidebar.append(self.network_folders_button)
        sidebar.append(Gtk.Separator())
        self.playlist_label = Gtk.Label(label=_("Плейлист не загружен"))
        self.playlist_label.set_wrap(True)
        self.playlist_label.set_halign(Gtk.Align.START)
        sidebar.append(self.playlist_label)
        self.delete_playlist_button = Gtk.Button(label=_("Удалить плейлист"))
        self.delete_playlist_button.set_halign(Gtk.Align.FILL)
        self.delete_playlist_button.set_size_request(-1, 28)
        self.delete_playlist_button.add_css_class("destructive-action")
        self.delete_playlist_button.add_css_class("caption")
        self.delete_playlist_button.set_tooltip_text(_("Удалить текущий плейлист и его кеш"))
        self.delete_playlist_button.connect("clicked", self.confirm_delete_playlist)
        sidebar.append(self.delete_playlist_button)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.content = content
        content.set_hexpand(True)
        content.set_margin_top(14)
        content.set_margin_start(14)
        content.set_margin_end(14)
        content.set_margin_bottom(14)
        main.append(content)

        self.search = Gtk.SearchEntry()
        self.search.set_placeholder_text(_("Поиск каналов…"))
        self.search.connect("search-changed", lambda _entry: self.populate_channels())
        content.append(self.search)
        self.status = Gtk.Label(label=_("Добавьте локальный M3U/M3U8-файл или URL плейлиста."))
        self.status.set_halign(Gtk.Align.START)
        self.status.set_wrap(True)
        content.append(self.status)

        split = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        self.split = split
        split.set_wide_handle(True)
        split.set_vexpand(True)
        split.set_hexpand(True)
        split.set_position(340)
        split.set_shrink_start_child(True)
        split.set_shrink_end_child(True)
        content.append(split)
        channel_scroll = Gtk.ScrolledWindow()
        self.channel_scroll = channel_scroll
        channel_scroll.set_min_content_width(125)
        channel_scroll.set_propagate_natural_width(False)
        # Keep TV and video rows in separate list widgets. Switching views then
        # only changes the visible child; it never detaches/re-attaches hundreds
        # of GTK rows or triggers a full relayout of the other library.
        self.library_stack = Gtk.Stack()
        self.library_stack.set_transition_type(Gtk.StackTransitionType.NONE)
        self.library_stack.set_hexpand(True)
        self.library_stack.set_vexpand(True)
        self.channel_list = Gtk.ListBox()
        self.channel_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.channel_list.connect("row-activated", self._row_activated)
        self.video_list = Gtk.ListBox()
        self.video_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.video_list.connect("row-activated", self._row_activated)
        self.library_stack.add_named(self.channel_list, "tv")
        self.library_stack.add_named(self.video_list, "videos")
        channel_scroll.set_child(self.library_stack)
        split.set_start_child(channel_scroll)

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.right_panel = right
        right.set_margin_start(14)
        right.set_hexpand(True)
        right.set_vexpand(True)
        right.set_size_request(0, 0)
        split.set_end_child(right)
        self.video_area = Gtk.Overlay()
        motion = Gtk.EventControllerMotion.new()
        motion.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        motion.connect("motion", self._fullscreen_mouse_motion)
        self.window.add_controller(motion)
        self.video_area.set_hexpand(True)
        self.video_area.set_vexpand(True)
        self.video_area.set_valign(Gtk.Align.FILL)
        self.video_area.add_css_class("video-surface")
        # Track movement directly over the video surface as well as the window:
        # GTK event propagation over GLArea-backed video can otherwise miss it.
        video_motion = Gtk.EventControllerMotion.new()
        video_motion.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        video_motion.connect("motion", self._fullscreen_mouse_motion)
        self.video_area.add_controller(video_motion)
        self.video_picture = Gtk.Picture()
        self.video_picture.set_hexpand(True)
        self.video_picture.set_vexpand(True)
        self.video_picture.set_can_shrink(True)
        self.video_picture.set_content_fit(Gtk.ContentFit.CONTAIN)
        self.video_area.set_child(self.video_picture)
        self.mpv_area = EmbeddedMPVArea()
        self.mpv_area.owner = self
        self.mpv_area.set_visible(False)
        self.video_area.add_overlay(self.mpv_area)
        self.video_placeholder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.video_placeholder.set_halign(Gtk.Align.CENTER)
        self.video_placeholder.set_valign(Gtk.Align.CENTER)
        self.video_title = Gtk.Label(label=_("Добро пожаловать"))
        self.video_title.add_css_class("title-1")
        self.video_title.set_wrap(True)
        self.video_placeholder.append(self.video_title)
        self.video_hint = Gtk.Label(label=_("Выберите канал и нажмите «Воспроизвести».\nВидео будет показано здесь, внутри окна."))
        self.video_hint.set_justify(Gtk.Justification.CENTER)
        self.video_hint.set_wrap(True)
        self.video_placeholder.append(self.video_hint)
        self.video_placeholder.set_can_target(False)
        self.video_area.add_overlay(self.video_placeholder)
        right.append(self.video_area)

        # Compact channel strip above the player: logo + channel/video name only.
        self.channel_info = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.channel_info.set_margin_bottom(0)
        self.channel_info.set_margin_top(0)
        self.channel_info.set_margin_start(2)
        self.channel_info.set_margin_end(2)
        self.channel_info_logo = Gtk.Image.new_from_icon_name("video-x-generic")
        self.channel_info_logo.set_pixel_size(36)
        self.channel_info_logo.set_size_request(44, 36)
        self.channel_info_logo.set_valign(Gtk.Align.CENTER)
        self.channel_info.append(self.channel_info_logo)
        self.channel_info_title = Gtk.Label(label=_("Канал не выбран"))
        self.channel_info_title.add_css_class("title-3")
        self.channel_info_title.set_halign(Gtk.Align.START)
        self.channel_info_title.set_hexpand(True)
        self.channel_info_title.set_ellipsize(3)
        self.channel_info_title.set_xalign(0)
        self.channel_info.append(self.channel_info_title)
        right.append(self.channel_info)

        # Restore the saved sidebar visibility after widgets have been created.
        self.sidebar.set_visible(getattr(self, "sidebar_visible", True))
        self.sidebar_toggle_button.set_tooltip_text(
            _("Скрыть боковое меню") if self.sidebar.get_visible() else _("Показать боковое меню")
        )

        scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", self._video_scroll)
        self.video_picture.add_controller(scroll)
        self.is_fullscreen = False
        self.fullscreen_window = None
        self.fullscreen_parent = right
        self._fullscreen_saved_visibility = None
        self._fullscreen_seek_hide_source = None
        self._fullscreen_seek_visible = True
        # Keep the player's original layout slot occupied while the video is
        # shown in a separate fullscreen window. This prevents the controls
        # from being reallocated into the video area's space on return.
        self.video_layout_slot = Gtk.Box()
        self.video_layout_slot.set_hexpand(True)
        self.video_layout_slot.set_vexpand(True)
        self.video_layout_slot.set_size_request(240, 135)
        video_click = Gtk.GestureClick.new()
        video_click.set_button(1)
        video_click.connect("pressed", self._video_clicked)
        self.video_picture.add_controller(video_click)

        # Use a compact two-row grid so long button labels cannot force the
        # video pane wider than the available window.
        controls = Gtk.Grid()
        self.player_controls = controls
        controls.set_column_spacing(8)
        controls.set_row_spacing(8)
        controls.set_column_homogeneous(True)
        controls.set_hexpand(True)
        controls.set_vexpand(False)
        controls.set_valign(Gtk.Align.START)
        self.pause_button = Gtk.Button(label=_("Ⅱ Пауза"))
        self.pause_button.connect("clicked", lambda _b: self.toggle_player_pause())
        controls.attach(self.pause_button, 0, 0, 1, 1)
        stop = Gtk.Button(label=_("■ Стоп"))
        stop.connect("clicked", lambda _b: self.stop_player())
        controls.attach(stop, 1, 0, 1, 1)
        favorite = Gtk.Button(label=_("☆ Избранное"))
        favorite.connect("clicked", self.toggle_favorite)
        controls.attach(favorite, 2, 0, 1, 1)
        self.previous_button = Gtk.Button(label=_("⏮ Пред. канал"))
        self.previous_button.set_tooltip_text(_("Включить предыдущий канал из текущего списка"))
        self.previous_button.connect("clicked", lambda _b: self.play_adjacent_channel(-1))
        controls.attach(self.previous_button, 0, 1, 1, 1)
        self.next_button = Gtk.Button(label=_("След. канал ⏭"))
        self.next_button.set_tooltip_text(_("Включить следующий канал из текущего списка"))
        self.next_button.connect("clicked", lambda _b: self.play_adjacent_channel(1))
        controls.attach(self.next_button, 1, 1, 1, 1)
        fullscreen = Gtk.Button(label=_("⛶ Полный экран"))
        fullscreen.set_tooltip_text("Двойной щелчок по видео также включает и выключает полный экран")
        fullscreen.connect("clicked", lambda _b: self.toggle_fullscreen())
        controls.attach(fullscreen, 2, 1, 1, 1)

        # Audio and subtitle track selectors for files/streams that expose
        # multiple tracks through GStreamer's playbin.
        self._updating_track_controls = False
        self._audio_track_count = 0
        self._subtitle_track_count = 0
        self.audio_track_dropdown = Gtk.DropDown.new_from_strings([_("Аудио: авто")])
        self.audio_track_dropdown.set_hexpand(True)
        self.audio_track_dropdown.set_tooltip_text(_("Выбрать звуковую дорожку"))
        self.audio_track_dropdown.connect("notify::selected", self._audio_track_selected)
        self.subtitle_track_dropdown = Gtk.DropDown.new_from_strings([_("Субтитры: выкл.")])
        self.subtitle_track_dropdown.set_hexpand(True)
        self.subtitle_track_dropdown.set_tooltip_text(_("Выбрать субтитры или отключить их"))
        self.subtitle_track_dropdown.connect("notify::selected", self._subtitle_track_selected)
        controls.attach(self.audio_track_dropdown, 0, 2, 1, 1)
        controls.attach(self.subtitle_track_dropdown, 1, 2, 2, 1)
        self.seek_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.seek_row.set_vexpand(False)
        self.seek_row.set_valign(Gtk.Align.START)
        self.seek_current_label = Gtk.Label(label="00:00")
        self.seek_current_label.set_width_chars(6)
        self.seek_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        self.seek_scale.set_draw_value(False)
        self.seek_scale.set_hexpand(True)
        self.seek_scale.set_sensitive(False)
        self.seek_scale.connect("value-changed", self._seek_value_changed)
        self.seek_duration_label = Gtk.Label(label="--:--")
        self.seek_duration_label.set_width_chars(6)
        self.seek_row.append(self.seek_current_label)
        self.seek_row.append(self.seek_scale)
        self.seek_row.append(self.seek_duration_label)
        right.append(controls)
        right.append(self.seek_row)
        # Keep the compact logo/title strip above the video, with controls below it.
        right.reorder_child_after(self.channel_info, None)
        right.reorder_child_after(self.video_area, self.channel_info)
        right.reorder_child_after(controls, self.video_area)
        right.reorder_child_after(self.seek_row, controls)

        self.sound_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.sound_panel.add_css_class("sidebar")
        self.sound_panel.set_margin_top(18)
        self.sound_panel.set_margin_bottom(14)
        self.sound_panel.set_margin_start(18)
        self.sound_panel.set_margin_end(18)
        sound_title = Gtk.Label(label=_("Звук ноутбука и телевизор DLNA"))
        sound_title.add_css_class("title-2")
        sound_title.set_halign(Gtk.Align.START)
        self.sound_panel.append(sound_title)
        self.volume_label = Gtk.Label(label=_("Проверка PipeWire…"))
        self.volume_label.set_halign(Gtk.Align.START)
        self.sound_panel.append(self.volume_label)
        self.sync_volume_button = Gtk.CheckButton(label=_("Синхронизировать громкость ноутбука и ТВ"))
        self.sync_volume_button.set_active(self.sync_volume)
        self.sync_volume_button.connect("toggled", self._toggle_volume_sync)
        self.sound_panel.append(self.sync_volume_button)
        vol_buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        for label, callback in [("− 5%", lambda: self.change_volume(-5)), ("＋ 5%", lambda: self.change_volume(5)), (_("Вкл./выкл. звук"), self.toggle_mute)]:
            b = Gtk.Button(label=label)
            b.connect("clicked", lambda _b, cb=callback: cb())
            vol_buttons.append(b)
        self.sound_panel.append(vol_buttons)
        self.volume_sync_hint = Gtk.Label(label="Кнопки −/+ меняют громкость ноутбука и выбранного ТВ одновременно. Отключите синхронизацию, чтобы менять только ноутбук.")
        self.volume_sync_hint.set_wrap(True)
        self.volume_sync_hint.set_halign(Gtk.Align.START)
        self.sound_panel.append(self.volume_sync_hint)
        self.dlna_status = Gtk.Label(label="Поиск телевизоров в локальной сети.")
        self.dlna_status.set_wrap(True)
        self.dlna_status.set_halign(Gtk.Align.START)
        self.sound_panel.append(self.dlna_status)
        self.device_list = Gtk.ListBox()
        self.device_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.sound_panel.append(self.device_list)
        scan = Gtk.Button(label=_("Найти устройства DLNA"))
        scan.connect("clicked", self.scan_dlna)
        self.sound_panel.append(scan)
        dlna_controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        for label, action in [(_("▶ ТВ Play"), "play"), (_("Ⅱ ТВ Pause"), "pause"), (_("■ ТВ Stop"), "stop"), (_("ТВ −"), "vol_down"), (_("ТВ +"), "vol_up")]:
            button = Gtk.Button(label=label)
            button.connect("clicked", self._dlna_action, action)
            dlna_controls.append(button)
        self.sound_panel.append(dlna_controls)
        self.tv_hint = Gtk.Label(label="DLNA управляет плеером самого ТВ и его громкостью. IPTV воспроизводится внутри окна на ноутбуке.")
        self.tv_hint.set_wrap(True)
        self.tv_hint.set_halign(Gtk.Align.START)
        self.sound_panel.append(self.tv_hint)
        self.sound_panel.set_hexpand(True)
        self.sound_panel.set_vexpand(True)
        self.sound_scroll = Gtk.ScrolledWindow()
        self.sound_scroll.set_hexpand(True)
        self.sound_scroll.set_vexpand(True)
        self.sound_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.sound_scroll.set_child(self.sound_panel)
        self.sound_window = Gtk.Window(application=self, title=_("Звук и DLNA"))
        self.sound_window.set_default_size(620, 560)
        self.sound_window.set_resizable(True)
        self.sound_window.set_transient_for(self.window)
        self.sound_window.set_child(self.sound_scroll)
        self.sound_window.connect("close-request", self._hide_sound_window)

        self.window.present()
        # Let GTK paint the first frame before starting any device or library work.
        GLib.timeout_add(100, self.refresh_audio)
        # Restore the cached playlist after the first frame; network refresh runs separately.
        GLib.timeout_add(500, self._restore_saved_playlist)
        # Network-share traversal can compete with GTK and playlist/logo work; start later.
        GLib.timeout_add_seconds(5, self.refresh_video_library)
        # DLNA discovery is last because it performs additional network I/O.
        GLib.timeout_add_seconds(12, self.scan_dlna, None)

    def open_radar_window(self, _button=None):
        """Open Radarr in its own tab, with editable connection settings."""
        address = (self.radar_server_address or "http://192.168.100.16:7878").strip()
        if not address.startswith(("http://", "https://")):
            address = "http://" + address
        if not hasattr(self, "radar_web_page"):
            page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            page.set_margin_top(8)
            page.set_margin_bottom(8)
            page.set_margin_start(8)
            page.set_margin_end(8)
            toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            address_label = Gtk.Label(label=address)
            address_label.set_ellipsize(3)
            address_label.set_hexpand(True)
            address_label.set_halign(Gtk.Align.START)
            toolbar.append(address_label)
            settings_button = Gtk.Button(label=_("Настройки подключения"))
            settings_button.connect("clicked", self.open_radar_settings)
            toolbar.append(settings_button)
            page.append(toolbar)
            self.radar_address_label = address_label
            if WebKit is not None:
                # Keep WebKit cookies and website storage in the user's persistent
                # data directory so Radarr login survives application restarts.
                webkit_data_dir = Path.home() / ".local" / "share" / "idctv-pley" / "webkit-data"
                webkit_cache_dir = Path.home() / ".cache" / "idctv-pley" / "webkit-cache"
                webkit_data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                webkit_cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                try:
                    os.chmod(webkit_data_dir.parent, 0o700)
                    os.chmod(webkit_data_dir, 0o700)
                except OSError:
                    pass
                # WebKitGTK 6 uses NetworkSession for persistent website data.
                self.radar_network_session = WebKit.NetworkSession.new(
                    str(webkit_data_dir), str(webkit_cache_dir)
                )
                # Explicitly persist Radarr authentication cookies. Do not rely
                # only on implicit NetworkSession defaults: use WebKit's SQLite
                # cookie store inside the same private application data folder.
                cookie_manager = self.radar_network_session.get_cookie_manager()
                cookie_manager.set_persistent_storage(
                    str(webkit_data_dir / "cookies.sqlite"),
                    WebKit.CookiePersistentStorage.SQLITE,
                )
                self.radar_web_view = WebKit.WebView(
                    network_session=self.radar_network_session
                )
                self.radar_web_view.set_hexpand(True)
                self.radar_web_view.set_vexpand(True)
                self.radar_web_view.load_uri(address)
                page.append(self.radar_web_view)
            else:
                message = Gtk.Label(label=_("Для встроенной вкладки Radarr установи WebKitGTK 6 (пакет gir1.2-webkit-6.0). Пока библиотека не установлена, сайт можно открыть в браузере."))
                message.set_wrap(True)
                page.append(message)
                open_button = Gtk.Button(label=_("Открыть Radarr в браузере"))
                open_button.connect("clicked", lambda _b: Gio.AppInfo.launch_default_for_uri(address))
                page.append(open_button)
            self.radar_web_page = page
            self.main_notebook.append_page(page, Gtk.Label(label="Radarr"))
        else:
            if hasattr(self, "radar_address_label"):
                self.radar_address_label.set_text(address)
            if WebKit is not None:
                self.radar_web_view.load_uri(address)
        self.main_notebook.set_current_page(self.main_notebook.page_num(self.radar_web_page))
        self.window.present()

    def open_radar_settings(self, _button=None):
        """Show only the Radarr server address setting."""
        dialog = Gtk.Dialog(title=_("Адрес сервера Radarr"), transient_for=self.window, modal=True)
        dialog.set_default_size(520, 140)
        dialog.add_button(_("Отмена"), Gtk.ResponseType.CANCEL)
        dialog.add_button(_("Сохранить"), Gtk.ResponseType.ACCEPT)
        content = dialog.get_content_area()
        content.set_spacing(10)
        content.set_margin_top(14)
        content.set_margin_bottom(14)
        content.set_margin_start(14)
        content.set_margin_end(14)

        address_label = Gtk.Label(label=_("Адрес сервера"))
        address_label.set_halign(Gtk.Align.START)
        content.append(address_label)
        address_entry = Gtk.Entry()
        address_entry.set_placeholder_text("http://192.168.100.16:7878")
        address_entry.set_text(self.radar_server_address or "http://192.168.100.16:7878")
        address_entry.set_hexpand(True)
        content.append(address_entry)

        dialog.connect("response", self._radar_settings_response, address_entry)
        dialog.present()

    def _radar_settings_response(self, dialog, response, address_entry):
        if response == Gtk.ResponseType.ACCEPT:
            address = address_entry.get_text().strip().rstrip("/")
            if not address:
                return
            if not re.match(r"^https?://", address, re.I):
                address = "http://" + address
            if not urlparse(address).netloc:
                return
            self.radar_server_address = address
            self._save_state()
            if hasattr(self, "radar_address_label"):
                self.radar_address_label.set_text(address)
            if WebKit is not None and hasattr(self, "radar_web_view"):
                self.radar_web_view.load_uri(address)
        dialog.destroy()

    def _close_radar_window(self, window):
        self.radar_server_address = self.radar_address_entry.get_text().strip()
        self.radar_api_key = self.radar_api_key_entry.get_text().strip()
        self._save_state()
        self.radar_window = None
        return False

    def _radar_address_changed(self, entry):
        # Keep edits in memory; write state once when the window closes or an
        # action is explicitly requested, rather than doing disk I/O per key.
        self.radar_server_address = entry.get_text().strip()

    def _radar_api_key_changed(self, entry):
        self.radar_api_key = entry.get_text().strip()

    def _radar_check_connection(self, _button):
        address = self.radar_address_entry.get_text().strip().rstrip("/")
        if not address:
            self.radar_status.set_text(_("Введи адрес сервера Radar."))
            return
        if not re.match(r"^https?://", address, re.I):
            address = "http://" + address
            self.radar_address_entry.set_text(address)
        parsed = urlparse(address)
        if not parsed.netloc:
            self.radar_status.set_text(_("Неверный адрес. Пример: http://192.168.100.100:8080"))
            return
        self.radar_server_address = address
        self.radar_api_key = self.radar_api_key_entry.get_text().strip()
        self._save_state()
        if not self.radar_api_key:
            self.radar_status.set_text(_("Введи API-ключ Radarr. Его можно найти в Settings → General → Security."))
            return
        self.radar_status.set_text(_("Проверка API Radarr…"))
        threading.Thread(target=self._radar_check_connection_worker, args=(address, self.radar_api_key), daemon=True).start()

    def _radar_check_connection_worker(self, address, api_key):
        try:
            url = address.rstrip("/") + "/api/v3/system/status"
            request = urllib.request.Request(url, headers={"X-Api-Key": api_key, "Accept": "application/json"}, method="GET")
            with urllib.request.urlopen(request, timeout=5) as response:
                payload = json.loads(response.read(65536).decode("utf-8", "replace"))
                version = str(payload.get("version", ""))
                app_name = str(payload.get("appName", "Radarr"))
                message = _("Подключение успешно: %(app)s %(version)s. API-ключ принят.") % {"app": app_name, "version": version}
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                message = _("Radarr доступен, но API-ключ неверный или доступ запрещён. Проверь Settings → General → Security → API Key.")
            else:
                message = _("Radarr ответил HTTP %(code)s. Проверь адрес и настройки сервера.") % {"code": exc.code}
        except (OSError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
            message = _("Не удалось проверить API Radarr: %(error)s") % {"error": str(exc)}
        GLib.idle_add(self._radar_set_status_if_open, message)

    def _radar_set_status_if_open(self, message):
        if self.radar_window and self.radar_status:
            self.radar_status.set_text(message)
        return GLib.SOURCE_REMOVE

    def _radar_load_movies(self, _button=None):
        address = self.radar_address_entry.get_text().strip().rstrip("/") if hasattr(self, "radar_address_entry") else self.radar_server_address.rstrip("/")
        api_key = self.radar_api_key_entry.get_text().strip() if hasattr(self, "radar_api_key_entry") else self.radar_api_key
        if not address or not api_key:
            self.radar_movies_status.set_text(_("Сначала укажи адрес и API-ключ, затем нажми «Проверить API и подключиться»."))
            return
        self.radar_server_address = address
        self.radar_api_key = api_key
        self._save_state()
        self.radar_movies_button.set_sensitive(False)
        self.radar_movies_status.set_text(_("Загружаю список фильмов из Radarr…"))
        threading.Thread(target=self._radar_load_movies_worker, args=(address, api_key), daemon=True).start()

    def _radar_load_movies_worker(self, address, api_key):
        try:
            request = urllib.request.Request(
                address.rstrip("/") + "/api/v3/movie",
                headers={"X-Api-Key": api_key, "Accept": "application/json"},
                method="GET",
            )
            with urllib.request.urlopen(request, timeout=10) as response:
                movies = json.loads(response.read(4 * 1024 * 1024).decode("utf-8", "replace"))
            if not isinstance(movies, list):
                raise ValueError(_("Radarr вернул неожиданный формат списка фильмов."))
            cleaned = []
            for movie in movies:
                if not isinstance(movie, dict):
                    continue
                title = str(movie.get("title") or _("Без названия"))
                year = movie.get("year")
                has_file = bool(movie.get("hasFile", False))
                monitored = bool(movie.get("monitored", False))
                path = str(movie.get("path") or "")
                cleaned.append({
                    "id": int(movie.get("id", 0)),
                    "title": title,
                    "year": str(year) if year else "",
                    "has_file": has_file,
                    "monitored": monitored,
                    "path": path,
                })
            GLib.idle_add(self._radar_display_movies, cleaned, None)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                message = _("Доступ запрещён: проверь API-ключ Radarr.")
            else:
                message = _("Radarr ответил HTTP %(code)s.") % {"code": exc.code}
            GLib.idle_add(self._radar_display_movies, None, message)
        except (OSError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
            GLib.idle_add(self._radar_display_movies, None, _("Не удалось загрузить фильмы: %(error)s") % {"error": str(exc)})

    def _radar_display_movies(self, movies, error):
        if not self.radar_window or not hasattr(self, "radar_movies_list"):
            return GLib.SOURCE_REMOVE
        self.radar_movies_button.set_sensitive(True)
        if error:
            self.radar_movies_status.set_text(error)
            return GLib.SOURCE_REMOVE
        self._radar_movies = movies or []
        self._radar_filter_movies()
        count = len(self._radar_movies)
        downloaded = sum(1 for movie in self._radar_movies if movie["has_file"])
        self.radar_movies_status.set_text(
            _("Фильмов в Radarr: %(total)d · Файлы на диске: %(downloaded)d") % {
                "total": count, "downloaded": downloaded
            }
        )
        return GLib.SOURCE_REMOVE

    def _radar_filter_movies(self, _entry=None):
        if not hasattr(self, "radar_movies_list"):
            return
        child = self.radar_movies_list.get_first_child()
        while child is not None:
            next_child = child.get_next_sibling()
            self.radar_movies_list.remove(child)
            child = next_child
        query = self.radar_movie_search.get_text().strip().casefold() if hasattr(self, "radar_movie_search") else ""
        visible = 0
        for movie in getattr(self, "_radar_movies", []):
            searchable = (movie["title"] + " " + movie["year"]).casefold()
            if query and query not in searchable:
                continue
            row = Gtk.ListBoxRow()
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            box.set_margin_top(8)
            box.set_margin_bottom(8)
            box.set_margin_start(10)
            box.set_margin_end(10)
            heading = movie["title"] + (f" ({movie['year']})" if movie["year"] else "")
            title = Gtk.Label(label=heading, xalign=0)
            title.set_wrap(True)
            title.add_css_class("heading")
            box.append(title)
            if movie["has_file"]:
                state = _("Файл есть на диске")
            else:
                state = _("Файл ещё не загружен")
            if not movie["monitored"]:
                state += " · " + _("не отслеживается")
            detail = Gtk.Label(label=state, xalign=0)
            detail.add_css_class("dim-label")
            box.append(detail)
            if movie["path"]:
                path = Gtk.Label(label=movie["path"], xalign=0)
                path.set_wrap(True)
                path.add_css_class("dim-label")
                box.append(path)
            remove_button = Gtk.Button(label=_("Удалить с сервера…"))
            remove_button.set_halign(Gtk.Align.START)
            remove_button.add_css_class("destructive-action")
            remove_button.connect("clicked", self._radar_confirm_remove_movie, movie)
            box.append(remove_button)
            row.set_child(box)
            self.radar_movies_list.append(row)
            visible += 1
        if visible == 0:
            empty = Gtk.ListBoxRow()
            label = Gtk.Label(
                label=_("Ничего не найдено.") if query else _("Видеотека пуста. Нажми «Загрузить видеотеку»."),
                margin_top=14, margin_bottom=14, margin_start=10, margin_end=10
            )
            label.set_wrap(True)
            empty.set_child(label)
            self.radar_movies_list.append(empty)
        return GLib.SOURCE_REMOVE

    def _radar_api_request(self, address, api_key, endpoint, method="GET", payload=None):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"X-Api-Key": api_key, "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(address.rstrip("/") + endpoint, data=data, headers=headers, method=method)
        with urllib.request.urlopen(request, timeout=15) as response:
            raw = response.read(4 * 1024 * 1024)
            return json.loads(raw.decode("utf-8", "replace")) if raw else None

    def _radar_search_catalog(self, _button=None):
        query = self.radar_catalog_search.get_text().strip()
        if len(query) < 2:
            self.radar_catalog_status.set_text(_("Введи хотя бы два символа."))
            return
        address = self.radar_address_entry.get_text().strip().rstrip("/")
        api_key = self.radar_api_key_entry.get_text().strip()
        if not address or not api_key:
            self.radar_catalog_status.set_text(_("Сначала укажи адрес и API-ключ Radarr."))
            return
        self.radar_catalog_status.set_text(_("Ищу фильмы…"))
        threading.Thread(target=self._radar_search_catalog_worker, args=(address, api_key, query), daemon=True).start()

    def _radar_search_catalog_worker(self, address, api_key, query):
        try:
            from urllib.parse import urlencode
            result = self._radar_api_request(address, api_key, "/api/v3/movie/lookup?" + urlencode({"term": query}))
            if not isinstance(result, list):
                raise ValueError(_("Radarr вернул неожиданный ответ поиска."))
            GLib.idle_add(self._radar_display_catalog, result[:40], None)
        except urllib.error.HTTPError as exc:
            message = _("API-ключ не принят или доступ запрещён.") if exc.code in (401, 403) else _("Ошибка Radarr: HTTP %(code)d") % {"code": exc.code}
            GLib.idle_add(self._radar_display_catalog, None, message)
        except (OSError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
            GLib.idle_add(self._radar_display_catalog, None, _("Ошибка поиска: %(error)s") % {"error": str(exc)})

    def _radar_display_catalog(self, movies, error):
        if not self.radar_window:
            return GLib.SOURCE_REMOVE
        listing = self.radar_catalog_list
        child = listing.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            listing.remove(child)
            child = nxt
        if error:
            self.radar_catalog_status.set_text(error)
            return GLib.SOURCE_REMOVE
        existing = {m["title"].casefold() for m in getattr(self, "_radar_movies", [])}
        for movie in movies or []:
            title_text = str(movie.get("title") or _("Без названия"))
            year = movie.get("year")
            row = Gtk.ListBoxRow()
            outer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            outer.set_margin_top(6); outer.set_margin_bottom(6)
            outer.set_margin_start(8); outer.set_margin_end(8)
            label = Gtk.Label(label=title_text + (" (" + str(year) + ")" if year else ""), xalign=0)
            label.set_wrap(True); label.set_hexpand(True)
            outer.append(label)
            if title_text.casefold() in existing:
                button = Gtk.Button(label=_("Уже добавлен"))
                button.set_sensitive(False)
            else:
                button = Gtk.Button(label=_("Добавить и искать"))
                button.connect("clicked", self._radar_add_movie, movie)
            outer.append(button)
            row.set_child(outer)
            listing.append(row)
        self.radar_catalog_status.set_text(_("Найдено вариантов: %(count)d") % {"count": len(movies or [])})
        return GLib.SOURCE_REMOVE

    def _radar_add_movie(self, _button, movie):
        address = self.radar_address_entry.get_text().strip().rstrip("/")
        api_key = self.radar_api_key_entry.get_text().strip()
        if not address or not api_key:
            self.radar_catalog_status.set_text(_("Сначала укажи адрес и API-ключ."))
            return
        self.radar_catalog_status.set_text(_("Добавляю фильм в Radarr и запускаю поиск…"))
        threading.Thread(target=self._radar_add_movie_worker, args=(address, api_key, movie), daemon=True).start()

    def _radar_add_movie_worker(self, address, api_key, movie):
        try:
            roots = self._radar_api_request(address, api_key, "/api/v3/rootfolder")
            profiles = self._radar_api_request(address, api_key, "/api/v3/qualityprofile")
            if not roots or not profiles:
                raise ValueError(_("В Radarr не настроена папка для фильмов или профиль качества. Настрой их в веб-интерфейсе Radarr."))
            root = roots[0]
            profile = profiles[0]
            payload = {
                "title": movie.get("title"),
                "year": movie.get("year"),
                "tmdbId": movie.get("tmdbId"),
                "titleSlug": movie.get("titleSlug", ""),
                "images": movie.get("images", []),
                "overview": movie.get("overview", ""),
                "runtime": movie.get("runtime", 0),
                "genres": movie.get("genres", []),
                "rootFolderPath": root.get("path"),
                "qualityProfileId": profile.get("id"),
                "monitored": True,
                "minimumAvailability": "released",
                "addOptions": {"searchForMovie": True},
            }
            added = self._radar_api_request(address, api_key, "/api/v3/movie", "POST", payload)
            GLib.idle_add(self._radar_add_movie_done, str(added.get("title", movie.get("title", ""))), None)
        except urllib.error.HTTPError as exc:
            if exc.code == 400:
                message = _("Radarr не принял фильм. Возможно, он уже добавлен или данные неполные.")
            elif exc.code in (401, 403):
                message = _("Доступ запрещён: проверь API-ключ.")
            else:
                message = _("Ошибка добавления: HTTP %(code)d") % {"code": exc.code}
            GLib.idle_add(self._radar_add_movie_done, "", message)
        except (OSError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
            GLib.idle_add(self._radar_add_movie_done, "", _("Не удалось добавить фильм: %(error)s") % {"error": str(exc)})

    def _radar_add_movie_done(self, title, error):
        if error:
            self.radar_catalog_status.set_text(error)
        else:
            self.radar_catalog_status.set_text(_("Добавлено: %(title)s. Поиск и загрузка запрошены в Radarr.") % {"title": title})
            self._radar_load_movies()
        return GLib.SOURCE_REMOVE

    def _radar_confirm_remove_movie(self, _button, movie):
        dialog = Gtk.MessageDialog(
            transient_for=self.radar_window, modal=True,
            message_type=Gtk.MessageType.WARNING, buttons=Gtk.ButtonsType.NONE,
            text=_("Удалить фильм «%(title)s»?") % {"title": movie["title"]},
        )
        dialog.set_secondary_text(_("Можно удалить только запись из Radarr или также удалить видеофайлы с диска. Удаление файлов необратимо."))
        dialog.add_button(_("Отмена"), Gtk.ResponseType.CANCEL)
        dialog.add_button(_("Удалить только из Radarr"), 1)
        dialog.add_button(_("Удалить вместе с файлами"), 2)
        dialog.connect("response", self._radar_remove_dialog_response, movie)
        dialog.present()

    def _radar_remove_dialog_response(self, dialog, response, movie):
        dialog.destroy()
        if response not in (1, 2):
            return
        address = self.radar_address_entry.get_text().strip().rstrip("/")
        api_key = self.radar_api_key_entry.get_text().strip()
        if not address or not api_key or not movie.get("id"):
            self.radar_movies_status.set_text(_("Не удалось определить фильм или настройки подключения."))
            return
        threading.Thread(target=self._radar_remove_movie_worker, args=(address, api_key, movie, response == 2), daemon=True).start()

    def _radar_remove_movie_worker(self, address, api_key, movie, delete_files):
        try:
            from urllib.parse import urlencode
            query = urlencode({"deleteFiles": "true" if delete_files else "false"})
            self._radar_api_request(address, api_key, "/api/v3/movie/" + str(int(movie["id"])) + "?" + query, "DELETE")
            GLib.idle_add(self._radar_remove_movie_done, movie["title"], delete_files, None)
        except urllib.error.HTTPError as exc:
            GLib.idle_add(self._radar_remove_movie_done, movie["title"], delete_files, _("Удаление не выполнено: HTTP %(code)d") % {"code": exc.code})
        except (OSError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
            GLib.idle_add(self._radar_remove_movie_done, movie["title"], delete_files, _("Ошибка удаления: %(error)s") % {"error": str(exc)})

    def _radar_remove_movie_done(self, title, delete_files, error):
        if error:
            self.radar_movies_status.set_text(error)
        else:
            self.radar_movies_status.set_text(
                _("Фильм удалён из Radarr вместе с файлами.") if delete_files
                else _("Фильм удалён из списка Radarr; файлы на диске сохранены.")
            )
            self._radar_load_movies()
        return GLib.SOURCE_REMOVE

    def toggle_sidebar(self, _button=None):
        visible = not self.sidebar.get_visible()
        self.sidebar.set_visible(visible)
        self.sidebar_visible = visible
        self.sidebar_toggle_button.set_tooltip_text(
            _("Скрыть боковое меню") if visible else _("Показать боковое меню")
        )
        self._save_state()

    def _apply_system_theme(self):
        settings = getattr(self, "_gtk_settings", None)
        if settings is None:
            return
        dark = False
        interface = getattr(self, "_system_interface_settings", None)
        if interface is not None:
            try:
                dark = interface.get_string("color-scheme") == "prefer-dark"
            except (GLib.Error, TypeError):
                pass
        # GTK 4.18 on Debian 13 exposes this preference on GtkSettings.
        # Do not change the global theme name or force a theme for the desktop.
        prop = settings.find_property("gtk-application-prefer-dark-theme")
        if prop is not None:
            settings.set_property("gtk-application-prefer-dark-theme", dark)

    def _on_system_color_scheme_changed(self, _settings, _key):
        self._apply_system_theme()

    def _hide_sound_window(self, _window):
        self.sound_window.set_visible(False)
        return True

    def navigate(self, _button, key):
        if key == "sound":
            self.sound_window.present()
            if not self.devices and not self._dlna_scan_in_progress:
                self.scan_dlna(None)
            return
        self.view_mode = key if key in ("favorites", "recent", "videos") else "all"
        is_videos = self.view_mode == "videos"
        self.library_stack.set_visible_child_name("videos" if is_videos else "tv")
        # Make previous/next semantics explicit: in the library they switch videos,
        # elsewhere they switch channels. These buttons do not rewind the current file.
        if is_videos:
            self.previous_button.set_label(_("⏮ Пред. видео"))
            self.previous_button.set_tooltip_text(_("Запустить предыдущее видео в списке"))
            self.next_button.set_label(_("След. видео ⏭"))
            self.next_button.set_tooltip_text(_("Запустить следующее видео в списке"))
        else:
            self.previous_button.set_label(_("⏮ Пред. канал"))
            self.previous_button.set_tooltip_text(_("Включить предыдущий канал из текущего списка"))
            self.next_button.set_label(_("След. канал ⏭"))
            self.next_button.set_tooltip_text(_("Включить следующий канал из текущего списка"))
        # Keep the header compact: show only actions relevant to the current view.
        self.import_button.set_visible(not is_videos)
        self.url_button.set_visible(not is_videos)
        self.video_add_button.set_visible(is_videos)
        self.video_refresh_button.set_visible(is_videos)
        self.search.set_placeholder_text(_("Поиск видео…") if is_videos else _("Поиск каналов…"))
        if is_videos:
            self.split.set_position(290)
            self.video_picture.set_content_fit(Gtk.ContentFit.CONTAIN)
            # Switching back from TV should reuse the already scanned library.
            # A fresh recursive scan is performed only on first entry or when
            # the user explicitly presses Refresh / changes a video folder.
            if self._video_library_loaded:
                # The list may already be getting built in the background since
                # startup. Reuse that in-progress build instead of restarting it
                # on the first switch to Videos.
                query = self.search.get_text().strip().casefold()
                if not self._video_rows_building and (
                    not self._video_rows_ready or self._video_rows_query != query
                ):
                    self.populate_video_library()
                else:
                    # Reuse the hidden list prepared during startup; do not
                    # recreate GTK rows on the first switch to Videos.
                    self.visible_channels = list(self._video_preload_visible_videos)
                self._start_thumbnail_scan()
            else:
                self.refresh_video_library()
        else:
            self.split.set_position(340)
            self.populate_channels()
        labels = {"all": "Каналов", "favorites": "Каналов в избранном", "recent": "Недавно просмотрено", "videos": "Видео в библиотеке"}
        self.status.set_text(f"{labels[self.view_mode]}: {len(self.visible_channels)}")

    def confirm_delete_playlist(self, _button):
        if not self.channels and not self.playlist_source and not self.playlist_cache_path.exists():
            self.status.set_text(_("Нет загруженного плейлиста для удаления."))
            return
        dialog = Gtk.MessageDialog(
            transient_for=self.window,
            modal=True,
            message_type=Gtk.MessageType.WARNING,
            buttons=Gtk.ButtonsType.CANCEL,
            text=_("Удалить текущий плейлист?"),
        )
        dialog.set_property(
            "secondary-text",
            _("Плейлист будет удалён из приложения вместе с локальным кешем. Это действие нельзя отменить.")
        )
        dialog.add_button(_("Удалить"), Gtk.ResponseType.ACCEPT)
        dialog.connect("response", self._delete_playlist_response)
        dialog.present()

    def _delete_playlist_response(self, dialog, response):
        dialog.destroy()
        if response != Gtk.ResponseType.ACCEPT:
            return

        self.stop_player()
        self.current_channel = None
        self.channels = []
        self.visible_channels = []
        self.playlist_source = ""
        self.playlist_title = ""

        # Полный сброс пользовательских данных к настройкам по умолчанию.
        self.favorites = set()
        self.recent = []
        self.recent_channels = []
        self.group_order = []
        self._group_expanded = {}
        self.view_mode = "all"
        self.sidebar_visible = True
        self.saved_renderer_location = ""
        self.saved_renderer_udn = ""
        self.saved_renderer_name = ""
        self.sync_volume = True

        self.playlist_label.set_text(_("Плейлист не загружен"))
        if hasattr(self, "sidebar"):
            self.sidebar.set_visible(True)
        if hasattr(self, "sidebar_toggle_button"):
            self.sidebar_toggle_button.set_tooltip_text(_("Скрыть боковое меню"))
        if hasattr(self, "video_title"):
            self.video_title.set_text(_("Нет выбранного канала"))
        if hasattr(self, "video_hint"):
            self.video_hint.set_text(_("Добавьте плейлист, чтобы начать просмотр."))
        if hasattr(self, "video_placeholder"):
            self.video_placeholder.set_visible(True)
        if hasattr(self, "video_picture"):
            self.video_picture.set_paintable(None)

        # Сначала сохраняем пустое состояние: даже если кеш нельзя удалить,
        # приложение не должно автоматически восстановить удалённый плейлист.
        self.populate_channels()
        self._save_state()
        try:
            self.playlist_cache_path.unlink(missing_ok=True)
        except OSError as exc:
            self.status.set_text(_("Плейлист удалён, но не удалось удалить кеш: ") + str(exc))
            return
        self.status.set_text(_("Плейлист удалён."))
    def choose_playlist(self, _button):
        dialog = Gtk.FileChooserNative.new(_("Открыть IPTV-плейлист"), self.window, Gtk.FileChooserAction.OPEN, _("Открыть"), _("Отмена"))
        file_filter = Gtk.FileFilter()
        file_filter.set_name("Плейлисты M3U")
        file_filter.add_pattern("*.m3u")
        file_filter.add_pattern("*.m3u8")
        dialog.add_filter(file_filter)
        dialog.connect("response", self._playlist_file_response)
        dialog.show()

    def _playlist_file_response(self, dialog, response):
        if response == Gtk.ResponseType.ACCEPT:
            file = dialog.get_file()
            if file:
                path = file.get_path()
                if path:
                    try:
                        self.load_playlist(Path(path).read_text(encoding="utf-8-sig", errors="replace"), Path(path).name, source=path)
                    except OSError as exc:
                        self.status.set_text(f"Не удалось открыть плейлист: {exc}")
        dialog.destroy()

    def prompt_playlist_url(self, _button):
        dialog = Gtk.Dialog(title=_("Добавить плейлист по URL"), transient_for=self.window, modal=True)
        dialog.add_button(_("Отмена"), Gtk.ResponseType.CANCEL)
        dialog.add_button(_("Загрузить"), Gtk.ResponseType.ACCEPT)
        dialog.set_default_size(520, 100)
        entry = Gtk.Entry()
        entry.set_placeholder_text(_("https://example.com/playlist.m3u"))
        entry.set_hexpand(True)
        entry.set_margin_top(12)
        entry.set_margin_bottom(12)
        entry.set_margin_start(12)
        entry.set_margin_end(12)
        dialog.get_content_area().append(entry)
        dialog.connect("response", self._playlist_url_response, entry)
        dialog.present()

    def _playlist_url_response(self, dialog, response, entry):
        url = entry.get_text().strip()
        dialog.destroy()
        if response != Gtk.ResponseType.ACCEPT:
            return
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            self.status.set_text("Укажите корректный HTTP/HTTPS URL плейлиста.")
            return
        self.status.set_text("Загрузка плейлиста…")
        threading.Thread(target=self._download_playlist, args=(url,), daemon=True).start()

    def _download_playlist(self, url):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "IDC-TV-Player/0.2"})
            with urllib.request.urlopen(request, timeout=20) as response:
                text = response.read(15 * 1024 * 1024 + 1)
            if len(text) > 15 * 1024 * 1024:
                raise ValueError("Плейлист больше 15 МБ")
            decoded = text.decode("utf-8-sig", errors="replace")
            GLib.idle_add(self.load_playlist, decoded, urlparse(url).hostname or "URL-плейлист", url)
        except Exception as exc:
            GLib.idle_add(self.status.set_text, f"Не удалось загрузить плейлист: {exc}")

    def load_playlist(self, text, title="Плейлист", source=""):
        parsed = parse_m3u(text)
        if not parsed:
            self.status.set_text("В плейлисте не найдено каналов. Проверьте формат M3U и ссылки.")
            return
        self.channels = parsed
        self.playlist_title = title
        self.playlist_source = source or self.playlist_source
        self.playlist_label.set_text(title)
        self.populate_channels()
        try:
            self.playlist_cache_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.playlist_cache_path.with_suffix(".tmp")
            temporary.write_text(text, encoding="utf-8")
            temporary.replace(self.playlist_cache_path)
        except OSError as exc:
            self.status.set_text(f"Плейлист загружен, но кеш не сохранён: {exc}")
        self._save_state()
        self.status.set_text(f"Загружено каналов: {len(parsed)} · плейлист сохранён")


    def _restore_saved_playlist(self):
        """Load the last playlist on startup, then refresh it from its saved source."""
        source = self.playlist_source or ""
        is_url = source.startswith(("http://", "https://"))
        title = self.playlist_title or (
            Path(source).name if source and not is_url else "Последний плейлист"
        )

        # Show the cached playlist immediately, even if the network source is offline.
        try:
            if self.playlist_cache_path.is_file():
                cached = self.playlist_cache_path.read_text(
                    encoding="utf-8-sig", errors="replace"
                )
                self.load_playlist(cached, title, source=source)
        except OSError as exc:
            self.status.set_text(f"Не удалось восстановить кеш плейлиста: {exc}")

        # Refresh a saved URL automatically on every application start.
        if is_url:
            self.status.set_text("Обновление плейлиста из сохранённого URL…")
            threading.Thread(
                target=self._download_playlist, args=(source,), daemon=True
            ).start()
        # For a local playlist, re-read the original file if it still exists.
        elif source:
            try:
                path = Path(source)
                if path.is_file():
                    self.load_playlist(
                        path.read_text(encoding="utf-8-sig", errors="replace"),
                        title,
                        source=source,
                    )
            except OSError as exc:
                self.status.set_text(
                    f"Используется сохранённый плейлист; исходный файл недоступен: {exc}"
                )
        return GLib.SOURCE_REMOVE

    def _scan_saved_dlna_devices(self):
        """Rediscover devices at startup; the previously selected renderer is restored by its description URL."""
        if self.window and self.window.get_visible():
            self.scan_dlna(None)
        return GLib.SOURCE_REMOVE

    def populate_channels(self):
        if self.view_mode == "videos":
            self.populate_video_library()
            return
        query = self.search.get_text().strip().casefold() if hasattr(self, "search") else ""
        # TV/channel rows include many GTK widgets and logos. Keep the existing
        # widget tree when returning from the video library if the channel view
        # data and filters have not changed.
        channel_signature = tuple(
            (c.name, c.url, c.group, c.logo) for c in self.channels
        )
        cache_key = (
            self.view_mode, query, channel_signature,
            tuple(sorted(self.favorites)), tuple(self.recent),
            tuple((item.get("name"), item.get("url"), item.get("group"), item.get("logo"))
                  for item in self.recent_channels),
            tuple(self.group_order),
            tuple(sorted(getattr(self, "_group_expanded", {}).items())),
        )
        if getattr(self, "_channel_view_cache_key", None) == cache_key:
            # The TV list remains mounted in its own stack page while videos are
            # shown, so returning to TV requires no row rebuild or widget churn.
            # Restore the TV candidates too: populate_video_library() replaces
            # visible_channels with the video list while the TV page is hidden.
            self.visible_channels = list(getattr(self, "_channel_view_visible_channels", self.channels))
            return
        while row := self.channel_list.get_row_at_index(0):
            self.channel_list.remove(row)
        by_url = {c.url: c for c in self.channels}
        if self.view_mode == "recent":
            candidates = [Channel(item.get("name") or item.get("url", "Канал"), item.get("url", ""), item.get("group", "Без категории"), item.get("logo", "")) for item in self.recent_channels if item.get("url")]
            known = {c.url for c in candidates}
            candidates.extend(by_url[url] for url in self.recent if url in by_url and url not in known)
        else:
            candidates = self.channels
        base_candidates = [
            channel for channel in candidates
            if (not query or query in channel.name.casefold() or query in channel.group.casefold())
            and (self.view_mode != "favorites" or channel.url in self.favorites)
        ]
        self.visible_channels = sorted(
            base_candidates,
            key=lambda channel: ((channel.group or "Без категории").casefold(), channel.name.casefold()),
        )
        self._channel_rows = {}
        grouped = {}
        for channel in self.visible_channels:
            group_name = (channel.group or "Без категории").strip() or "Без категории"
            grouped.setdefault(group_name, []).append(channel)

        available_groups = list(grouped)
        # Keep saved groups even when search/favorites temporarily hide them.
        ordered_groups = [name for name in self.group_order if name in grouped]
        new_groups = sorted((name for name in available_groups if name not in self.group_order), key=str.casefold)
        ordered_groups.extend(name for name in available_groups if name not in ordered_groups and name not in new_groups)
        ordered_groups.extend(new_groups)
        self.group_order.extend(name for name in new_groups if name not in self.group_order)
        if new_groups:
            self._save_state()

        for group_name in ordered_groups:
            channels = grouped[group_name]
            header_row = Gtk.ListBoxRow()
            header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            header_box.set_margin_top(5)
            header_box.set_margin_bottom(5)
            header_box.set_margin_start(8)
            header_box.set_margin_end(8)
            # Separate drag handle keeps the group toggle easy to click.
            drag_handle = Gtk.Label(label="⠿")
            drag_handle.set_tooltip_text(_("Перетащите группу на другую группу"))
            drag_handle.set_margin_start(3)
            drag_handle.set_margin_end(2)
            header_box.append(drag_handle)

            toggle = Gtk.Button()
            toggle.set_has_frame(False)
            toggle.set_hexpand(True)
            toggle.set_halign(Gtk.Align.FILL)
            expanded = self._group_expanded.get(group_name, True) if hasattr(self, "_group_expanded") else True
            arrow = "▾" if expanded else "▸"
            toggle_label = Gtk.Label()
            toggle_label.set_halign(Gtk.Align.START)
            toggle_label.set_hexpand(True)
            toggle_label.set_markup(f"<b>{escape(arrow + '  ' + group_name)}</b>")
            toggle.set_child(toggle_label)
            count = Gtk.Label(label=str(len(channels)))
            count.add_css_class("dim-label")
            header_box.append(toggle)
            header_box.append(count)
            header_row.set_child(header_box)
            header_row.group_name = group_name
            header_row.is_group_header = True
            self.channel_list.append(header_row)

            # Drag from the dedicated handle and drop directly on another group header.
            drag_source = Gtk.DragSource.new()
            drag_source.set_actions(Gdk.DragAction.MOVE)
            drag_source.connect(
                "prepare",
                lambda _source, _x, _y, name=group_name: Gdk.ContentProvider.new_for_value(name),
            )
            drag_handle.add_controller(drag_source)
            drop_target = Gtk.DropTarget.new(str, Gdk.DragAction.MOVE)
            drop_target.connect("drop", self._drop_group_on_header, group_name)
            header_row.add_controller(drop_target)

            channel_rows = []
            for channel in channels:
                row = Gtk.ListBoxRow()
                row_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
                row_box.set_margin_top(4)
                row_box.set_margin_bottom(4)
                row_box.set_margin_start(9)
                row_box.set_margin_end(9)
                logo_image = Gtk.Image.new_from_icon_name("video-x-generic")
                logo_image.set_pixel_size(128)
                logo_image.set_size_request(160, 144)
                logo_image.set_valign(Gtk.Align.CENTER)
                labels_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
                labels_box.set_hexpand(True)
                label = Gtk.Label()
                label.set_markup("<b>" + GLib.markup_escape_text(channel.name) + "</b>")
                label.set_halign(Gtk.Align.START)
                label.set_ellipsize(3)
                group_label = Gtk.Label(label=group_name)
                group_label.add_css_class("dim-label")
                group_label.set_halign(Gtk.Align.START)
                labels_box.append(label)
                labels_box.append(group_label)
                row_box.append(logo_image)
                row_box.append(labels_box)
                row.set_child(row_box)
                row.channel = channel
                row.logo_image = logo_image
                row.group_name = group_name
                self.channel_list.append(row)
                channel_rows.append(row)
                self._channel_rows[channel.url] = row
                self._load_channel_logo(channel, logo_image)

            if not expanded:
                for channel_row in channel_rows:
                    channel_row.set_visible(False)

            def toggle_group(_button, name=group_name, rows=channel_rows, button=toggle):
                if not hasattr(self, "_group_expanded"):
                    self._group_expanded = {}
                now_expanded = not self._group_expanded.get(name, True)
                self._group_expanded[name] = now_expanded
                label = button.get_child()
                if isinstance(label, Gtk.Label):
                    arrow = "▾  " if now_expanded else "▸  "
                    label.set_markup(f"<b>{escape(arrow + name)}</b>")
                for channel_row in rows:
                    channel_row.set_visible(now_expanded)
                self._save_state()

            toggle.connect("clicked", toggle_group)

        self._channel_view_cache_key = cache_key
        self._channel_view_visible_channels = list(self.visible_channels)
        self._channel_view_rows = []
        index = 0
        while True:
            cached_row = self.channel_list.get_row_at_index(index)
            if cached_row is None:
                break
            self._channel_view_rows.append(cached_row)
            index += 1

    def _drop_group_on_header(self, _target, dragged_name, _x, _y, target_name):
        """Move a dragged group before the target group and persist its position."""
        if not isinstance(dragged_name, str) or dragged_name == target_name:
            return False
        groups = list(self.group_order)
        if dragged_name not in groups or target_name not in groups:
            return False
        groups.remove(dragged_name)
        groups.insert(groups.index(target_name), dragged_name)
        self.group_order = groups
        self._save_state()
        self.populate_channels()
        return True

    def _update_channel_info(self, channel):
        self.channel_info_title.set_text(channel.name)
        # Restore the fallback icon immediately, then load the channel logo
        # asynchronously. Missing artwork must never leave this area blank.
        self.channel_info_logo.set_from_icon_name("video-x-generic")
        self.channel_info_logo.set_pixel_size(36)
        self._load_channel_logo(channel, self.channel_info_logo)

    def _load_channel_logo(self, channel, image):
        """Fetch and decode logos off the GTK thread with a small worker pool."""
        logo = (channel.logo or "").strip()
        if not logo:
            return
        source = self.playlist_source or ""
        if source.startswith(("http://", "https://")):
            logo = urljoin(source, logo)
        if logo.startswith("file://"):
            logo = logo[7:]
        if not logo.startswith(("http://", "https://")):
            # Local files can be large too, so decode and scale them off-thread.
            if Path(logo).is_file():
                self._logo_executor.submit(self._decode_logo, logo, image)
            return
        cache_dir = Path.home() / ".cache" / "idctv-pley" / "logos"
        cache_key = hashlib.sha256(logo.encode("utf-8")).hexdigest()
        suffix = Path(urlparse(logo).path).suffix.lower()
        if suffix not in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"):
            suffix = ".img"
        cached = cache_dir / (cache_key + suffix)
        self._logo_executor.submit(self._download_and_decode_logo, logo, cached, image)

    def _download_and_decode_logo(self, url, cached, image):
        try:
            if not cached.is_file():
                cached.parent.mkdir(parents=True, exist_ok=True)
                request = urllib.request.Request(
                    url, headers={"User-Agent": "Mozilla/5.0 IDC-TV-Player"}
                )
                with urllib.request.urlopen(request, timeout=8) as response:
                    data = response.read(3 * 1024 * 1024 + 1)
                if not data or len(data) > 3 * 1024 * 1024:
                    return
                temporary = cached.with_suffix(cached.suffix + ".tmp")
                temporary.write_bytes(data)
                temporary.replace(cached)
            self._decode_logo(str(cached), image)
        except Exception:
            # A broken or unavailable logo must never block playback.
            pass

    def _decode_logo(self, path, image):
        try:
            # Scaling before handing the image to GTK avoids decoding full-size
            # channel artwork on the UI thread.
            pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, 112, 68, True)
            if pixbuf:
                GLib.idle_add(self._set_logo_pixbuf, image, pixbuf)
        except Exception:
            pass

    @staticmethod
    def _set_logo_pixbuf(image, pixbuf):
        try:
            image.set_from_pixbuf(pixbuf)
        except Exception:
            pass
        return GLib.SOURCE_REMOVE

    def _row_activated(self, _list, row):
        self.current_channel = getattr(row, "channel", None)
        self.play_selected()

    def open_network_folders_dialog(self, _button=None):
        dialog = Gtk.Dialog(title=_("Сетевые папки и авторизация"), transient_for=self.window, modal=True)
        dialog.set_default_size(620, 440)
        dialog.add_button(_("Закрыть"), Gtk.ResponseType.CLOSE)
        content = dialog.get_content_area()
        content.set_spacing(10)
        content.set_margin_top(12)
        content.set_margin_bottom(12)
        content.set_margin_start(12)
        content.set_margin_end(12)

        intro = Gtk.Label(label=_("Введите адрес сетевой папки. SMB: smb://сервер/ресурс; SFTP: sftp://сервер/путь; WebDAV: davs://сервер/путь. При необходимости появится системный запрос логина и пароля."))
        intro.set_wrap(True)
        intro.set_xalign(0)
        content.append(intro)

        address = Gtk.Entry()
        address.set_placeholder_text("smb://192.168.1.10/Video")
        address.set_hexpand(True)
        content.append(address)

        folders_label = Gtk.Label(label=_("Добавленные папки:"))
        folders_label.set_xalign(0)
        content.append(folders_label)
        folders_list = Gtk.ListBox()
        folders_list.set_selection_mode(Gtk.SelectionMode.NONE)
        folders_scroll = Gtk.ScrolledWindow()
        folders_scroll.set_min_content_height(130)
        folders_scroll.set_vexpand(True)
        folders_scroll.set_child(folders_list)
        content.append(folders_scroll)

        def remove_folder(folder):
            self.video_folders = [item for item in self.video_folders if item != folder]
            self.video_folder_uris.pop(folder, None)
            self._save_state()
            rebuild_folders()
            self.refresh_video_library()

        def rebuild_folders():
            child = folders_list.get_first_child()
            while child:
                next_child = child.get_next_sibling()
                folders_list.remove(child)
                child = next_child
            if not self.video_folders:
                folders_list.append(Gtk.Label(label=_("Сетевые и локальные папки ещё не добавлены.")))
                return
            for folder in self.video_folders:
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                row.set_margin_top(4)
                row.set_margin_bottom(4)
                row.set_margin_start(6)
                row.set_margin_end(6)
                label = Gtk.Label(label=self.video_folder_uris.get(folder, folder))
                label.set_xalign(0)
                label.set_ellipsize(3)
                label.set_hexpand(True)
                row.append(label)
                remove = Gtk.Button(label=_("Удалить"))
                remove.add_css_class("destructive-action")
                remove.connect("clicked", lambda _b, path=folder: remove_folder(path))
                row.append(remove)
                folders_list.append(row)

        connect_button = Gtk.Button(label=_("Подключить сетевой адрес"))

        def connect_address(_button=None):
            remote_uri = address.get_text().strip()
            parsed = urlparse(remote_uri)
            supported = {"smb", "sftp", "ftp", "dav", "davs", "afp", "nfs"}
            if parsed.scheme.lower() not in supported or not parsed.netloc:
                self.status.set_text(_("Укажите корректный адрес: smb://, sftp://, ftp://, dav://, davs://, afp:// или nfs://"))
                return
            connect_button.set_sensitive(False)
            self.status.set_text(_("Подключение сетевой папки…"))
            file = Gio.File.new_for_uri(remote_uri)
            operation = Gtk.MountOperation.new(self.window)

            def finished(source, result, _data=None):
                try:
                    source.mount_enclosing_volume_finish(result)
                except GLib.Error:
                    pass
                local_path = source.get_path()
                if not local_path:
                    try:
                        mount = source.find_enclosing_mount(None)
                        root = mount.get_root() if mount else None
                        local_path = root.get_path() if root else None
                    except GLib.Error:
                        local_path = None
                # Avoid os.path.isdir() in this GTK callback: GVfs may block
                # while a remote server wakes up.
                if local_path:
                    local_path = os.path.abspath(local_path)
                    if local_path not in self.video_folders:
                        self.video_folders.append(local_path)
                        self.video_folders.sort(key=str.casefold)
                    self.video_folder_uris[local_path] = remote_uri
                    self._save_state()
                    rebuild_folders()
                    self._video_mount_retry_count = 0
                    self.refresh_video_library()
                    self.status.set_text(_("Сетевая папка подключена."))
                else:
                    self.status.set_text(_("Не удалось получить локальный путь GVfs. Проверьте адрес и установленный GVfs-бэкенд."))
                connect_button.set_sensitive(True)

            try:
                file.mount_enclosing_volume(Gio.MountMountFlags.NONE, operation, None, finished, None)
            except Exception as exc:
                connect_button.set_sensitive(True)
                self.status.set_text(_("Не удалось начать подключение: ") + str(exc))

        connect_button.connect("clicked", connect_address)
        content.append(connect_button)
        rebuild_folders()
        dialog.connect("response", lambda dlg, _response: dlg.destroy())
        dialog.present()

    def choose_video_folder(self, _button=None):
        chooser = Gtk.FileChooserNative.new(
            _("Выберите папку с фильмами и видео"),
            self.window,
            Gtk.FileChooserAction.SELECT_FOLDER,
            _("Добавить папку"),
            _("Отмена"),
        )
        chooser.connect("response", self._video_folder_response)
        chooser.show()

    def _video_folder_response(self, chooser, response):
        if response == Gtk.ResponseType.ACCEPT:
            selected = chooser.get_file()
            folder = selected.get_path() if selected else None
            uri = selected.get_uri() if selected else ""
            if folder:
                folder = os.path.abspath(folder)
                if folder not in self.video_folders:
                    self.video_folders.append(folder)
                    self.video_folders.sort(key=str.casefold)
                if uri.startswith(("smb://", "sftp://", "ftp://", "dav://", "davs://", "afp://", "nfs://")):
                    self.video_folder_uris[folder] = uri
                self._save_state()
                self._video_mount_retry_count = 0
                self.refresh_video_library()
        chooser.destroy()

    def _read_video_metadata(self, video_path):
        """Read common local poster/fanart names and small NFO/XML sidecars."""
        folder = video_path.parent
        stem = video_path.stem
        metadata = {}

        for sidecar in (video_path.with_suffix(".nfo"), video_path.with_suffix(".xml")):
            if not sidecar.is_file():
                continue
            try:
                if sidecar.stat().st_size > 2 * 1024 * 1024:
                    continue
                root = ET.parse(sidecar).getroot()
                values = {}
                for element in root.iter():
                    key = element.tag.rsplit("}", 1)[-1].casefold()
                    value = (element.text or "").strip()
                    if value and key not in values:
                        values[key] = value
                metadata["title"] = values.get("title") or metadata.get("title")
                metadata["genre"] = values.get("genre") or values.get("genres") or metadata.get("genre")
                metadata["description"] = (values.get("description") or values.get("plot")
                                           or values.get("outline") or metadata.get("description"))
                metadata["length"] = (values.get("length") or values.get("runtime")
                                      or values.get("duration") or metadata.get("length"))
                if metadata.get("length"):
                    try:
                        metadata["length"] = str(int(float(metadata["length"])))
                    except (ValueError, TypeError):
                        pass
            except (OSError, ET.ParseError, ValueError):
                continue

        def first_image(names):
            for name in names:
                candidate = folder / name
                if candidate.is_file() and candidate.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                    return str(candidate)
            return ""

        metadata["poster"] = first_image((
            f"{stem}-poster.jpg", f"{stem}.jpg", f"{stem}.png",
            "poster.jpg", "poster.png", "folder.jpg", "cover.jpg", "cover.png",
        ))
        metadata["fanart"] = first_image((
            f"{stem}-fanart.jpg", "fanart.jpg", "backdrop.jpg", "background.jpg",
        ))
        return metadata

    def refresh_video_library(self, _button=None):
        """Mount supported GVfs network folders with native authentication, then scan."""
        if self._video_scan_running:
            return
        # Explicit refresh may include newly added/changed files: allow their
        # thumbnails to be checked again. Ordinary view switches never reset it.
        self._thumbnail_processed_urls.clear()
        self._video_scan_running = True
        if hasattr(self, "status"):
            self.status.set_text(_("Подключение сетевых папок…"))
        if hasattr(self, "video_refresh_button"):
            self.video_refresh_button.set_sensitive(False)

        folders = list(self.video_folders)
        # Gio/GVfs supports authentication dialogs for installed network backends.
        # Credentials can be saved by GVfs in the desktop keyring; never store
        # passwords in the application's state file or embed them in saved URIs.
        mount_uris = []
        for folder in folders:
            remote_uri = self.video_folder_uris.get(folder, "")
            if not remote_uri or not remote_uri.startswith(("smb://", "sftp://", "ftp://", "dav://", "davs://", "afp://", "nfs://")):
                continue
            try:
                parsed_remote = urlparse(remote_uri)
                if not parsed_remote.netloc:
                    continue
                # Pass the selected URI to GVfs: mount_enclosing_volume() resolves
                # the appropriate share/root for SMB, SFTP, FTP, WebDAV, AFP or NFS.
                # Do not truncate paths to the first component: WebDAV and SFTP
                # endpoints can use a configured path as part of the mount URL.
                if remote_uri not in mount_uris:
                    mount_uris.append(remote_uri)
            except (ValueError, TypeError):
                continue

        def mount_next(index):
            if index >= len(mount_uris):
                self._start_video_scan(folders)
                return
            try:
                mount_file = Gio.File.new_for_uri(mount_uris[index])
                mount_operation = Gtk.MountOperation.new(self.window)
                mount_file.mount_enclosing_volume(
                    Gio.MountMountFlags.NONE,
                    mount_operation,
                    None,
                    lambda source, result, _data=None: mount_finished(source, result, index),
                    None,
                )
            except Exception:
                # A failed network mount should not prevent local folders from scanning.
                mount_next(index + 1)

        def mount_finished(source, result, index):
            try:
                source.mount_enclosing_volume_finish(result)
            except GLib.Error:
                # Includes unavailable servers and already-mounted shares.
                # The scan/retry logic handles network paths that remain unavailable.
                pass
            mount_next(index + 1)

        mount_next(0)

    def _start_video_scan(self, folders):
        extensions = {".3gp", ".avi", ".flv", ".m2ts", ".m4v", ".mkv", ".mov",
                      ".mp4", ".mpeg", ".mpg", ".mts", ".ogv", ".ts", ".webm", ".wmv"}

        def worker():
            found = {}
            unavailable = []
            try:
                for folder in folders:
                    # GVfs checks can block when a remote server is unavailable.
                    # Keep filesystem access off GTK's main thread.
                    if not os.path.isdir(folder):
                        unavailable.append(folder)
                        continue
                    for root, dirs, files in os.walk(folder, followlinks=False):
                        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
                        for filename in files:
                            path = os.path.join(root, filename)
                            if os.path.splitext(filename)[1].lower() not in extensions:
                                continue
                            try:
                                if not os.path.isfile(path):
                                    continue
                                stat = os.stat(path)
                            except OSError:
                                continue
                            uri = Path(path).resolve().as_uri()
                            size_mb = stat.st_size / (1024 * 1024)
                            parent_path = Path(path).parent
                            parent = parent_path.name or folder
                            metadata = self._read_video_metadata(Path(path))
                            video = Channel(
                                name=metadata.get("title") or os.path.splitext(filename)[0],
                                url=uri,
                                group=parent,
                                description=metadata.get("description") or f"{size_mb:.0f} МБ · {parent_path}",
                            )
                            video.genre = metadata.get("genre", "")
                            video.length_minutes = metadata.get("length", "")
                            video.poster_path = metadata.get("poster", "")
                            video.fanart_path = metadata.get("fanart", "")
                            found[uri] = video
                GLib.idle_add(self._finish_video_scan, found, None, unavailable)
            except Exception as exc:
                GLib.idle_add(self._finish_video_scan, found, str(exc), unavailable)

        threading.Thread(target=worker, daemon=True, name="idctv-video-library-scan").start()

    def _finish_video_scan(self, found, error=None, unavailable=None):
        self._video_scan_running = False
        if hasattr(self, "video_refresh_button"):
            self.video_refresh_button.set_sensitive(True)
        # Availability was checked by the worker; never stat SMB/GVfs paths
        # from GTK's main thread, because a stalled server can freeze the window.
        unavailable = unavailable or []
        if not found and unavailable and self._video_mount_retry_count < 12:
            self._video_mount_retry_count += 1
            if hasattr(self, "status"):
                self.status.set_text(_("Ожидание подключения сетевой папки… повторная попытка %(n)d/12") % {"n": self._video_mount_retry_count})
            GLib.timeout_add_seconds(5, self.refresh_video_library)
            return GLib.SOURCE_REMOVE
        if found or not unavailable or not self.library_videos:
            self.library_videos = sorted(found.values(), key=lambda item: item.name.casefold())
            self._save_video_library_cache()
        self._video_library_loaded = True
        if error:
            self.status.set_text(_("Ошибка сканирования видеотеки: ") + error)
        else:
            self.status.set_text(f"Видеотека обновлена: {len(self.library_videos)} файлов")
        # Prepare the hidden video list during startup too, so the first click
        # only reveals an already populated view instead of creating every row.
        self.populate_video_library()
        # Poster extraction can be CPU- and disk-heavy, especially over SMB.
        # Defer it until the library scan and initial UI layout have settled.
        GLib.timeout_add_seconds(4, self._start_thumbnail_scan)
        return GLib.SOURCE_REMOVE

    def populate_video_library(self):
        """Rebuild the video list in small batches to keep GTK responsive."""
        # Keep references to detached TV rows so navigate() can reattach
        # them instantly when returning from the video library.
        self._video_list_generation += 1
        generation = self._video_list_generation
        self._video_rows_building = True
        self._video_rows_ready = False
        if self.view_mode != "videos" and self._video_preload_saved_visible is None:
            self._video_preload_saved_visible = list(self.visible_channels)
        while row := self.video_list.get_row_at_index(0):
            self.video_list.remove(row)
        query = self.search.get_text().strip().casefold()
        self._video_rows_query = query
        recent_order = {item.get("url"): index for index, item in enumerate(self.video_recent)}
        videos = [
            item for item in self.library_videos
            if not query or query in item.name.casefold() or query in item.group.casefold()
            or query in item.description.casefold()
        ]
        videos.sort(key=lambda item: (0, recent_order[item.url]) if item.url in recent_order else (1, item.name.casefold()))
        self._video_preload_visible_videos = videos
        if self.view_mode == "videos":
            self.visible_channels = videos
        self._video_rows = {}
        self._append_video_rows_batch(videos, 0, generation)

    def _append_video_rows_batch(self, videos, start, generation):
        if generation != self._video_list_generation:
            return GLib.SOURCE_REMOVE
        end = min(start + 30, len(videos))
        for video in videos[start:end]:
            cached = self._video_row_widgets.get(video.url)
            if cached:
                # Reattach the existing GTK row instead of recreating its
                # widgets and decoding its poster on every TV/video switch.
                row, icon = cached
                row.channel = video
            else:
                row = Gtk.ListBoxRow()
                box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
                box.set_margin_top(6)
                box.set_margin_bottom(6)
                box.set_margin_start(9)
                box.set_margin_end(9)
                icon = Gtk.Image.new_from_icon_name("video-x-generic")
                # Larger movie posters in the video library (2× previous size).
                icon.set_pixel_size(80)
                icon.set_size_request(224, 136)
                icon.set_valign(Gtk.Align.CENTER)
                poster = getattr(video, "poster_path", "")
                if poster:
                    # Never decode a potentially large poster on GTK's main thread.
                    # Scale it in the existing background pool so list construction
                    # stays responsive even when artwork lives on a slow SMB share.
                    self._logo_executor.submit(self._decode_video_poster, poster, icon)
                labels = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
                labels.set_hexpand(True)
                title = Gtk.Label()
                title.set_markup("<b>" + GLib.markup_escape_text(video.name) + "</b>")
                title.set_halign(Gtk.Align.START)
                title.set_ellipsize(3)
                subtitle_text = " · ".join(part for part in (
                    video.genre,
                    (str(video.length_minutes) + _(" мин.")) if video.length_minutes else "",
                    video.group,
                ) if part)
                subtitle = Gtk.Label(label=subtitle_text)
                subtitle.add_css_class("dim-label")
                subtitle.set_halign(Gtk.Align.START)
                subtitle.set_ellipsize(3)
                labels.append(title)
                labels.append(subtitle)
                box.append(icon)
                box.append(labels)
                row.set_child(box)
                row.channel = video
                self._video_row_widgets[video.url] = (row, icon)
            self._video_rows[video.url] = icon
            self.video_list.append(row)

        if end < len(videos):
            GLib.timeout_add(1, self._append_video_rows_batch, videos, end, generation)
            return GLib.SOURCE_REMOVE

        self._video_rows_building = False
        self._video_rows_ready = True
        if self.view_mode == "videos":
            self.status.set_text(f"Видеотека: {len(videos)} из {len(self.library_videos)} видео · папок: {len(self.video_folders)}")
            if not self.video_folders:
                self.video_hint.set_text(_("Добавьте папку кнопкой «＋ Папка видео», чтобы создать локальную видеотеку."))
            elif not self.library_videos:
                self.video_hint.set_text(_("В выбранных папках видеофайлы не найдены. Проверьте папки и нажмите «Обновить видео»."))
            self._save_state()
        elif self._video_preload_saved_visible is not None:
            # Background preparation must not replace the TV channel selection.
            self.visible_channels = self._video_preload_saved_visible
        self._video_preload_saved_visible = None
        return GLib.SOURCE_REMOVE

    def _start_thumbnail_scan(self):
        if self._thumbnail_scan_running or not self.library_videos or not shutil.which("ffmpeg"):
            return
        self._thumbnail_scan_running = True

        def make_thumbnail(video, cache_dir):
            if not video.url.startswith("file://"):
                return None
            try:
                path = Path(urllib.request.url2pathname(urlparse(video.url).path))
                if not path.is_file():
                    return None
                existing_poster = getattr(video, "poster_path", "")
                if existing_poster and os.path.isfile(existing_poster):
                    return (video.url, existing_poster)
                key = hashlib.sha256(f"{video.url}:{path.stat().st_mtime_ns}".encode("utf-8")).hexdigest()
                poster = cache_dir / f"{key}.jpg"
                if not poster.is_file():
                    temp = cache_dir / f"{key}.tmp.jpg"
                    result = subprocess.run(
                        ["nice", "-n", "10", "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
                         "-threads", "1", "-ss", "00:00:03", "-i", str(path), "-frames:v", "1",
                         "-vf", "scale=180:110:force_original_aspect_ratio=decrease",
                         "-y", str(temp)],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        timeout=8, check=False,
                    )
                    if result.returncode != 0 or not temp.is_file() or temp.stat().st_size == 0:
                        temp.unlink(missing_ok=True)
                        return None
                    temp.replace(poster)
                video.poster_path = str(poster)
                # Persist generated poster paths so subsequent launches can reuse
                # the thumbnail without probing the source video again.
                return (video.url, str(poster))
            except (OSError, ValueError, subprocess.TimeoutExpired):
                return None

        def worker():
            try:
                cache_dir = Path.home() / ".cache" / "idctv-pley" / "posters"
                cache_dir.mkdir(parents=True, exist_ok=True)
                # Skip files already handled during this library session. Without
                # this guard, every TV/video switch schedules a worker for every file
                # and performs repeated filesystem checks on network shares.
                videos = [item for item in self.library_videos
                          if item.url not in self._thumbnail_processed_urls]
                if not videos:
                    return
                # Prefer the current view, then process only a small batch. A full
                # SMB library can contain hundreds of files; probing all of them
                # at startup competes with video playback and delays cover display.
                visible_urls = {item.url for item in self.visible_channels} if self.view_mode == "videos" else set()
                videos.sort(key=lambda item: 0 if item.url in visible_urls else 1)
                videos = videos[:12]
                self._thumbnail_processed_urls.update(item.url for item in videos)
                # Use one low-priority FFmpeg process at a time. This limits CPU,
                # disk and SMB bandwidth while still filling the first covers.
                for video in videos:
                    try:
                        result = make_thumbnail(video, cache_dir)
                    except Exception:
                        result = None
                    if result:
                        GLib.idle_add(self._update_video_thumbnail, result[0], result[1])
            finally:
                self._thumbnail_scan_running = False

        threading.Thread(target=worker, daemon=True, name="idctv-thumbnail-scan").start()

    def _decode_video_poster(self, path, image):
        """Decode and scale cached video artwork off the GTK thread."""
        try:
            pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, 180, 110, True)
            if pixbuf:
                GLib.idle_add(self._set_logo_pixbuf, image, pixbuf)
        except Exception:
            pass

    def _update_video_thumbnail(self, uri, path):
        image = self._video_rows.get(uri)
        if image:
            self._logo_executor.submit(self._decode_video_poster, path, image)
        if self.current_channel and self.current_channel.url == uri:
            self._logo_executor.submit(self._decode_video_poster, path, self.channel_info_logo)
        # Save poster-cache updates occasionally via the same atomic cache writer.
        self._save_video_library_cache()
        return GLib.SOURCE_REMOVE

    def _remember_video(self, channel):
        self.video_recent = [
            {"url": channel.url, "name": channel.name, "group": channel.group}
        ] + [item for item in self.video_recent if item.get("url") != channel.url]
        self.video_recent = self.video_recent[:100]
        self._save_state()

    def play_adjacent_channel(self, direction):
        """Play previous/next channel, wrapping at either end of the visible list."""
        candidates = self.visible_channels or self.channels
        if not candidates:
            self.status.set_text("Сначала загрузите плейлист.")
            return
        current_url = self.current_channel.url if self.current_channel else None
        if current_url is None:
            active_list = self.video_list if self.view_mode == "videos" else self.channel_list
            row = active_list.get_selected_row()
            selected = getattr(row, "channel", None) if row else None
            current_url = selected.url if selected else None
        index = next((i for i, channel in enumerate(candidates) if channel.url == current_url), -1)
        if index < 0:
            index = 0 if direction > 0 else len(candidates) - 1
        else:
            index = (index + direction) % len(candidates)
        channel = candidates[index]
        self.current_channel = channel
        row = getattr(self, "_channel_rows", {}).get(channel.url)
        if row is None and self.view_mode == "videos":
            # Video rows are not stored in _channel_rows; locate the actual
            # Gtk.ListBoxRow so play_selected() doesn't reuse the old selection.
            index = 0
            while True:
                candidate_row = self.video_list.get_row_at_index(index)
                if candidate_row is None:
                    break
                candidate = getattr(candidate_row, "channel", None)
                if candidate and candidate.url == channel.url:
                    row = candidate_row
                    break
                index += 1
        if row:
            row.set_visible(True)
            (self.video_list if self.view_mode == "videos" else self.channel_list).select_row(row)
        self.play_selected()
        # Starting a new MPV item can move keyboard focus away from the video
        # surface. Restore it so repeated Left/Right presses keep switching.
        if getattr(self, "mpv_area", None):
            GLib.idle_add(self._restore_player_keyboard_focus)
        
    def _restore_player_keyboard_focus(self):
        if getattr(self, "mpv_area", None) and self.mpv_area.get_visible():
            self.mpv_area.grab_focus()
        return GLib.SOURCE_REMOVE

    def _video_clicked(self, _gesture, n_press, _x, _y):
        if n_press == 2:
            self.toggle_fullscreen()

    def toggle_fullscreen(self):
        """Fullscreen the existing application window without reparenting GLArea.

        Moving Gtk.GLArea to another Gtk.Window unrealizes its OpenGL surface.
        The old implementation then destroyed libmpv's render context, which
        could leave audio playing while the video froze. Keep the GLArea in its
        original widget tree and fullscreen the main window instead.
        """
        if not self.window:
            return
        if self.is_fullscreen:
            self._leave_fullscreen()
            return

        # Keep the MPV GLArea in the same widget hierarchy, but hide all
        # surrounding UI so the video itself gets the whole fullscreen area.
        widgets = [
            getattr(self, "sidebar", None),
            getattr(self, "channel_scroll", None),
            getattr(self, "channel_info", None),
            getattr(self, "player_controls", None),
            getattr(self, "search", None),
            getattr(self, "status", None),
            getattr(self, "headerbar", None),
        ]
        self._fullscreen_saved_visibility = [
            (widget, widget.get_visible()) for widget in widgets if widget is not None
        ]
        # Remove the normal layout's padding in fullscreen so the video reaches
        # every edge instead of leaving a bright GTK-themed frame.
        self._fullscreen_saved_margins = []
        for widget in (getattr(self, "outer", None), getattr(self, "main", None),
                       getattr(self, "content", None), getattr(self, "right_panel", None),
                       getattr(self, "video_area", None)):
            if widget is not None:
                self._fullscreen_saved_margins.append((
                    widget, widget.get_margin_top(), widget.get_margin_bottom(),
                    widget.get_margin_start(), widget.get_margin_end()
                ))
                widget.set_margin_top(0)
                widget.set_margin_bottom(0)
                widget.set_margin_start(0)
                widget.set_margin_end(0)
        self.window.add_css_class("fullscreen-video")
        if not getattr(self, "_fullscreen_css_installed", False):
            provider = Gtk.CssProvider()
            provider.load_from_data(b"""
                window.fullscreen-video,
                window.fullscreen-video notebook,
                window.fullscreen-video notebook > stack,
                window.fullscreen-video notebook > stack > box,
                window.fullscreen-video .video-surface,
                window.fullscreen-video paned,
                window.fullscreen-video box,
                window.fullscreen-video glarea,
                window.fullscreen-video picture {
                    background-color: #000000;
                    border: 0;
                    box-shadow: none;
                    outline: 0;
                    padding: 0;
                }
            """)
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(), provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )
            self._fullscreen_css_provider = provider
            self._fullscreen_css_installed = True
        for widget, _was_visible in self._fullscreen_saved_visibility:
            widget.set_visible(False)
        if hasattr(self, "main_notebook"):
            self._fullscreen_saved_tabs = self.main_notebook.get_show_tabs()
            self.main_notebook.set_show_tabs(False)
        self.is_fullscreen = True
        self.seek_row.set_visible(True)
        self._fullscreen_seek_visible = True
        self.window.fullscreen()
        self.window.present()
        # Start the initial timer after GTK has entered fullscreen, not during
        # the transition when layout changes can generate extra motion events.
        GLib.idle_add(self._schedule_fullscreen_seek_hide)
        if hasattr(self, "mpv_area"):
            self.mpv_area.grab_focus()
        if hasattr(self, "video_area"):
            self.video_area.set_hexpand(True)
            self.video_area.set_vexpand(True)
        GLib.idle_add(self._fullscreen_resize_video)

    def _fullscreen_close_requested(self, _window):
        self._leave_fullscreen()
        return True

    def _main_close_requested(self, _window):
        GLib.idle_add(self._finish_main_close)
        return True

    def _finish_main_close(self):
        fullscreen_window = self.fullscreen_window
        if fullscreen_window:
            fullscreen_window.set_child(None)
            self.fullscreen_window = None
            fullscreen_window.destroy()
        self.is_fullscreen = False
        self.stop_player()
        sound_window = getattr(self, "sound_window", None)
        if sound_window:
            self.sound_window = None
            sound_window.destroy()
        window = self.window
        self.window = None
        if window:
            window.destroy()
        self.quit()
        return GLib.SOURCE_REMOVE

    def _player_key_pressed(self, _controller, keyval, _keycode, _state):
        focus = self.window.get_focus() if self.window else None
        if isinstance(focus, (Gtk.Entry, Gtk.TextView, Gtk.SearchEntry)):
            return False
        has_item = self.current_channel is not None or self.view_mode == "videos"
        # Space toggles pause/play both for TV and local video playback.
        if keyval == 32 and has_item:
            self.toggle_player_pause()
            return True
        if keyval == 65307 and self.is_fullscreen:
            self._leave_fullscreen()
            return True
        if keyval in (102, 70) and self.current_channel:
            self.toggle_fullscreen()
            return True
        if keyval in (109, 77) and self.current_channel:
            self.toggle_mute()
            return True
        if keyval in (65362, 65364) and self.current_channel:
            self.change_volume(5 if keyval == 65362 else -5)
            return True
        # Left/right switch the selected video or channel.
        if keyval in (65361, 65363) and has_item:
            self.play_adjacent_channel(-1 if keyval == 65361 else 1)
            return True
        if keyval in (115, 83) and self.current_channel:
            self.stop_player()
            return True
        return False

    def _fullscreen_key_pressed(self, _controller, keyval, _keycode, _state):
        if keyval == 65307:
            self._leave_fullscreen()
            return True
        if keyval == 32 and self.current_channel:
            self.toggle_player_pause()
            return True
        if keyval in (65361, 65363) and (self.current_channel or self.view_mode == "videos"):
            self.play_adjacent_channel(-1 if keyval == 65361 else 1)
            return True
        return False

    def _fullscreen_mouse_button_pressed(self, gesture, _n_press, _x, _y):
        button = gesture.get_current_button()
        if button == 8:
            self.play_adjacent_channel(-1)
        elif button == 9:
            self.play_adjacent_channel(1)

    def _fullscreen_mouse_motion(self, _controller, x, y):
        """Reveal controls on actual pointer movement, then hide after 3s idle."""
        if not self.is_fullscreen or not hasattr(self, "seek_row"):
            return

        # GTK can deliver repeated motion notifications at the same position
        # while the video surface is being redrawn. Do not restart the timer
        # for those notifications: only genuine pointer movement counts.
        point = (round(x), round(y))
        previous = getattr(self, "_fullscreen_last_pointer", None)
        if previous == point:
            return
        self._fullscreen_last_pointer = point

        if not self._fullscreen_seek_visible:
            self.seek_row.set_visible(True)
            self._fullscreen_seek_visible = True
        self._schedule_fullscreen_seek_hide()

    def _schedule_fullscreen_seek_hide(self):
        source = getattr(self, "_fullscreen_seek_hide_source", None)
        if source is not None:
            GLib.source_remove(source)
            self._fullscreen_seek_hide_source = None
        if self.is_fullscreen:
            self._fullscreen_seek_hide_source = GLib.timeout_add(
                3000, self._hide_fullscreen_seek_row
            )
        return GLib.SOURCE_REMOVE

    def _hide_fullscreen_seek_row(self):
        self._fullscreen_seek_hide_source = None
        if self.is_fullscreen and hasattr(self, "seek_row"):
            self.seek_row.set_visible(False)
            self._fullscreen_seek_visible = False
        return GLib.SOURCE_REMOVE

    def _leave_fullscreen(self):
        if not self.window:
            self.is_fullscreen = False
            return
        source = getattr(self, "_fullscreen_seek_hide_source", None)
        if source:
            GLib.source_remove(source)
            self._fullscreen_seek_hide_source = None
        if hasattr(self, "seek_row"):
            self.seek_row.set_visible(True)
        self._fullscreen_seek_visible = True
        self.window.unfullscreen()
        self.is_fullscreen = False
        self.window.remove_css_class("fullscreen-video")
        for widget, top, bottom, start, end in (getattr(self, "_fullscreen_saved_margins", []) or []):
            widget.set_margin_top(top)
            widget.set_margin_bottom(bottom)
            widget.set_margin_start(start)
            widget.set_margin_end(end)
        self._fullscreen_saved_margins = []
        for widget, was_visible in (self._fullscreen_saved_visibility or []):
            widget.set_visible(was_visible)
        self._fullscreen_saved_visibility = None
        if hasattr(self, "main_notebook") and hasattr(self, "_fullscreen_saved_tabs"):
            self.main_notebook.set_show_tabs(self._fullscreen_saved_tabs)
        self.window.present()
        self.window.queue_resize()
        if hasattr(self, "video_area"):
            self.video_area.queue_resize()
        if hasattr(self, "mpv_area"):
            self.mpv_area.grab_focus()

    def _fullscreen_resize_video(self):
        if not self.is_fullscreen or not self.window:
            return GLib.SOURCE_REMOVE
        self.window.queue_resize()
        if hasattr(self, "video_area"):
            self.video_area.queue_resize()
        if hasattr(self, "mpv_area"):
            self.mpv_area.queue_render()
        return GLib.SOURCE_REMOVE

    def play_selected(self, _button=None):
        active_list = self.video_list if self.view_mode == "videos" else self.channel_list
        row = active_list.get_selected_row()
        channel = getattr(row, "channel", None) if row else self.current_channel
        if not channel:
            self.status.set_text("Сначала выберите канал в списке.")
            return
        self.current_channel = channel
        if self.view_mode == "videos" or urlparse(channel.url).scheme == "file":
            self._remember_video(channel)
        else:
            self._remember_recent(channel)
        self._update_channel_info(channel)
        self.stop_player()
        self.video_title.set_text(channel.name)
        self.video_hint.set_text("Подключение к потоку через GStreamer…")
        try:
            pipeline = Gst.ElementFactory.make("playbin", "idctv-player")
            sink = Gst.ElementFactory.make("gtk4paintablesink", "idctv-video-sink")
            if not pipeline or not sink:
                raise RuntimeError("Не найден GStreamer playbin или gtk4paintablesink. Установите gstreamer1.0-gtk4.")
            pipeline.set_property("video-sink", sink)
            # Increase network buffering to reduce short stalls on variable IPTV streams.
            # Values are in bytes and nanoseconds respectively.
            try:
                pipeline.set_property("buffer-size", 10 * 1024 * 1024)
                pipeline.set_property("buffer-duration", 5 * Gst.SECOND)
            except (TypeError, ValueError, GLib.Error) as buffer_error:
                print(f"[IDCTV-GSTREAMER] Buffer tuning unavailable: {buffer_error}", flush=True)
            # Disable subtitles by default; they can be enabled in the track selector.
            text_flag = 1 << 2  # GstPlayFlags.TEXT
            pipeline_flags = int(pipeline.get_property("flags"))
            pipeline.set_property("flags", pipeline_flags & ~text_flag)
            pipeline.set_property("uri", channel.url)
            bus = pipeline.get_bus()
            bus.add_signal_watch()
            bus.connect("message", self._on_player_message)
            self.player_pipeline = pipeline
            self.player_bus = bus
            self.video_sink = sink
            self.mpv_player = None
            if self.mpv_area:
                self.mpv_area.set_visible(False)
            self.video_picture.set_visible(True)
            result = pipeline.set_state(Gst.State.PLAYING)
            if result == Gst.StateChangeReturn.FAILURE:
                raise RuntimeError("GStreamer не смог запустить воспроизведение этого потока.")
            paintable = sink.get_property("paintable")
            if paintable:
                self.video_picture.set_paintable(paintable)
            self.video_placeholder.set_visible(False)
            self.player_paused = False
            self.pause_button.set_label(_("Ⅱ Пауза"))
            self.seek_scale.set_sensitive(False)
            self._updating_seek = True
            self.seek_scale.set_range(0, 100)
            self.seek_scale.set_value(0)
            self._updating_seek = False
            self.seek_current_label.set_text("00:00")
            self.seek_duration_label.set_text("--:--")
            self._audio_track_count = -1
            self._subtitle_track_count = -1
            GLib.timeout_add(700, self._refresh_track_controls)
            GLib.timeout_add(500, self._update_playback_position)
            if channel.url.startswith("file://"):
                resume = self.video_positions.get(channel.url, 0)
                if resume > 5:
                    GLib.timeout_add(1200, self._resume_video_position, resume)
            self.video_hint.set_text("Встроенное воспроизведение GStreamer. Используйте ползунок для перемотки.")
            self.status.set_text(f"Подключение: {channel.name}")
        except Exception as exc:
            self.stop_player()
            self.video_title.set_text(channel.name)
            self.video_hint.set_text(str(exc))
            self.status.set_text(f"Не удалось запустить поток: {exc}")
            print(f"[IDCTV-GSTREAMER] Playback start failed: {exc}", flush=True)

    def _audio_track_selected(self, dropdown, _pspec):
        if self._updating_track_controls or not self.player_pipeline:
            return
        selected = dropdown.get_selected()
        if selected == Gtk.INVALID_LIST_POSITION:
            return
        try:
            if self.mpv_player:
                tracks = list(self.mpv_player.track_list or [])
                audio = [t for t in tracks if t.get("type") == "audio"]
                if selected < len(audio):
                    self.mpv_player.aid = audio[selected].get("id")
            elif selected < self._audio_track_count:
                self.player_pipeline.set_property("current-audio", selected)
        except Exception as exc:
            print(f"[IDCTV-MPV] audio track selection failed: {exc}", flush=True)

    def _subtitle_track_selected(self, dropdown, _pspec):
        if self._updating_track_controls or not self.player_pipeline:
            return
        selected = dropdown.get_selected()
        if selected == Gtk.INVALID_LIST_POSITION:
            return
        try:
            if self.mpv_player:
                tracks = [t for t in list(self.mpv_player.track_list or []) if t.get("type") == "sub"]
                self.mpv_player.sid = "no" if selected == 0 else (tracks[selected - 1].get("id") if selected - 1 < len(tracks) else "no")
                return
            text_flag = 1 << 2
            flags = int(self.player_pipeline.get_property("flags"))
            if selected == 0:
                self.player_pipeline.set_property("flags", flags & ~text_flag)
            else:
                self.player_pipeline.set_property("current-text", selected - 1)
                self.player_pipeline.set_property("flags", flags | text_flag)
        except Exception as exc:
            self.status.set_text(_("Не удалось изменить дорожку субтитров: %s") % exc)

    def _subtitle_track_label(self, pipeline, index):
        label = _("Субтитры: дорожка %d") % (index + 1)
        try:
            tags = pipeline.emit("get-text-tags", index)
            if tags:
                language = None
                for tag_name in (Gst.TAG_LANGUAGE_NAME, Gst.TAG_LANGUAGE_CODE):
                    try:
                        ok, value = tags.get_string(tag_name)
                        if ok and value:
                            language = value
                            break
                    except (TypeError, AttributeError):
                        continue
                if language:
                    label = _("Субтитры: %s — дорожка %d") % (language, index + 1)
        except (TypeError, AttributeError, GLib.Error):
            pass
        return label

    @staticmethod
    def _is_russian_audio_language(language):
        """Return True for common Russian language codes and labels."""
        if not language:
            return False
        value = str(language).strip().casefold().replace("_", "-")
        if value in ("ru", "rus", "russian", "русский", "русская", "русское", "рус"):
            return True
        return value.startswith(("ru-", "rus-", "russian ", "русский ", "русская ", "русское "))

    def _refresh_track_controls(self):
        if not self.player_pipeline:
            return GLib.SOURCE_REMOVE
        try:
            if self.mpv_player:
                tracks = list(self.mpv_player.track_list or [])
                audio = [t for t in tracks if t.get("type") == "audio"]
                subtitles = [t for t in tracks if t.get("type") == "sub"]
                audio_count, text_count = len(audio), len(subtitles)
                audio_tracks_changed = audio_count != self._audio_track_count
                if audio_tracks_changed or text_count != self._subtitle_track_count:
                    self._audio_track_count, self._subtitle_track_count = audio_count, text_count
                    audio_labels = [f"Аудио: {t.get('lang') or t.get('title') or ('дорожка ' + str(i + 1))}" for i, t in enumerate(audio)] or ["Аудио: нет дорожек"]
                    subtitle_labels = ["Субтитры: выкл."] + [f"Субтитры: {t.get('lang') or t.get('title') or ('дорожка ' + str(i + 1))}" for i, t in enumerate(subtitles)]
                    self._updating_track_controls = True
                    am = self.audio_track_dropdown.get_model()
                    am.splice(0, am.get_n_items(), audio_labels)
                    sm = self.subtitle_track_dropdown.get_model()
                    sm.splice(0, sm.get_n_items(), subtitle_labels)
                    aid = self.mpv_player.aid
                    sid = self.mpv_player.sid
                    ai = next((i for i, t in enumerate(audio) if t.get("id") == aid), 0)
                    # Prefer Russian audio when a new video's tracks are discovered.
                    russian_ai = next((i for i, t in enumerate(audio)
                        if self._is_russian_audio_language(t.get("lang") or t.get("title"))), None) if audio_tracks_changed else None
                    if russian_ai is not None:
                        ai = russian_ai
                        try:
                            self.mpv_player.aid = audio[ai].get("id")
                        except Exception as exc:
                            print(f"[IDCTV-MPV] Russian audio selection failed: {exc}", flush=True)
                    si = next((i + 1 for i, t in enumerate(subtitles) if t.get("id") == sid), 0)
                    self.audio_track_dropdown.set_selected(ai if audio else 0)
                    self.subtitle_track_dropdown.set_selected(si)
                    self._updating_track_controls = False
                return GLib.SOURCE_CONTINUE
            audio_count = int(self.player_pipeline.get_property("n-audio"))
            text_count = int(self.player_pipeline.get_property("n-text"))
        except Exception:
            return GLib.SOURCE_CONTINUE
        audio_tracks_changed = audio_count != self._audio_track_count
        if audio_tracks_changed or text_count != self._subtitle_track_count:
            self._audio_track_count = audio_count
            self._subtitle_track_count = text_count
            audio_labels = []
            russian_audio_index = None
            for i in range(audio_count):
                label = _("Аудио: дорожка %d") % (i + 1)
                try:
                    tags = self.player_pipeline.emit("get-audio-tags", i)
                    if tags:
                        for tag_name in (Gst.TAG_LANGUAGE_NAME, Gst.TAG_LANGUAGE_CODE):
                            try:
                                ok, value = tags.get_string(tag_name)
                            except (TypeError, AttributeError):
                                continue
                            if ok and value:
                                label = _("Аудио: %s — дорожка %d") % (value, i + 1)
                                if self._is_russian_audio_language(value):
                                    russian_audio_index = i
                                break
                except Exception:
                    pass
                audio_labels.append(label)
            if not audio_labels:
                audio_labels = [_("Аудио: нет дорожек")]
            subtitle_labels = [_("Субтитры: выкл.")] + [self._subtitle_track_label(self.player_pipeline, i) for i in range(text_count)]
            self._updating_track_controls = True
            am = self.audio_track_dropdown.get_model()
            am.splice(0, am.get_n_items(), audio_labels)
            sm = self.subtitle_track_dropdown.get_model()
            sm.splice(0, sm.get_n_items(), subtitle_labels)
            if russian_audio_index is not None and audio_tracks_changed:
                try:
                    self.player_pipeline.set_property("current-audio", russian_audio_index)
                except (TypeError, ValueError, GLib.Error) as exc:
                    print(f"[IDCTV-GSTREAMER] Russian audio selection failed: {exc}", flush=True)
            self._updating_track_controls = False
        return GLib.SOURCE_CONTINUE

    def _seek_value_changed(self, scale):
        if self._updating_seek or not self.player_pipeline:
            return
        target = float(scale.get_value())
        try:
            if self.mpv_player:
                self.mpv_player.seek(target, reference="absolute", precision="exact")
                return
            target_ns = int(target * Gst.SECOND)
            self.player_pipeline.seek(1.0, Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT,
                                      Gst.SeekType.SET, target_ns, Gst.SeekType.NONE, -1)
        except Exception:
            try:
                if not self.mpv_player:
                    self.player_pipeline.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT,
                                                      int(target * Gst.SECOND))
            except Exception:
                pass

    @staticmethod
    def _format_time(seconds):
        if seconds is None or seconds < 0:
            return "--:--"
        seconds = int(seconds)
        hours, remainder = divmod(seconds, 3600)
        minutes, secs = divmod(remainder, 60)
        return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"

    def _update_playback_position(self):
        player = self.mpv_player or self.player_pipeline
        if not player:
            return GLib.SOURCE_REMOVE
        try:
            if self.mpv_player:
                position = self.mpv_player.time_pos
                duration = self.mpv_player.duration
                if self.mpv_player.eof_reached:
                    self.stop_player()
                    self.status.set_text("Воспроизведение завершено.")
                    return GLib.SOURCE_REMOVE
                if duration and duration > 0:
                    position = float(position or 0)
                    self._updating_seek = True
                    self.seek_scale.set_range(0, float(duration))
                    self.seek_scale.set_value(min(position, float(duration)))
                    self._updating_seek = False
                    self.seek_scale.set_sensitive(True)
                    self.seek_current_label.set_text(self._format_time(position))
                    self.seek_duration_label.set_text(self._format_time(duration))
                    if self.current_channel and self.current_channel.url.startswith("file://"):
                        self.video_positions[self.current_channel.url] = int(position)
                return GLib.SOURCE_CONTINUE
            ok_duration, duration = player.query_duration(Gst.Format.TIME)
            ok_position, position = player.query_position(Gst.Format.TIME)
            if ok_duration and duration > 0:
                self._updating_seek = True
                self.seek_scale.set_range(0, duration / Gst.SECOND)
                if ok_position and position >= 0:
                    self.seek_scale.set_value(position / Gst.SECOND)
                self._updating_seek = False
                self.seek_scale.set_sensitive(True)
                self.seek_current_label.set_text(self._format_time(position / Gst.SECOND if ok_position else 0))
                self.seek_duration_label.set_text(self._format_time(duration / Gst.SECOND))
                if self.current_channel and self.current_channel.url.startswith("file://") and ok_position:
                    self.video_positions[self.current_channel.url] = int(position / Gst.SECOND)
        except Exception:
            self._updating_seek = False
        return GLib.SOURCE_CONTINUE

    def _resume_video_position(self, seconds):
        if self.mpv_player and self.current_channel and self.current_channel.url.startswith("file://"):
            try:
                self.mpv_player.seek(float(seconds), reference="absolute", precision="exact")
            except Exception:
                pass
        elif self.player_pipeline and self.current_channel and self.current_channel.url.startswith("file://"):
            try:
                self.player_pipeline.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT, int(seconds * Gst.SECOND))
            except Exception:
                pass
        return GLib.SOURCE_REMOVE

    def _on_player_message(self, bus, message):
        if message.type == Gst.MessageType.ERROR:
            error, _debug = message.parse_error()
            channel_name = self.current_channel.name if self.current_channel else "канал"
            self.stop_player()
            self.video_title.set_text(channel_name)
            self.video_hint.set_text(f"Ошибка воспроизведения: {error.message}")
            self.status.set_text(f"Ошибка GStreamer: {error.message}")
        elif message.type == Gst.MessageType.EOS:
            self.stop_player()
            self.status.set_text("Воспроизведение завершено.")
        elif message.type == Gst.MessageType.STATE_CHANGED and message.src == self.player_pipeline:
            _old, new, _pending = message.parse_state_changed()
            if new == Gst.State.PLAYING:
                if self.video_sink:
                    paintable = self.video_sink.get_property("paintable")
                    if paintable:
                        self.video_picture.set_paintable(paintable)
                self.video_hint.set_text("Воспроизведение внутри окна IDC TV Player.")
                if self.current_channel:
                    self.status.set_text(f"Воспроизводится: {self.current_channel.name}")

    def _video_scroll(self, _controller, _dx, dy):
        if dy < 0:
            self.change_volume(5)
            return True
        if dy > 0:
            self.change_volume(-5)
            return True
        return False

    def _is_seekable_current(self):
        """Return True for a local file or a stream with a known duration."""
        if not self.current_channel:
            return False
        if urlparse(self.current_channel.url).scheme == "file":
            return True
        try:
            if self.mpv_player:
                duration = self.mpv_player.duration
                return duration is not None and float(duration) > 0
            if self.player_pipeline:
                ok, duration = self.player_pipeline.query_duration(Gst.Format.TIME)
                return bool(ok and duration > 0)
        except Exception:
            pass
        return False

    def _seek_by_seconds(self, seconds):
        """Seek by a small relative step without interrupting playback."""
        try:
            if self.mpv_player:
                position = self.mpv_player.time_pos or 0
                duration = self.mpv_player.duration
                target = max(0, float(position) + seconds)
                if duration is not None:
                    target = min(target, float(duration))
                self.mpv_player.seek(target, reference="absolute", precision="exact")
                return
            if self.player_pipeline:
                ok, position = self.player_pipeline.query_position(Gst.Format.TIME)
                if not ok:
                    return
                target = max(0, position + int(seconds * Gst.SECOND))
                ok, duration = self.player_pipeline.query_duration(Gst.Format.TIME)
                if ok:
                    target = min(target, duration)
                self.player_pipeline.seek_simple(
                    Gst.Format.TIME,
                    Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT,
                    target,
                )
        except Exception as exc:
            self.status.set_text(_("Перемотка не выполнена: ") + str(exc))

    def toggle_player_pause(self):
        if not self.player_pipeline:
            self.status.set_text("Сначала запустите канал.")
            return
        try:
            if self.mpv_player:
                self.mpv_player.pause = not self.player_paused
            else:
                target = Gst.State.PLAYING if self.player_paused else Gst.State.PAUSED
                result = self.player_pipeline.set_state(target)
                if result == Gst.StateChangeReturn.FAILURE:
                    raise RuntimeError("Не удалось изменить состояние воспроизведения.")
            self.player_paused = not self.player_paused
            self.pause_button.set_label(_("▶ Продолжить") if self.player_paused else _("Ⅱ Пауза"))
            self.status.set_text(_("Воспроизведение продолжено.") if not self.player_paused else "Пауза.")
        except Exception as exc:
            self.status.set_text(str(exc))

    def stop_player(self):
        mpv_player = self.mpv_player
        pipeline = self.player_pipeline if not mpv_player else None
        bus = self.player_bus
        if mpv_player and self.current_channel and self.current_channel.url.startswith("file://"):
            try:
                position = mpv_player.time_pos
                if position is not None and position > 0:
                    self.video_positions[self.current_channel.url] = int(position)
                    self._save_state()
            except Exception:
                pass
        elif pipeline and self.current_channel and self.current_channel.url.startswith("file://"):
            try:
                ok, position = pipeline.query_position(Gst.Format.TIME)
                if ok and position > 0:
                    self.video_positions[self.current_channel.url] = int(position / Gst.SECOND)
                    self._save_state()
            except Exception:
                pass
        self.mpv_player = None
        self.player_pipeline = None
        self.player_bus = None
        self.video_sink = None
        self.player_paused = False
        if mpv_player and self.mpv_area:
            try:
                mpv_player.stop()
            except Exception:
                pass
            self.mpv_area.set_visible(False)
        if pipeline:
            try:
                pipeline.set_state(Gst.State.NULL)
            except Exception:
                pass
        if bus:
            try:
                bus.remove_signal_watch()
            except Exception:
                pass
        if hasattr(self, "video_picture"):
            self.video_picture.set_visible(True)
            self.video_picture.set_paintable(None)
            fanart = getattr(self.current_channel, "fanart_path", "") if self.current_channel else ""
            if fanart and os.path.isfile(fanart):
                try:
                    self.video_picture.set_filename(fanart)
                    self.video_picture.set_content_fit(Gtk.ContentFit.CONTAIN)
                except Exception:
                    pass
        if hasattr(self, "video_placeholder"):
            self.video_placeholder.set_visible(True)
        if hasattr(self, "seek_scale"):
            self.seek_scale.set_sensitive(False)
            self._updating_seek = True
            self.seek_scale.set_range(0, 100)
            self.seek_scale.set_value(0)
            self._updating_seek = False
            self.seek_current_label.set_text("00:00")
            self.seek_duration_label.set_text("--:--")

    def toggle_favorite(self, _button):
        row = self.channel_list.get_selected_row()
        channel = getattr(row, "channel", None) if row else self.current_channel
        if not channel:
            self.status.set_text("Выберите канал, чтобы добавить его в избранное.")
            return
        if channel.url in self.favorites:
            self.favorites.remove(channel.url)
            self.status.set_text("Удалено из избранного.")
        else:
            self.favorites.add(channel.url)
            self.status.set_text("Добавлено в избранное.")
        self._save_state()
        if self.view_mode == "favorites":
            self.populate_channels()

    def _video_library_cache_path(self):
        return self.state_path.parent / "video-library-cache.json"

    def _load_video_library_cache(self):
        """Restore the previous index without touching local/SMB files."""
        try:
            cache = json.loads(self._video_library_cache_path().read_text(encoding="utf-8"))
            cached_folders = cache.get("folders", [])
            if cached_folders != self.video_folders:
                return
            restored = []
            for item in cache.get("videos", []):
                if not isinstance(item, dict) or not item.get("url"):
                    continue
                video = Channel(
                    name=str(item.get("name") or Path(urlparse(item["url"]).path).stem),
                    url=str(item["url"]),
                    group=str(item.get("group") or ""),
                    description=str(item.get("description") or ""),
                )
                video.genre = str(item.get("genre") or "")
                video.length_minutes = item.get("length", "")
                video.poster_path = str(item.get("poster") or "")
                video.fanart_path = str(item.get("fanart") or "")
                restored.append(video)
            if restored:
                self.library_videos = sorted(restored, key=lambda item: item.name.casefold())
                self._video_library_loaded = True
                self._thumbnail_processed_urls.update(
                    item.url for item in self.library_videos
                    if getattr(item, "poster_path", "")
                    and os.path.isfile(item.poster_path)
                )
        except (OSError, ValueError, TypeError, KeyError):
            # A missing/old cache simply falls back to a normal first scan.
            pass

    def _save_video_library_cache(self):
        """Persist the successful index; explicit Refresh updates this cache."""
        try:
            path = self._video_library_cache_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "folders": self.video_folders,
                "videos": [{
                    "name": item.name,
                    "url": item.url,
                    "group": item.group,
                    "description": item.description,
                    "genre": getattr(item, "genre", ""),
                    "length": getattr(item, "length_minutes", ""),
                    "poster": getattr(item, "poster_path", ""),
                    "fanart": getattr(item, "fanart_path", ""),
                } for item in self.library_videos],
            }
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            temporary.replace(path)
            os.chmod(path, 0o600)
        except OSError:
            # Cache failures must never prevent playback or library refresh.
            pass

    def _load_state(self):
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.favorites = set(state.get("favorites", []))
            self.recent = list(dict.fromkeys(state.get("recent", [])))[:50]
            self.recent_channels = [item for item in state.get("recent_channels", []) if isinstance(item, dict) and item.get("url")][:50]
            self.playlist_source = str(state.get("playlist_source", ""))
            self.playlist_title = str(state.get("playlist_title", ""))
            self.radar_server_address = str(state.get("radar_server_address", ""))
            self.radar_api_key = str(state.get("radar_api_key", ""))
            self.saved_renderer_location = str(state.get("selected_renderer_location", ""))
            self.saved_renderer_udn = str(state.get("selected_renderer_udn", ""))
            self.saved_renderer_name = str(state.get("selected_renderer_name", ""))
            self.sync_volume = bool(state.get("sync_volume", True))
            self.group_order = [str(name) for name in state.get("group_order", []) if isinstance(name, str)]
            saved_expanded = state.get("group_expanded", {})
            self._group_expanded = {str(name): bool(value) for name, value in saved_expanded.items()} if isinstance(saved_expanded, dict) else {}
            self.sidebar_visible = bool(state.get("sidebar_visible", True))
            self.video_folders = [os.path.abspath(path) for path in state.get("video_folders", []) if isinstance(path, str)]
            saved_uris = state.get("video_folder_uris", {})
            self.video_folder_uris = {os.path.abspath(path): uri for path, uri in saved_uris.items()
                                      if isinstance(path, str) and isinstance(uri, str)} if isinstance(saved_uris, dict) else {}
            self.video_recent = [item for item in state.get("video_recent", []) if isinstance(item, dict) and item.get("url")][:100]
            self.video_positions = {str(k): max(0, int(v)) for k, v in state.get("video_positions", {}).items() if isinstance(k, str) and isinstance(v, (int, float))}
        except (OSError, ValueError, TypeError):
            self.favorites = set()
            self.recent = []
            self.recent_channels = []
            self.playlist_source = ""
            self.playlist_title = ""
            self.radar_server_address = ""
            self.radar_api_key = ""
            self.saved_renderer_location = ""
            self.saved_renderer_udn = ""
            self.saved_renderer_name = ""
            self.sync_volume = True
            self.group_order = []
            self._group_expanded = {}
            self.sidebar_visible = True
            self.video_folders = []
            self.video_folder_uris = {}
            self.video_recent = []
            self.video_positions = {}

    def _save_state(self):
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.state_path.with_suffix(".tmp")
            temporary.write_text(json.dumps({
                "favorites": sorted(self.favorites),
                "recent": self.recent[:50],
                "recent_channels": self.recent_channels[:50],
                "playlist_source": self.playlist_source,
                "playlist_title": self.playlist_title,
                "radar_server_address": getattr(self, "radar_server_address", ""),
                "radar_api_key": getattr(self, "radar_api_key", ""),
                "selected_renderer_location": self.saved_renderer_location,
                "selected_renderer_udn": self.saved_renderer_udn,
                "selected_renderer_name": self.saved_renderer_name,
                "sync_volume": self.sync_volume,
                "group_order": self.group_order,
                "group_expanded": self._group_expanded,
                "sidebar_visible": getattr(self, "sidebar_visible", True),
                "video_folders": self.video_folders,
                "video_folder_uris": self.video_folder_uris,
                "video_recent": self.video_recent[:100],
                "video_positions": self.video_positions,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(self.state_path)
            os.chmod(self.state_path, 0o600)
        except OSError as exc:
            if self.window:
                self.status.set_text(f"Не удалось сохранить настройки: {exc}")

    def _remember_recent(self, channel):
        self.recent = [channel.url] + [url for url in self.recent if url != channel.url]
        self.recent = self.recent[:50]
        self.recent_channels = [{"url": channel.url, "name": channel.name, "group": channel.group, "logo": channel.logo}] + [item for item in self.recent_channels if item.get("url") != channel.url]
        self.recent_channels = self.recent_channels[:50]
        self._save_state()
        if self.view_mode == "recent":
            self.populate_channels()

    def refresh_audio(self):
        # wpctl can stall briefly while PipeWire starts; never block the GTK thread.
        if getattr(self, "_audio_refresh_running", False):
            return GLib.SOURCE_REMOVE
        self._audio_refresh_running = True

        def worker():
            output, code = run_command(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"], timeout=2)
            message = "Выход по умолчанию: " + output if code == 0 and output else "PipeWire/wpctl не найден."
            GLib.idle_add(self._finish_audio_refresh, message)

        threading.Thread(target=worker, daemon=True, name="idctv-audio-refresh").start()
        return GLib.SOURCE_REMOVE

    def _finish_audio_refresh(self, message):
        self._audio_refresh_running = False
        if hasattr(self, "volume_label"):
            self.volume_label.set_text(message)
        return GLib.SOURCE_REMOVE

    def _toggle_volume_sync(self, button):
        self.sync_volume = button.get_active()
        self._save_state()
        if self.sync_volume:
            self.volume_sync_hint.set_text("Синхронизация включена: кнопки −/+ меняют громкость ноутбука и выбранного ТВ одновременно.")
        else:
            self.volume_sync_hint.set_text("Синхронизация выключена: кнопки −/+ меняют только громкость ноутбука. Громкость ТВ — кнопками «ТВ −/+».")

    def _start_volume_event_listener(self):
        try:
            os.unlink(self.volume_event_socket)
        except FileNotFoundError:
            pass
        def listen():
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
                try:
                    server.bind(self.volume_event_socket)
                    os.chmod(self.volume_event_socket, 0o600)
                    server.settimeout(1)
                    while not getattr(self, "_volume_listener_stop", False):
                        try:
                            data = server.recv(32)
                        except socket.timeout:
                            continue
                        if data == b"up":
                            GLib.idle_add(self.change_volume, 5)
                        elif data == b"down":
                            GLib.idle_add(self.change_volume, -5)
                except OSError:
                    pass
        self._volume_listener_stop = False
        self.volume_event_thread = threading.Thread(target=listen, daemon=True)
        self.volume_event_thread.start()

    def change_volume(self, delta):
        sign = "+" if delta > 0 else "-"
        _output, code = run_command(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", f"0.05{sign}"])
        self.refresh_audio()
        if code != 0:
            self.volume_sync_hint.set_text("Не удалось изменить громкость ноутбука через PipeWire/wpctl.")
            return
        renderer = self.selected_renderer if self.sync_volume else None
        if renderer:
            service = renderer["services"].get("rendering")
            if not service:
                GLib.idle_add(self.tv_hint.set_text, "Громкость ноутбука изменена, но ТВ не поддерживает RenderingControl.")
                return
            # Use the TV's own current DLNA volume and apply the same step
            # as the laptop. This is more compatible with renderers than
            # forcing the laptop's PipeWire linear value as an absolute TV level.
            threading.Thread(target=self._tv_change_volume, args=(renderer, service, delta), daemon=True).start()
        elif self.sync_volume:
            self.volume_sync_hint.set_text("Громкость ноутбука изменена. Выберите телевизор DLNA для синхронизации его уровня громкости.")

    def toggle_mute(self):
        run_command(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "toggle"])
        self.refresh_audio()

    def scan_dlna(self, _button):
        if self._dlna_scan_in_progress:
            return
        self._dlna_scan_in_progress = True
        self.dlna_status.set_text("Идёт поиск UPnP/DLNA MediaRenderer…")
        threading.Thread(target=self._discover_ssdp, daemon=True).start()

    def _discover_ssdp(self):
        found = set()
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP) as sock:
                sock.settimeout(0.4)
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
                sock.sendto(SSDP_REQUEST.encode(), ("239.255.255.250", 1900))
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline:
                    try:
                        data, _address = sock.recvfrom(65507)
                    except socket.timeout:
                        continue
                    headers = {}
                    for line in data.decode("utf-8", errors="replace").splitlines()[1:]:
                        if ":" in line:
                            key, value = line.split(":", 1)
                            headers[key.strip().lower()] = value.strip()
                    if headers.get("location"):
                        found.add((headers.get("server", "UPnP-устройство"), headers["location"]))
        except OSError as exc:
            GLib.idle_add(self._show_devices, [], str(exc))
            return
        GLib.idle_add(self._show_devices, sorted(found), None)

    def _show_devices(self, devices, error):
        self._dlna_scan_in_progress = False
        while row := self.device_list.get_row_at_index(0):
            self.device_list.remove(row)
        self.devices = []
        # Keep the currently selected renderer while discovery runs. Clearing
        # it here makes volume synchronization stop as soon as a scan starts;
        # _populate_renderers will replace it with the rediscovered renderer.
        if error:
            self.dlna_status.set_text(f"Ошибка поиска: {error}")
        elif devices:
            self.dlna_status.set_text(f"Найдено UPnP-ответов: {len(devices)}. Загружаю возможности устройств…")
            threading.Thread(target=self._load_renderer_descriptions, args=(devices,), daemon=True).start()
        else:
            self.dlna_status.set_text("Устройства не ответили. Проверьте сеть и включённый DLNA/Smart Share на телевизоре.")
        return GLib.SOURCE_REMOVE

    def _load_renderer_descriptions(self, devices):
        renderers = []
        for server, location in devices:
            try:
                request = urllib.request.Request(location, headers={"User-Agent": "IDC-TV-Player/0.2"})
                with urllib.request.urlopen(request, timeout=5) as response:
                    raw = response.read(2 * 1024 * 1024 + 1)
                if len(raw) > 2 * 1024 * 1024:
                    continue
                root = ET.fromstring(raw)
                friendly = next((el.text.strip() for el in root.iter() if el.tag.endswith("friendlyName") and el.text and el.text.strip()), server)
                udn = next((el.text.strip() for el in root.iter() if el.tag.endswith("UDN") and el.text and el.text.strip()), "")
                base_el = next((el.text for el in root.iter() if el.tag.endswith("URLBase") and el.text), None)
                base = base_el.strip() if base_el else location
                services = {}
                for service in root.iter():
                    if not service.tag.endswith("service"):
                        continue
                    values = {}
                    for child in service:
                        values[child.tag.split("}")[-1]] = (child.text or "").strip()
                    service_type = values.get("serviceType", "")
                    if service_type == AVTRANSPORT or service_type.startswith("urn:schemas-upnp-org:service:AVTransport:"):
                        services["avtransport"] = {"type": service_type, "control": urljoin(base, values.get("controlURL", ""))}
                    if service_type == RENDERING_CONTROL or service_type.startswith("urn:schemas-upnp-org:service:RenderingControl:"):
                        services["rendering"] = {"type": service_type, "control": urljoin(base, values.get("controlURL", ""))}
                renderers.append({"name": friendly, "server": server, "location": location, "udn": udn, "services": services})
            except (OSError, ValueError, ET.ParseError, urllib.error.URLError):
                renderers.append({"name": server, "server": server, "location": location, "udn": "", "services": {}})
        GLib.idle_add(self._populate_renderers, renderers)

    def _populate_renderers(self, renderers):
        while row := self.device_list.get_row_at_index(0):
            self.device_list.remove(row)
        self.devices = renderers
        # Prefer the UPnP UDN (device identity), because the description URL can
        # change across restarts or network renewals. Fall back to the old URL
        # saved by previous app versions, then to a unique matching device name.
        preferred_index = None
        if self.saved_renderer_udn:
            preferred_index = next((i for i, item in enumerate(renderers) if item.get("udn") == self.saved_renderer_udn), None)
        if preferred_index is None and self.saved_renderer_location:
            preferred_index = next((i for i, item in enumerate(renderers) if item.get("location") == self.saved_renderer_location), None)
        if preferred_index is None and self.saved_renderer_name:
            matching_names = [i for i, item in enumerate(renderers) if item.get("name") == self.saved_renderer_name]
            if len(matching_names) == 1:
                preferred_index = matching_names[0]
        # Restore the saved checkbox state before connecting callbacks. GTK's
        # programmatic set_active() must not trigger selection/autosave logic.
        self.selected_renderer = renderers[preferred_index] if preferred_index is not None else None
        for index, renderer in enumerate(renderers):
            row = Gtk.ListBoxRow()
            check = Gtk.CheckButton(label=renderer["name"])
            check.set_halign(Gtk.Align.FILL)
            check.set_hexpand(True)
            check.set_margin_top(5)
            check.set_margin_bottom(5)
            check.set_margin_start(8)
            check.set_margin_end(8)
            row.set_child(check)
            row.renderer = renderer
            row.device_check = check
            self.device_list.append(row)
            check.set_active(index == preferred_index)
            check.connect("toggled", self._renderer_check_toggled, row)
        if renderers:
            if preferred_index is not None:
                self.dlna_status.set_text(f"Восстановлен выбранный телевизор: {renderers[preferred_index]['name']}")
                services = renderers[preferred_index]["services"]
                features = []
                if "avtransport" in services:
                    features.append("управление воспроизведением")
                if "rendering" in services:
                    features.append("громкость ТВ")
                self.tv_hint.set_text("Доступно: " + (", ".join(features) if features else "описание получено, но стандартные команды управления не найдены"))
            else:
                self.dlna_status.set_text(f"Найдено устройств: {len(renderers)}. Поставьте галочку у телевизора для управления.")
        else:
            self.selected_renderer = None
            self.dlna_status.set_text("Не удалось прочитать описания UPnP-устройств.")
        return GLib.SOURCE_REMOVE

    def _renderer_check_toggled(self, check, row):
        if check.get_active():
            # DLNA commands target one renderer at a time; keep the selection
            # exclusive while showing it explicitly with a checkbox.
            other = self.device_list.get_first_child()
            while other is not None:
                next_row = other.get_next_sibling()
                if other is not row and getattr(other, "device_check", None):
                    other.device_check.set_active(False)
                other = next_row
            self.selected_renderer = row.renderer
            self.saved_renderer_location = self.selected_renderer.get("location", "")
            self.saved_renderer_udn = self.selected_renderer.get("udn", "")
            self.saved_renderer_name = self.selected_renderer.get("name", "")
            self._save_state()
            services = self.selected_renderer["services"]
            features = []
            if "avtransport" in services:
                features.append("управление воспроизведением")
            if "rendering" in services:
                features.append("громкость ТВ")
            self.tv_hint.set_text("Доступно: " + (", ".join(features) if features else "описание получено, но стандартные команды управления не найдены"))
        elif self.selected_renderer is row.renderer:
            self.selected_renderer = None
            self.saved_renderer_location = ""
            self.saved_renderer_udn = ""
            self.saved_renderer_name = ""
            self._save_state()
            self.tv_hint.set_text("Выбор телевизора снят. Выберите устройство DLNA для управления и синхронизации громкости.")

    def _select_renderer(self, _list, row):
        self.selected_renderer = getattr(row, "renderer", None) if row else None
        if self.selected_renderer:
            self.saved_renderer_location = self.selected_renderer.get("location", "")
            self.saved_renderer_udn = self.selected_renderer.get("udn", "")
            self.saved_renderer_name = self.selected_renderer.get("name", "")
            self._save_state()
            services = self.selected_renderer["services"]
            features = []
            if "avtransport" in services:
                features.append("управление воспроизведением")
            if "rendering" in services:
                features.append("громкость ТВ")
            self.tv_hint.set_text("Доступно: " + (", ".join(features) if features else "описание получено, но стандартные команды управления не найдены"))

    def _dlna_action(self, _button, action):
        renderer = self.selected_renderer
        if not renderer:
            self.tv_hint.set_text("Сначала найдите и выберите телевизор.")
            return
        if action in ("play", "pause", "stop"):
            service = renderer["services"].get("avtransport")
            if not service:
                self.tv_hint.set_text("Телевизор не предоставляет UPnP AVTransport.")
                return
            command = {"play": "Play", "pause": "Pause", "stop": "Stop"}[action]
            args = {"InstanceID": "0"}
            if action in ("play", "pause"):
                args["Speed"] = "1"
            threading.Thread(target=self._soap_action, args=(renderer, service, command, args), daemon=True).start()
        elif action in ("vol_up", "vol_down"):
            service = renderer["services"].get("rendering")
            if not service:
                self.tv_hint.set_text("Телевизор не предоставляет UPnP RenderingControl.")
                return
            threading.Thread(target=self._tv_change_volume, args=(renderer, service, 5 if action == "vol_up" else -5), daemon=True).start()

    def _tv_set_uri_and_play(self, renderer, channel):
        service = renderer["services"]["avtransport"]
        ok = self._soap_action(renderer, service, "SetAVTransportURI", {
            "InstanceID": "0", "CurrentURI": channel.url, "CurrentURIMetaData": ""
        }, report=False)
        if ok:
            ok = self._soap_action(renderer, service, "Play", {"InstanceID": "0", "Speed": "1"}, report=False)
        GLib.idle_add(self.tv_hint.set_text, f"{'Команда отправлена' if ok else 'Команда не выполнена'} на ТВ: {renderer['name']}. DLNA управляет плеером самого телевизора; IPTV на ноутбуке запускается кнопкой «Воспроизвести».")

    def _tv_set_volume(self, renderer, service, value):
        ok = self._soap_action(renderer, service, "SetVolume", {
            "InstanceID": "0", "Channel": "Master", "DesiredVolume": str(value)
        }, report=False)
        if ok:
            GLib.idle_add(self.tv_hint.set_text, f"Громкость синхронизирована: ноутбук и ТВ — {value}%.")
        else:
            GLib.idle_add(self.tv_hint.set_text, "Не удалось синхронизировать громкость ТВ. Проверьте поддержку DLNA RenderingControl телевизором.")

    def _tv_change_volume(self, renderer, service, delta):
        current = self._soap_action(renderer, service, "GetVolume", {"InstanceID": "0", "Channel": "Master"}, report=False, response_value="CurrentVolume")
        if current is None:
            GLib.idle_add(self.tv_hint.set_text, "Телевизор не вернул уровень громкости.")
            return
        try:
            value = max(0, min(100, int(current) + delta))
        except ValueError:
            GLib.idle_add(self.tv_hint.set_text, "Телевизор вернул неизвестное значение громкости.")
            return
        ok = self._soap_action(renderer, service, "SetVolume", {"InstanceID": "0", "Channel": "Master", "DesiredVolume": str(value)}, report=False)
        GLib.idle_add(self.tv_hint.set_text, f"Громкость ТВ: {value}%" if ok else "Телевизор не принял команду изменения громкости.")

    def _soap_action(self, renderer, service, action, arguments, report=True, response_value=None):
        control_url = service.get("control", "")
        service_type = service.get("type", "")
        if not control_url or not service_type:
            return None if response_value else False
        body_args = "".join(f"<{key}>{escape(str(value))}</{key}>" for key, value in arguments.items())
        envelope = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
            f'<s:Body><u:{action} xmlns:u="{service_type}">{body_args}</u:{action}></s:Body></s:Envelope>'
        ).encode("utf-8")
        request = urllib.request.Request(control_url, data=envelope, headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPAction": f'"{service_type}#{action}"',
            "User-Agent": "IDC-TV-Player/0.2",
        }, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=6) as response:
                payload = response.read(1024 * 1024)
            if response_value:
                root = ET.fromstring(payload)
                return next((el.text for el in root.iter() if el.tag.endswith(response_value) and el.text), None)
            return True
        except (OSError, ValueError, ET.ParseError, urllib.error.URLError) as exc:
            if report:
                GLib.idle_add(self.tv_hint.set_text, f"Ошибка команды {action}: {exc}")
            return None if response_value else False

    def do_shutdown(self):
        self.stop_player()
        Gtk.Application.do_shutdown(self)


if __name__ == "__main__":
    IdcTvPley().run()