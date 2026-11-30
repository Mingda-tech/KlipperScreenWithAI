"""Printer-owned camera sharing permissions."""

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk

from ks_includes.media_privacy_controls import MediaPrivacyControls
from ks_includes.screen_panel import ScreenPanel


class Panel(ScreenPanel):
    def __init__(self, screen, title):
        super().__init__(screen, title or _("Camera Privacy"))
        self.media = MediaPrivacyControls(screen)
        scroll = self._gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.add(self.media.widget)
        self.content.add(scroll)

    def activate(self):
        self.media.activate()

    def deactivate(self):
        self.media.deactivate()

    def cancel_edit(self):
        self.media.cancel_edit()
