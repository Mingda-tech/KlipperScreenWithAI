"""Read-only printer privacy terms, with the current device's disclosures."""

import threading

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk, Pango

from ks_includes.media_privacy import privacy_snapshot, privacy_terms
from ks_includes.screen_panel import ScreenPanel


class Panel(ScreenPanel):
    def __init__(self, screen, title):
        super().__init__(screen, title or _("Privacy Terms"))
        self._read_token = None
        self.article = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=max(10, round(self._gtk.font_size * .55)))
        self.article.get_style_context().add_class("privacy-terms-page")
        self.scroll = self._gtk.ScrolledColumn(self.article, 32)
        self.content.add(self.scroll)

    def activate(self):
        token = self._read_token = object()
        client = self._screen.apiclient
        self._render(None)
        self.scroll.get_vadjustment().set_value(0)

        def read_notice():
            try:
                response = client.send_request("server/media_privacy", timeout=10)
            except Exception:
                response = None
            GLib.idle_add(self._loaded, token, response)

        threading.Thread(target=read_notice, daemon=True).start()

    def deactivate(self):
        self._read_token = None

    def _loaded(self, token, response):
        if token is self._read_token:
            snapshot = privacy_snapshot(response)
            if snapshot is not None:
                self._render(snapshot)
        return False

    def _render(self, snapshot):
        for child in self.article.get_children():
            self.article.remove(child)
        for index, (heading, body) in enumerate(privacy_terms(snapshot)):
            if index:
                self.article.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 0)
            section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=max(4, round(self._gtk.font_size * .23)))
            section.get_style_context().add_class("privacy-terms-section")
            if heading:
                section.pack_start(self._label(heading, "privacy-title"), False, False, 0)
            section.pack_start(self._label(body, "privacy-description"), False, False, 0)
            self.article.pack_start(section, False, False, 0)
        self.article.show_all()

    @staticmethod
    def _label(text, style):
        label = Gtk.Label(label=text, xalign=0)
        label.set_line_wrap(True)
        label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        label.set_max_width_chars(70)
        label.set_hexpand(True)
        label.get_style_context().add_class(style)
        return label
