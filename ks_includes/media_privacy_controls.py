"""Device-owned media permissions, separate from local AI detection."""

import threading

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk, Pango

from ks_includes.media_privacy import (
    SETTINGS, app_photo_access_notice, privacy_snapshot, setting_request, training_available, video_only_monitoring_available,
)


class MediaPrivacyControls:
    """Two independent permissions backed by one confirmed device snapshot."""

    def __init__(self, screen):
        self._screen, self._gtk = screen, screen.gtk
        self.labels = {}
        self._active = False
        self._generation = 0
        self._timer = None
        self._busy = False
        self._loading = False
        self._has_loaded = False
        self._available = False
        self._rendering = False
        self._dialog = None
        self.state = None
        self.switches = {}
        self._control_column = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)

        self.widget = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._add_switch("remoteMonitoringEnabled", _("Remote Live View"))
        self._add_switch("aiImprovementEnabled", _("Participate in AI Improvement"))

        self.labels["status"] = self._label("", "privacy-status")
        self.labels["status"].set_no_show_all(True)
        self.widget.pack_start(self.labels["status"], False, False, 0)
        for name, title, callback in (
            ("refresh", _("Retry"), lambda _widget: self.refresh()),
            ("retry", _("Retry Closing Media"), self._retry_close),
        ):
            action = self._gtk.Button("refresh", title, style="privacy-retry-button",
                                      scale=.45, position=Gtk.PositionType.LEFT)
            action.set_can_focus(True)
            action.set_halign(Gtk.Align.START)
            action.set_vexpand(False)
            action.set_size_request(-1, 48)
            action.connect("clicked", callback)
            action.show_all()
            action.set_no_show_all(True)
            self.widget.pack_start(action, False, False, 0)
            self.labels[name] = action

        details = self._terms_button()
        self.widget.pack_start(details, False, False, 0)
        self.labels["details"] = details
        self._render()

    @staticmethod
    def _label(text, style=None):
        label = Gtk.Label(label=text, xalign=0)
        label.set_hexpand(True)
        label.set_line_wrap(True)
        label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        label.set_halign(Gtk.Align.FILL)
        label.set_max_width_chars(64)
        if style:
            label.get_style_context().add_class(style)
        return label

    def _add_switch(self, key, title):
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=max(8, round(self._gtk.font_size * .5)))
        row.get_style_context().add_class("frame-item")
        row.get_style_context().add_class("privacy-setting-row")
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=max(4, round(self._gtk.font_size * .22)))
        text.set_valign(Gtk.Align.CENTER)
        text.pack_start(self._label(title, "privacy-title"), False, False, 0)
        detail = self._label("", "privacy-description")
        text.pack_start(detail, False, False, 0)
        self.labels[key] = detail
        row.pack_start(text, True, True, 0)
        switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        switch.get_accessible().set_name(title)
        switch.connect("state-set", self._on_toggle, key)
        switch.set_sensitive(False)
        self.switches[key] = switch
        self._control_column.add_widget(switch)
        row.pack_end(switch, False, False, 0)
        self.widget.pack_start(row, False, False, 0)

    def _terms_button(self):
        title = _("Privacy Terms")
        button = self._gtk.Button(style="privacy-navigation")
        button.get_style_context().add_class("frame-item")
        button.set_vexpand(False)
        button.set_can_focus(True)
        button.set_size_request(-1, 48)
        button.get_accessible().set_name(title)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=max(8, round(self._gtk.font_size * .5)))
        row.pack_start(self._label(title), True, True, 0)
        arrow = Gtk.Image.new_from_icon_name("go-next-symbolic", Gtk.IconSize.BUTTON)
        arrow.set_pixel_size(max(18, round(self._gtk.font_size * 1.1)))
        self._control_column.add_widget(arrow)
        row.pack_end(arrow, False, False, 0)
        button.add(row)
        button.connect("clicked", self._show_details)
        return button

    def activate(self):
        if self._timer is not None:
            GLib.source_remove(self._timer)
        self._active = True
        self._generation += 1
        self._busy = self._loading = False
        self._available = False
        self._has_loaded = False
        self._render()
        self.refresh()
        self._timer = GLib.timeout_add_seconds(5, self.refresh)

    def deactivate(self):
        self._active = False
        self._generation += 1
        self._busy = self._loading = False
        if self._timer is not None:
            GLib.source_remove(self._timer)
            self._timer = None
        self._close_dialog()

    def cancel_edit(self):
        # The screen lock may take over while the consent dialog is open.
        self._close_dialog()

    def _can_interact(self):
        locked = getattr(self._screen, "is_ui_locked", lambda: False)()
        return self._active and not locked

    def refresh(self):
        if not self._active:
            return False
        if self._loading or self._busy or self._dialog is not None:
            return True
        self._loading = True
        if self._has_loaded and not self._available:
            self._render()
        generation, client = self._generation, self._screen.apiclient

        def request():
            try:
                response = client.send_request("server/media_privacy", timeout=10)
            except Exception:
                response = None
            GLib.idle_add(self._loaded, generation, response)

        threading.Thread(target=request, daemon=True).start()
        return True

    def _loaded(self, generation, response):
        if generation != self._generation or not self._active:
            return False
        self._loading = False
        self._has_loaded = True
        snapshot = privacy_snapshot(response)
        self._available = snapshot is not None
        if snapshot is not None:
            self.state = snapshot
        self._render()
        return False

    def _render(self):
        self._rendering = True
        state = self.state or {}
        stopping = state.get("stopping") is True
        application_error = bool(state.get("applicationError"))
        for key, switch in self.switches.items():
            # Unknown values are not inferred from screen configuration.
            switch.set_active(state.get(key) is True)
            usable = (self._can_interact() and self._available and not self._busy
                      and not stopping and self._dialog is None)
            if key == "aiImprovementEnabled" and not state.get(key):
                usable = usable and training_available(state)
            if key == "remoteMonitoringEnabled" and not state.get(key):
                usable = usable and video_only_monitoring_available(state)
            if application_error and not state.get(key):
                usable = False
            switch.set_sensitive(usable)
        self._rendering = False
        self.labels["details"].set_sensitive(self._can_interact() and not self._busy and self._dialog is None)
        self.labels["refresh"].set_visible(self._has_loaded and not self._available and not self._busy)
        self.labels["refresh"].set_sensitive(not self._loading)
        can_retry_close = self._available and application_error and any(state.get(key) is False for key in SETTINGS)
        self.labels["retry"].set_visible(can_retry_close)
        self.labels["retry"].set_sensitive(can_retry_close and not self._busy)
        if self._busy:
            message = _("Applying privacy settings...")
        elif not self._has_loaded or (self._loading and not self._available):
            message = _("Loading privacy settings...")
        elif not self._available:
            message = _("Device settings unavailable.")
        elif application_error:
            message = _("Could not confirm that media transmission stopped.")
        elif stopping:
            message = _("Stopping media transmission...")
        elif state.get("cloudSyncPending") is True:
            message = _("Saved on printer. Waiting for cloud sync.")
        else:
            message = ""
        self.labels["status"].set_text(message)
        self.labels["status"].set_visible(bool(message))

        # Keep each capability warning next to the switch it explains.
        remote_detail = _("Let authorized accounts view live video in the MINGDA3D app.")
        training_detail = _("Send selected print images and detection results to MINGDA.")
        if self._available:
            if not video_only_monitoring_available(state):
                remote_detail = _("Update the SDK to use separate video and image permissions.")
            if not training_available(state):
                training_detail = _("The AI improvement program is currently unavailable.")
        for key, detail in (("remoteMonitoringEnabled", remote_detail), ("aiImprovementEnabled", training_detail)):
            self.labels[key].set_text(detail)
            self.switches[key].get_accessible().set_description(detail)

    def _on_toggle(self, switch, enabled, key):
        if self._rendering:
            return False
        if (key not in self.switches or not self._can_interact() or not self._available
                or self._busy or self._dialog is not None):
            return True
        if self.state.get("stopping") is True or enabled == self.state.get(key):
            return True
        snapshot = dict(self.state)
        if enabled:
            if self.state.get("applicationError"):
                return True
            if key == "aiImprovementEnabled" and not training_available(snapshot):
                return True
            if key == "remoteMonitoringEnabled" and not video_only_monitoring_available(snapshot):
                return True
            self._show_consent(key, snapshot)
        else:
            self._submit(key, False, snapshot)
        # Retain the confirmed device value until the SDK acknowledges the change.
        return True

    def _dialog_content(self, summary, detail):
        label = Gtk.Label(wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, justify=Gtk.Justification.CENTER,
                          max_width_chars=54, valign=Gtk.Align.CENTER)
        message = GLib.markup_escape_text("\n\n".join(filter(None, (summary, detail))))
        terms = GLib.markup_escape_text(_("Privacy Terms"))
        label.set_markup(f'{message}\n\n<a href="privacy-terms">{terms}</a>')
        label.connect("activate-link", self._read_consent_terms)
        scroll = self._gtk.ScrolledWindow(steppers=False)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.add(label)
        return scroll

    def _show_consent(self, key, snapshot):
        detail = ""
        if key == "aiImprovementEnabled":
            title, yes = _("Participate in AI Improvement"), _("Agree and Participate")
            summary = _("If you join, your printer will upload selected print images and detection results to "
                        "the MINGDA cloud to train and evaluate print defect detection models. You can leave at any time.")
            if not video_only_monitoring_available(snapshot):
                detail = _("Update the SDK to use separate video and image permissions.")
        else:
            title, yes = _("Allow remote live view?"), _("Allow Live View")
            summary = _("Let authorized accounts view live video in the MINGDA3D app.") + " " + app_photo_access_notice()
        content = self._dialog_content(summary, detail)
        self._dialog = self._gtk.Dialog(
            title,
            [{"name": yes, "response": Gtk.ResponseType.OK},
             {"name": _("Cancel"), "response": Gtk.ResponseType.CANCEL}],
            content, self._consent_response,
            key, snapshot, self._generation,
        )
        content.set_valign(Gtk.Align.FILL)
        self._dialog.get_widget_for_response(Gtk.ResponseType.CANCEL).grab_focus()
        content.get_vadjustment().set_value(0)
        self._render()

    def _read_consent_terms(self, label, uri):
        # Consume the link locally, including queued clicks from a dismissed dialog.
        if (uri == "privacy-terms" and self._dialog is not None
                and label.get_toplevel() is self._dialog and self._can_interact()):
            self._close_dialog()
            self._show_details(label)
        return True

    def _consent_response(self, dialog, response, key, snapshot, generation):
        if self._dialog is not dialog:
            return
        self._close_dialog()
        if (response == Gtk.ResponseType.OK and self._can_interact()
                and generation == self._generation):
            self._submit(key, True, snapshot, consent=True)
        else:
            self._render()

    def _show_details(self, _widget):
        if self._can_interact() and not self._busy and self._dialog is None:
            self._screen.show_panel("privacy_terms", _("Privacy Terms"))

    def _close_dialog(self):
        if self._dialog is not None:
            dialog, self._dialog = self._dialog, None
            self._gtk.remove_dialog(dialog)
        if self._active:
            self._render()

    def _submit(self, key, enabled, snapshot, consent=False):
        try:
            body = setting_request(snapshot, key, enabled, consent)
        except ValueError:
            self._render()
            return
        self._send(body)

    def _retry_close(self, _widget):
        if not self._can_interact() or not self._available or self._busy or not self.state.get("applicationError"):
            return
        body = {
            "protocolVersion": self.state["protocolVersion"],
            "privacyInstanceId": self.state["privacyInstanceId"],
            "baseRevision": self.state["revision"],
        }
        body.update({key: False for key in SETTINGS if self.state.get(key) is False})
        if len(body) > 3:
            self._send(body)

    def _send(self, body):
        self._busy = True
        self._generation += 1
        self._loading = False
        generation, client = self._generation, self._screen.apiclient
        self._render()

        def request():
            try:
                response = client.post_request("server/media_privacy", json=body, timeout=10)
                status = str(getattr(client, "status", ""))
            except Exception:
                response, status = None, ""
            GLib.idle_add(self._saved, generation, response, status)

        threading.Thread(target=request, daemon=True).start()

    def _saved(self, generation, response, status):
        if generation != self._generation or not self._active:
            return False
        self._busy = False
        snapshot = privacy_snapshot(response)
        self._available = snapshot is not None
        if snapshot is not None:
            self.state = snapshot
        else:
            message = _("Privacy settings could not be confirmed. Reloading device state.")
            if "409" in status:
                message = _("Privacy settings changed elsewhere. Review the latest settings before trying again.")
            self._screen.show_popup_message(message, 2)
        self._render()
        self.refresh()
        return False
