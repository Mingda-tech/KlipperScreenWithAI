# -*- coding: utf-8 -*-
"""AI Platform V3 status and policy client.

KlipperScreen presents Agent state and edits the Agent-owned policy. It does
not evaluate confidence, aggregate detections, or decide printer actions.
"""

import logging
import threading
import uuid
from copy import deepcopy

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk, Pango

from ks_includes.ai_detection_result import (
    DEFECT_MODEL_KEYS,
    canonical_defect_map,
    canonical_defect_type,
)
from ks_includes.screen_panel import ScreenPanel


PROTOCOL_VERSION = "AI_PLATFORM_V3"
POLICY_SCHEMA_VERSION = 3
AUTO_APPLY_DELAY_MS = 350
DEFECT_TYPES = tuple(DEFECT_MODEL_KEYS)
DEFECT_NAMES = {
    "SPAGHETTI": "Spaghetti Detection",
    "NOZZLE_BLOB": "Nozzle Blob",
    "FOREIGN_OBJECT": "Foreign Object",
    "UNDER_EXTRUSION": "Under Extrusion",
    "OVER_EXTRUSION": "Over Extrusion",
    "WARPING": "Warping",
}
DEFECT_DESCRIPTIONS = {
    "SPAGHETTI": "Detects tangled filament caused by failed prints.",
    "NOZZLE_BLOB": "Detects material building up around the nozzle.",
    "FOREIGN_OBJECT": "Checks the build plate for foreign objects before printing.",
    "UNDER_EXTRUSION": "Detects gaps caused by insufficient extrusion.",
    "OVER_EXTRUSION": "Detects excess material caused by too much extrusion.",
    "WARPING": "Detects print edges lifting off the build plate.",
}
REASON_NAMES = {
    "DISABLED_BY_USER": "Disabled by user",
    "UNSUPPORTED_MODEL": "Unsupported printer model",
    "AGENT_OFFLINE": "AI Agent unavailable",
    "NPU_OFFLINE": "NPU unavailable",
    "RUNTIME_UPGRADE_REQUIRED": "AI Platform V3 is required",
    "RUNTIME_ERROR": "NPU unavailable",
    "NO_CAMERA": "No camera",
    "CAMERA_UNAVAILABLE": "Camera unavailable",
    "NOT_PRINTING": "Printer is not printing",
    "DETECTION_PENDING": "Waiting for the first AI detection",
    "DETECTION_STALE": "AI detection results are delayed",
    "CAPTURE_OR_INFERENCE_FAILED": "Camera capture or AI inference failed",
    "STALE_FRAME": "Camera snapshot is stale",
    "PRINT_SESSION_UNAVAILABLE": "Print session is unavailable",
    "PRINT_STATE_UNAVAILABLE": "Print state is unavailable",
    "MODEL_VERSION_MISMATCH": "AI model version mismatch",
    "PRINT_MUTED": "Muted for this print",
    "NO_ENABLED_DEFECTS": "All detection types are disabled",
    "NO_VALID_POLICY": "No valid AI policy",
    "POLICY_NOT_READY": "No valid AI policy",
    "POLICY_SIGNATURE_INVALID": "Policy verification failed",
}
SYNC_ONLY_REASONS = {
    "CLOUD_OFFLINE", "CLOUD_SYNC_FAILED", "CLOUD_SYNC_PENDING",
    "CLOUD_PROFILE_UNAVAILABLE", "CLOUD_UNAVAILABLE", "LOCAL_PENDING_SYNC",
    "PACKAGE_UPGRADE_REQUIRED", "PENDING_CLOUD",
    "POLICY_PENDING_SYNC", "POLICY_SYNC_FAILED", "POLICY_SYNC_PENDING",
    "SYNC_CONFLICT", "SYNC_FAILED", "SYNC_FAILED_USING_LOCAL",
    "WAITING_FOR_CLOUD_SYNC",
}
POLICY_TRUST_LOADING = {
    "BOOTSTRAPPING", "INITIALIZING", "LOADING", "LOADING_CACHE",
}
POLICY_TRUST_UNAVAILABLE = {
    "CACHE_CORRUPT", "INVALID", "NO_VALID_POLICY", "POLICY_NOT_READY",
    "SIGNATURE_INVALID", "UNAVAILABLE",
}
POLICY_TRUST_DEGRADED = {
    "CACHE_CORRUPT", "DEGRADED", "SAFE_DEGRADED", "SIGNATURE_INVALID",
    "UNAVAILABLE", "VALID_DEGRADED",
}
SYNC_PENDING_STATES = {
    "CLOUD_OFFLINE", "CLOUD_SYNC_PENDING", "LOCAL_APPLIED_PENDING",
    "LOCAL_ONLY", "LOCAL_PENDING_SYNC", "PENDING", "PENDING_CLOUD",
    "QUEUED", "RETRYING", "WAITING_FOR_CLOUD_SYNC",
}
SYNC_FAILED_STATES = {
    "CLOUD_PROFILE_UNAVAILABLE", "CLOUD_SYNC_FAILED", "ERROR", "FAILED",
    "FAILED_PERMANENT", "FAILED_RETRYABLE", "PACKAGE_UPGRADE_REQUIRED",
    "SYNC_FAILED", "SYNC_FAILED_USING_LOCAL",
}


def _translation_strings():
    """Keep dynamic strings discoverable by the gettext extractor."""
    _("Disabled by user")
    _("Unsupported printer model")
    _("AI Agent unavailable")
    _("NPU unavailable")
    _("No camera")
    _("Camera unavailable")
    _("Printer is not printing")
    _("Waiting for the first AI detection")
    _("AI detection results are delayed")
    _("Camera capture or AI inference failed")
    _("Camera snapshot is stale")
    _("Print session is unavailable")
    _("Print state is unavailable")
    _("AI model version mismatch")
    _("Muted for this print")
    _("All detection types are disabled")
    _("No valid AI policy")
    _("Policy verification failed")
    _("Spaghetti Detection")
    _("Nozzle Blob")
    _("Under Extrusion")
    _("Over Extrusion")
    _("Warping")
    _("Foreign Object")
    _("Detects tangled filament caused by failed prints.")
    _("Detects material building up around the nozzle.")
    _("Checks the build plate for foreign objects before printing.")
    _("Detects gaps caused by insufficient extrusion.")
    _("Detects excess material caused by too much extrusion.")
    _("Detects print edges lifting off the build plate.")
    _("AI Platform V3 is required")


def _unwrap_response(response, expected_key=None):
    """Unwrap one response without mistaking nested status policy for status."""
    if not isinstance(response, dict):
        return None
    result = response.get("result", response.get("data", response))
    if not isinstance(result, dict):
        return None
    if expected_key and isinstance(result.get(expected_key), dict):
        return result[expected_key]
    return result


def _policy_version(policy):
    try:
        return max(0, int((policy or {}).get("policyVersion") or 0))
    except (TypeError, ValueError):
        return 0


def _sensitivity(value, fallback=None):
    level = str(value or "").upper()
    return level if level in ("HIGH", "MEDIUM", "LOW") else fallback


def _defect_settings_map(policy, key):
    entries = canonical_defect_map(policy.get(key))
    return {kind: item for kind, item in entries.items() if isinstance(item, dict)}


class SensitivityChoices(Gtk.Box):
    """Display the effective level and remember which level the device supplied."""

    def __init__(self, title, on_changed):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, homogeneous=True, spacing=2)
        self.get_style_context().add_class("ai-choice-strip")
        self.buttons = {}
        group = None
        for value, text in (("HIGH", _("High")), ("MEDIUM", _("Medium")), ("LOW", _("Low"))):
            button = Gtk.RadioButton.new_with_label_from_widget(group, text)
            button.set_mode(False)
            button.set_size_request(44, 44)
            button.get_style_context().add_class("ai-choice")
            button.get_accessible().set_name("{}: {}".format(title, text))
            label = button.get_child()
            label.set_line_wrap(True)
            label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
            label.set_justify(Gtk.Justification.CENTER)
            self.pack_start(button, True, True, 0)
            self.buttons[value] = button
            group = button
        self.load("MEDIUM")
        for button in self.buttons.values():
            button.connect("toggled", on_changed)

    def load(self, value):
        self.loaded_value = value
        self.buttons[value].set_active(True)

    def get_active_id(self):
        return next(value for value, button in self.buttons.items() if button.get_active())


class Panel(ScreenPanel):
    def __init__(self, screen, title):
        super().__init__(screen, title)
        self.menu = ["main_menu"]
        self._active = False
        self._client = screen.apiclient
        self._refresh_generation = None
        self._refresh_pending = False
        self._updating_controls = False
        self._apply_timer = None
        self._save_request_id = None
        self._unconfirmed_settings = None
        self._action_mode_override = None
        self._dirty = False
        self._policy_loaded = False
        self._protocol_ready = False
        self._status_request_ok = False
        self._policy_compatible = False
        # KlipperScreen can reinitialize this same panel object for a different printer.
        self._policy_generation = getattr(self, "_policy_generation", -1) + 1
        self._baseline_settings = None
        self._icon_cache = {}
        self.status_timeout = None
        self.status = {}
        self.policy = {}
        self.supported_defects = set()
        self.labels["main_menu"] = self._build_main_page()
        self._update_control_sensitivity()
        self._set_icon("status_icon", "info", 1.35)
        self.content.add(self.labels["main_menu"])

    @staticmethod
    def _defect_key(defect_type):
        return defect_type.lower()

    def _build_main_page(self):
        short_screen = self._screen.height <= 600
        gap = 4 if short_screen else 10
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=gap)
        page.get_style_context().add_class("ai-page")
        if short_screen:
            page.get_style_context().add_class("ai-page-short")
        page.pack_start(self._build_status_bar(), False, False, 0)

        defects = self._build_defects_panel()
        self.labels["defects_panel"] = defects

        scroll = self._gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.add(defects)
        page.pack_start(scroll, True, True, 0)
        return page

    def _build_status_bar(self):
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        bar.get_style_context().add_class("ai-status-bar")
        bar.get_style_context().add_class("ai-status-loading")
        self.labels["status_bar"] = bar

        icon_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        icon_box.set_halign(Gtk.Align.CENTER)
        icon_box.set_valign(Gtk.Align.CENTER)
        icon_box.get_style_context().add_class("ai-status-icon")
        self.labels["status_icon"] = Gtk.Image()
        icon_box.pack_start(self.labels["status_icon"], True, True, 0)
        bar.pack_start(icon_box, False, False, 0)

        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        text.set_valign(Gtk.Align.CENTER)
        self.labels["status"] = Gtk.Label(label=_("Checking..."))
        self.labels["status"].get_style_context().add_class("ai-status-title")
        self.labels["status"].set_halign(Gtk.Align.START)
        self.labels["status"].set_xalign(0)
        self.labels["status_detail"] = Gtk.Label()
        self.labels["status_detail"].set_halign(Gtk.Align.START)
        self.labels["status_detail"].set_xalign(0)
        self.labels["status_detail"].set_line_wrap(True)
        self.labels["status_detail"].set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.labels["status_detail"].set_ellipsize(Pango.EllipsizeMode.END)
        self.labels["status_detail"].set_single_line_mode(True)
        self.labels["status_detail"].set_no_show_all(True)
        self.labels["status_detail"].get_style_context().add_class("ai-muted")
        text.pack_start(self.labels["status"], False, False, 0)
        text.pack_start(self.labels["status_detail"], False, False, 0)
        bar.pack_start(text, True, True, 0)

        master = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        master.set_valign(Gtk.Align.CENTER)
        master.get_style_context().add_class("ai-master-control")
        enabled_label = Gtk.Label()
        enabled_label.set_markup("<b>{}</b>".format(GLib.markup_escape_text(_("Enabled"))))
        self.labels["enabled"] = self._switch(_("Enabled"))
        self.labels["enabled"].connect("notify::active", self._on_enabled_changed)
        master.pack_start(enabled_label, False, False, 0)
        master.pack_start(self.labels["enabled"], False, False, 0)
        bar.pack_end(master, False, False, 0)
        return bar

    def _sensitivity_row(self, defect_type):
        row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        row.get_style_context().add_class("ai-sensitivity-row")
        title = _("Sensitivity")
        label = Gtk.Label(label=title, xalign=0)
        label.set_line_wrap(True)
        label.get_style_context().add_class("ai-field-label")
        row.pack_start(label, False, False, 0)
        name = "{}: {}".format(_(DEFECT_NAMES[defect_type]), title)
        control = SensitivityChoices(name, self._on_choice_changed)
        control.set_halign(Gtk.Align.START)
        control.set_size_request(
            round(min(self._gtk.content_width * 0.68, self._gtk.font_size * 24)), -1
        )
        self.labels["defect_{}_sensitivity".format(self._defect_key(defect_type))] = control
        row.pack_start(control, True, True, 0)
        return row

    def _build_defects_panel(self):
        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        panel.get_style_context().add_class("ai-settings-panel")
        panel.get_style_context().add_class("ai-defects-card")
        panel.set_valign(Gtk.Align.START)
        intro = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        intro.get_style_context().add_class("ai-intro")
        header = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        title = self._section_title(_("AI Detection"))
        title.set_valign(Gtk.Align.CENTER)
        header.pack_start(title, True, True, 0)
        action = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        action.set_halign(Gtk.Align.END)
        action.set_valign(Gtk.Align.CENTER)
        spinner = Gtk.Spinner()
        spinner.set_size_request(max(16, round(self._gtk.font_size * .7)), -1)
        spinner.get_accessible().set_name(_("Applying on this printer"))
        self.labels["action_saving"] = spinner
        action.pack_start(spinner, False, False, 0)
        action_label = Gtk.Label(label=_("Auto Pause"))
        action_label.set_line_wrap(True)
        action_label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        action_label.set_max_width_chars(18)
        action_label.get_style_context().add_class("ai-action-label")
        action.pack_start(action_label, False, False, 0)
        self.labels["auto_pause"] = self._switch(_("Auto Pause"))
        self.labels["auto_pause"].connect("notify::active", self._on_auto_pause_changed)
        action.pack_end(self.labels["auto_pause"], False, False, 0)
        header.pack_end(action, False, False, 0)
        header.connect("size-allocate", self._on_intro_size_allocate, title, action)
        intro.pack_start(header, False, False, 0)
        description = self._description(_(
            "Monitors for print defects and can notify you or pause printing."
        ))
        self.labels["ai_description"] = description
        intro.pack_start(description, False, False, 0)
        panel.pack_start(intro, False, False, 0)
        state = Gtk.Label(label=_("Checking..."))
        state.set_halign(Gtk.Align.START)
        state.set_xalign(0)
        state.set_line_wrap(True)
        state.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        state.set_no_show_all(True)
        state.show()
        self.labels["defects_state"] = state
        panel.pack_start(state, False, False, 8)
        for defect_type in DEFECT_TYPES:
            panel.pack_start(self._build_defect_row(defect_type), False, False, 0)
        return panel

    @staticmethod
    def _on_intro_size_allocate(header, allocation, title, action):
        # Use a second line for long translations instead of shrinking touch targets.
        required = title.get_preferred_width()[1] + action.get_preferred_width()[1] + header.get_spacing()
        orientation = Gtk.Orientation.HORIZONTAL if allocation.width >= required else Gtk.Orientation.VERTICAL
        if header.get_orientation() != orientation:
            header.set_orientation(orientation)

    def _build_defect_row(self, defect_type):
        key = self._defect_key(defect_type)
        row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        row.get_style_context().add_class("ai-defect-row")
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        name = Gtk.Label(xalign=0)
        name.set_markup("<b>{}</b>".format(GLib.markup_escape_text(_(DEFECT_NAMES[defect_type]))))
        name.set_line_wrap(True)
        header.pack_start(name, True, True, 0)
        switch = self._switch(_(DEFECT_NAMES[defect_type]))
        switch.connect("notify::active", self._on_enabled_changed)
        self.labels["defect_{}_enabled".format(key)] = switch
        header.pack_end(switch, False, False, 0)
        row.pack_start(header, False, False, 0)
        description = self._description(_(DEFECT_DESCRIPTIONS[defect_type]))
        self.labels["defect_{}_description".format(key)] = description
        row.pack_start(description, False, False, 0)

        settings = self._sensitivity_row(defect_type)
        row.pack_start(settings, False, False, 0)
        self.labels["defect_{}_settings".format(key)] = settings
        if defect_type == "FOREIGN_OBJECT":
            preflight = Gtk.Label(xalign=0)
            preflight.set_line_wrap(True)
            preflight.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
            preflight.get_style_context().add_class("ai-muted")
            row.pack_start(preflight, False, False, 0)
            self.labels["preflight"] = preflight

        row.show_all()
        settings.set_no_show_all(True)
        row.hide()
        row.set_no_show_all(True)
        self.labels["defect_{}_row".format(key)] = row
        return row

    @staticmethod
    def _description(text):
        label = Gtk.Label(label=text, xalign=0)
        label.set_line_wrap(True)
        label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        label.set_max_width_chars(1)
        label.get_style_context().add_class("ai-description")
        return label

    @staticmethod
    def _section_title(title):
        label = Gtk.Label()
        label.set_markup("<b>{}</b>".format(GLib.markup_escape_text(title)))
        label.set_halign(Gtk.Align.START)
        label.set_xalign(0)
        label.get_style_context().add_class("ai-section-title")
        return label

    @staticmethod
    def _set_optional_text(label, text):
        label.set_text(text)
        label.set_visible(bool(text))

    @staticmethod
    def _replace_style_class(widget, classes, active_class):
        context = widget.get_style_context()
        for style_class in classes:
            context.remove_class(style_class)
        context.add_class(active_class)

    def _switch(self, accessible_name):
        switch = Gtk.Switch()
        switch.get_style_context().add_class("ai-compact-switch")
        switch.set_valign(Gtk.Align.CENTER)
        switch.set_size_request(
            max(72, round(self._gtk.font_size * 3.25)),
            max(44, round(self._gtk.font_size * 1.8)),
        )
        switch.get_accessible().set_name(accessible_name)
        return switch

    def activate(self):
        self._active = True
        self.refresh()
        if self.status_timeout is not None:
            GLib.source_remove(self.status_timeout)
        self.status_timeout = GLib.timeout_add_seconds(15, self.refresh)

    def deactivate(self):
        self._active = False
        if self._apply_timer is not None:
            GLib.source_remove(self._apply_timer)
            self._apply_changes()
        self._refresh_pending = False
        if self.status_timeout:
            GLib.source_remove(self.status_timeout)
            self.status_timeout = None

    def process_update(self, action, data):
        if action in (
            "notify_server_info", "notify_klippy_ready", "notify_ai_status_updated",
            "notify_ai_policy_applied", "notify_ai_preflight_result",
        ):
            self.refresh()

    def refresh(self):
        if not self._active:
            return False
        if self._refresh_generation is not None:
            self._refresh_pending = True
            return True
        generation = self._policy_generation
        self._refresh_generation = generation
        client = self._client

        def request():
            status = self._request(client, "server/ai_detection/status")
            policy = self._request(client, "server/ai_detection/policy")
            GLib.idle_add(
                self._apply_response, status, policy, generation
            )

        threading.Thread(target=request, daemon=True).start()
        return True

    @staticmethod
    def _request(client, endpoint):
        try:
            response = client.send_request(endpoint)
            return response if isinstance(response, dict) else None
        except Exception as error:
            logging.warning("AI Platform V3 endpoint %s unavailable: %s", endpoint, error)
            return None

    def _apply_response(self, status_response, policy_response, generation):
        if generation != self._policy_generation:
            if self._refresh_generation == generation:
                self._refresh_generation = None
                self._refresh_pending = False
                self.refresh()
            return False
        self._refresh_generation = None
        status = _unwrap_response(status_response, "status")
        policy = _unwrap_response(policy_response, "policy")
        self._status_request_ok = status is not None
        self.status = status if status is not None else {}
        status_v3 = bool(
            self._status_request_ok
            and self.status.get("protocolVersion") == PROTOCOL_VERSION
            and str(self.status.get("policySchemaVersion") or "") == str(POLICY_SCHEMA_VERSION)
        )
        policy_v3 = bool(
            policy is not None
            and policy.get("protocolVersion") == PROTOCOL_VERSION
            and str(policy.get("policySchemaVersion") or "") == str(POLICY_SCHEMA_VERSION)
        )
        current_policy = policy_v3 and _policy_version(policy) >= _policy_version(self.policy)
        self._policy_compatible = policy_v3
        self._protocol_ready = status_v3 and current_policy

        if current_policy and not self._dirty and not self._save_request_id:
            self.policy = policy
            self._apply_policy()
            if self._unconfirmed_settings is not None:
                if self._baseline_settings != self._unconfirmed_settings and self._client is self._screen.apiclient:
                    self._screen.show_popup_message(_("Settings could not be applied"), 2)
                self._unconfirmed_settings = None
        else:
            self._update_control_sensitivity()
        self._apply_status()
        self._update_defect_rows()
        if self._refresh_pending and self._active:
            self._refresh_pending = False
            GLib.idle_add(self._run_pending_refresh)
        return False

    def _run_pending_refresh(self):
        self.refresh()
        return False

    def _agent_policy_value(self, key, policy=None):
        status_policy = self.status.get("policy")
        if not isinstance(status_policy, dict):
            status_policy = {}
        sources = [policy] if isinstance(policy, dict) else []
        sources.extend((self.status, status_policy, self.policy))
        for source in sources:
            if isinstance(source, dict) and source.get(key) is not None:
                return source.get(key)
        return None

    def _policy_trust_state(self, policy=None):
        return str(self._agent_policy_value("policyTrustState", policy) or "").upper()

    def _legacy_policy_unconfigured(self, policy=None):
        candidate = policy if isinstance(policy, dict) else self.policy
        if not isinstance(candidate, dict):
            candidate = {}
        status_policy = self.status.get("policy")
        if not candidate and isinstance(status_policy, dict):
            candidate = status_policy
        supported = candidate.get("supportedDefectTypes") or []
        model_version = str(candidate.get("modelVersion") or "").upper()
        return bool(
            not supported
            and model_version == "UNCONFIGURED"
            and (candidate.get("safeDegraded") or self.status.get("safeDegraded"))
        )

    def _no_valid_policy(self, policy=None):
        trust_state = self._policy_trust_state(policy)
        return bool(
            trust_state in POLICY_TRUST_UNAVAILABLE
            or self._legacy_policy_unconfigured(policy)
        )

    def _runtime_reason(self):
        reason = str(self.status.get("notWatchingReason") or "").upper()
        sync_only = reason in SYNC_ONLY_REASONS
        if sync_only:
            reason = ""
        if self._policy_trust_state() in (
            "POLICY_SIGNATURE_INVALID", "SIGNATURE_INVALID"
        ):
            reason = "POLICY_SIGNATURE_INVALID"
        elif self._no_valid_policy():
            reason = "NO_VALID_POLICY"
        return reason or None, sync_only

    def _policy_sync_state(self, policy=None):
        if isinstance(policy, dict):
            state = policy.get("policySyncState")
            if state is None:
                state = policy.get("applyStatus")
        else:
            state = self._agent_policy_value("policySyncState")
            if state is None:
                state = self._agent_policy_value("applyStatus")
        return str(state or "").upper()

    def _policy_sync_error(self, policy=None):
        return str(self._agent_policy_value("policySyncError", policy) or "").strip()

    def _policy_outbox_depth(self, policy=None):
        try:
            return max(
                0,
                int(self._agent_policy_value("policyOutboxDepth", policy) or 0),
            )
        except (TypeError, ValueError):
            return 0

    def _apply_status(self):
        online = bool(
            self._status_request_ok
            and self.status.get("protocolVersion") == PROTOCOL_VERSION
            and str(self.status.get("policySchemaVersion") or "") == str(POLICY_SCHEMA_VERSION)
        )
        reason, sync_only_reason = self._runtime_reason() if online else (None, False)
        trust_state = self._policy_trust_state()
        loading_policy = online and trust_state in POLICY_TRUST_LOADING and not reason
        sync_state = self._policy_sync_state()
        cloud_sync_only = bool(
            sync_state in SYNC_PENDING_STATES
            or sync_state in SYNC_FAILED_STATES
            or sync_state in ("CONFLICT", "REBASING", "SYNCING")
            or self._policy_sync_error()
            or self._policy_outbox_depth() > 0
        )
        reported_watching = self.status.get("watching")
        if (sync_only_reason or cloud_sync_only) and not reason:
            watching = online
        elif isinstance(reported_watching, bool):
            watching = reported_watching and not reason and not loading_policy
        else:
            watching = online and not reason and not loading_policy
        safe_degraded = self._safe_degraded() if online else False
        if loading_policy:
            state_text = _("Checking...")
            icon_name = "info"
        elif watching:
            state_text = _("Watching")
            icon_name = "warning" if safe_degraded else "check_pass"
        elif online:
            state_text = _("Not Watching")
            icon_name = "warning" if safe_degraded else "info"
        else:
            state_text = _("Offline")
            icon_name = "check_fail"
        self.labels["status"].set_markup(
            "<b>{}</b>".format(GLib.markup_escape_text(state_text))
        )
        self._set_icon("status_icon", icon_name, 1.35)
        if loading_policy:
            status_class = "ai-status-loading"
        elif watching and not safe_degraded:
            status_class = "ai-status-watching"
        elif online:
            status_class = "ai-status-idle"
        else:
            status_class = "ai-status-offline"
        self._replace_style_class(
            self.labels["status_bar"],
            ("ai-status-loading", "ai-status-watching", "ai-status-idle", "ai-status-offline"),
            status_class,
        )
        details = []
        if loading_policy:
            details.append(_("AI configuration is being prepared"))
        elif reason:
            details.append(_(REASON_NAMES.get(reason, reason)))
        if not online:
            details.append(_("AI Platform V3 is required") if self._status_request_ok
                           else _("AI Agent unavailable"))
        if online and not self._policy_compatible:
            details.append(_("Settings unavailable"))
        if safe_degraded and not reason:
            details.append("{} · {}".format(_("Safe mode"), _("Notify Only")))
        self._set_optional_text(self.labels["status_detail"], " · ".join(details))

    def _apply_policy(self):
        self._updating_controls = True
        try:
            self._action_mode_override = None
            supported = self.policy.get("supportedDefectTypes")
            if not isinstance(supported, list):
                supported = list((self.policy.get("defectPolicies") or {}).keys())
            macro_state = str(self.policy.get("macroCapabilityState") or "").upper()
            macro_supported = self.policy.get("macroSupportedDefectTypes")
            if (
                macro_state not in ("READY", "UNAVAILABLE")
                or not isinstance(macro_supported, list)
            ):
                supported = []
            else:
                macro_supported = {
                    canonical_defect_type(item) for item in macro_supported
                    if canonical_defect_type(item) in DEFECT_TYPES
                }
                supported = [
                    canonical_defect_type(item) for item in supported
                    if canonical_defect_type(item) in macro_supported
                ]
            self.supported_defects = {
                canonical_defect_type(item) for item in supported
                if canonical_defect_type(item) in DEFECT_TYPES
            }
            self.labels["enabled"].set_active(
                bool(self.supported_defects and self.policy.get("enabled", True))
            )
            default_sensitivity = self._policy_defaults()["sensitivity"]
            overrides = _defect_settings_map(self.policy, "defectOverrides")
            effective = _defect_settings_map(self.policy, "defectPolicies")
            for defect_type in DEFECT_TYPES:
                key = self._defect_key(defect_type)
                override = overrides.get(defect_type, {})
                self.labels["defect_{}_enabled".format(key)].set_active(
                    bool(override.get("enabled", True))
                )
                level = (_sensitivity(effective.get(defect_type, {}).get("sensitivity"))
                         or _sensitivity(override.get("sensitivity"), default_sensitivity))
                self.labels["defect_{}_sensitivity".format(key)].load(level)
            self._policy_loaded = True
            self._dirty = False
            self._baseline_settings = self._settings_snapshot()
        finally:
            self._updating_controls = False
        self._update_defect_rows()
        self._update_control_sensitivity()

    def _safe_degraded(self):
        status_policy = self.status.get("policy")
        if not isinstance(status_policy, dict):
            status_policy = {}
        return bool(
            self._policy_trust_state() in POLICY_TRUST_DEGRADED
            or self.status.get("safeDegraded") or status_policy.get("safeDegraded")
            or (self._policy_compatible and self.policy.get("safeDegraded"))
        )

    def _update_control_sensitivity(self):
        controls_ready = bool(
            self._protocol_ready and self.supported_defects
            and not self._no_valid_policy()
        )
        subordinate_ready = controls_ready and self.labels["enabled"].get_active()
        context = self.labels["defects_panel"].get_style_context()
        if subordinate_ready:
            context.remove_class("ai-card-disabled")
        else:
            context.add_class("ai-card-disabled")
        # A short write lock prevents duplicate input without changing the displayed policy state.
        saving = bool(self._save_request_id)
        for widget, temporarily_locked in (
            (self.labels["enabled"], saving and controls_ready),
            (self.labels["defects_panel"], saving and subordinate_ready),
        ):
            style = widget.get_style_context()
            if temporarily_locked:
                style.add_class("ai-save-lock")
            else:
                style.remove_class("ai-save-lock")
        self.labels["enabled"].set_sensitive(controls_ready and not saving)
        self.labels["auto_pause"].set_sensitive(subordinate_ready and not saving)
        for defect_type in DEFECT_TYPES:
            key = self._defect_key(defect_type)
            supported = defect_type in self.supported_defects
            editable = subordinate_ready and supported and not saving
            self.labels["defect_{}_enabled".format(key)].set_sensitive(editable)
            self.labels["defect_{}_settings".format(key)].set_sensitive(editable)
        self._update_auto_pause()

    def _configured_action_modes(self):
        if self._action_mode_override is not None:
            return {self._action_mode_override}
        default = self._policy_defaults()["actionMode"]
        overrides = _defect_settings_map(self.policy, "defectOverrides")
        modes = set()
        for defect_type in self.supported_defects:
            key = self._defect_key(defect_type)
            if self.labels["defect_{}_enabled".format(key)].get_active():
                action = str(overrides.get(defect_type, {}).get("actionMode") or "").upper()
                modes.add(action if action in ("AUTO_PAUSE", "NOTIFY_ONLY") else default)
        return modes or {default}

    def _update_auto_pause(self):
        spinner = self.labels["action_saving"]
        if self._dirty or self._save_request_id:
            spinner.start()
        else:
            spinner.stop()
        if not self._policy_loaded:
            return
        modes = self._configured_action_modes()
        auto_pause = "AUTO_PAUSE" in modes
        updating = self._updating_controls
        self._updating_controls = True
        try:
            self.labels["auto_pause"].set_active(auto_pause)
        finally:
            self._updating_controls = updating

        allowed = self._agent_policy_value("allowedActions")
        pause_unavailable = self._safe_degraded() or (
            isinstance(allowed, (list, tuple)) and "PAUSE" not in {str(item).upper() for item in allowed}
        )
        if not self.labels["enabled"].get_active():
            text = _("AI detection is disabled. Your settings are kept.")
        elif pause_unavailable:
            text = _("Auto Pause is unavailable. Detections will only send notifications.")
        elif len(modes) > 1:
            text = _("Some detection types use Auto Pause. Change this switch to apply to all.")
        elif auto_pause:
            text = _("Pauses printing and notifies you about critical defects.")
        else:
            text = _("Notifies you when a defect is detected. Printing continues.")
        self.labels["ai_description"].set_text(text)
        self.labels["auto_pause"].get_accessible().set_description(text)

    def _update_defect_rows(self):
        if not self._policy_loaded:
            self.labels["defects_state"].set_text(_("Checking..."))
            self.labels["defects_state"].show()
            return
        empty_text = _("No valid AI policy") if self._no_valid_policy() else _(
            "No detection types are available for this printer"
        )
        self.labels["defects_state"].set_text(empty_text)
        has_supported_defects = bool(self.supported_defects)
        self.labels["defects_state"].set_visible(not has_supported_defects)
        for defect_type in DEFECT_TYPES:
            key = self._defect_key(defect_type)
            supported = defect_type in self.supported_defects
            self.labels["defect_{}_row".format(key)].set_visible(supported)
            enabled = self.labels["defect_{}_enabled".format(key)].get_active()
            expanded = supported and enabled and self.labels["enabled"].get_active()
            self.labels["defect_{}_settings".format(key)].set_visible(expanded)
            if defect_type == "FOREIGN_OBJECT":
                preflight = self.labels["preflight"]
                preflight.set_text(_(
                    "Safe mode is active. The pre-print check will notify only and will not block printing."
                ) if self._safe_degraded() else _(
                    "For the pre-print foreign-object check, Critical blocks printing only when Auto Pause is selected."
                ))
                preflight.set_visible(expanded)
        self._update_auto_pause()

    def _schedule_apply(self):
        if self._updating_controls or self._save_request_id or not self._protocol_ready:
            return
        if self._apply_timer is not None:
            GLib.source_remove(self._apply_timer)
            self._apply_timer = None
        self._dirty = self._settings_snapshot() != self._baseline_settings
        if self._dirty:
            self._apply_timer = GLib.timeout_add(AUTO_APPLY_DELAY_MS, self._apply_changes)
        self._update_auto_pause()

    def _on_auto_pause_changed(self, switch, param):
        if self._updating_controls:
            return
        self._action_mode_override = "AUTO_PAUSE" if switch.get_active() else "NOTIFY_ONLY"
        self._schedule_apply()

    def _on_enabled_changed(self, switch, param):
        if self._updating_controls:
            return
        self._schedule_apply()
        self._update_defect_rows()
        self._update_control_sensitivity()

    def _on_choice_changed(self, button):
        if not self._updating_controls and button.get_active():
            self._schedule_apply()

    def _set_icon(self, label_key, icon_name, scale):
        cache_key = (icon_name, scale)
        pixbuf = self._icon_cache.get(cache_key)
        if pixbuf is None:
            size = round(self._gtk.font_size * scale)
            pixbuf = self._gtk.PixbufFromIcon(icon_name, size, size)
            self._icon_cache[cache_key] = pixbuf
        if pixbuf is not None:
            self.labels[label_key].set_from_pixbuf(pixbuf)
        else:
            self.labels[label_key].clear()

    def _build_defect_overrides(self):
        saved = _defect_settings_map(self.policy, "defectOverrides")
        # The endpoint replaces the complete map, including currently hidden types.
        overrides = deepcopy(saved)
        for defect_type in DEFECT_TYPES:
            if defect_type not in self.supported_defects:
                continue
            key = self._defect_key(defect_type)
            item = overrides.setdefault(defect_type, {})
            item["enabled"] = self.labels["defect_{}_enabled".format(key)].get_active()
            previous = saved.get(defect_type, {})
            control = self.labels["defect_{}_sensitivity".format(key)]
            sensitivity = control.get_active_id()
            if sensitivity == control.loaded_value:
                # Leave an inherited level inherited when editing another field.
                sensitivity = _sensitivity(previous.get("sensitivity"))
            if sensitivity is not None:
                item["sensitivity"] = sensitivity
            else:
                item.pop("sensitivity", None)
        if self._action_mode_override is not None:
            for item in overrides.values():
                item.pop("actionMode", None)
        return overrides

    def _policy_defaults(self):
        action = str(self.policy.get("actionMode") or "").upper()
        return {
            "sensitivity": _sensitivity(self.policy.get("sensitivity"), "MEDIUM"),
            "actionMode": action if action in ("NOTIFY_ONLY", "AUTO_PAUSE") else "NOTIFY_ONLY",
        }

    def _settings_snapshot(self):
        return {
            "enabled": self.labels["enabled"].get_active(),
            **self._policy_defaults(),
            "actionMode": self._action_mode_override or self._policy_defaults()["actionMode"],
            "defectOverrides": self._build_defect_overrides(),
        }

    def _apply_changes(self):
        self._apply_timer = None
        if self._save_request_id or not self._dirty:
            return False
        if not self._protocol_ready or not self.supported_defects or self._no_valid_policy():
            self._reload_after_failure(_("Settings unavailable"))
            return False

        request_id = str(uuid.uuid4())
        payload = {
            "protocolVersion": PROTOCOL_VERSION,
            "policySchemaVersion": POLICY_SCHEMA_VERSION,
            "basePolicyVersion": int(
                self.policy.get("policyVersion") or self.policy.get("basePolicyVersion") or 0
            ),
            **self._settings_snapshot(),
            "clientRequestId": request_id,
        }
        client = self._client
        self._save_request_id = request_id
        self._update_control_sensitivity()

        def request():
            try:
                response = client.post_request("server/ai_detection/policy", json=payload)
                policy = _unwrap_response(response, "policy")
                error = "" if policy is not None else str(client.status or "")
            except Exception as exc:
                logging.warning("AI Platform V3 settings update failed: %s", exc)
                policy, error = None, str(exc)
            GLib.idle_add(self._apply_finished, request_id, policy, error)

        threading.Thread(target=request, daemon=True).start()
        return False

    def _apply_finished(self, request_id, policy, error):
        if request_id != self._save_request_id:
            return False
        self._save_request_id = None
        valid = (
            isinstance(policy, dict) and policy.get("protocolVersion") == PROTOCOL_VERSION
            and str(policy.get("policySchemaVersion")) == str(POLICY_SCHEMA_VERSION)
        )
        if not valid:
            if "409" in error:
                self._reload_after_failure(_("Policy changed elsewhere. Latest settings will be reloaded."))
            else:
                self._unconfirmed_settings = self._settings_snapshot()
                self._reload_after_failure(_("Reloading current settings"))
            return False
        if (policy.get("policySyncState") is None
                and str(policy.get("applyStatus") or "").upper() in ("ERROR", "FAILED")):
            self._reload_after_failure(_("Settings could not be applied"))
            return False

        self._policy_generation += 1
        self.policy = policy
        self._apply_policy()
        self.refresh()
        return False

    def _reload_after_failure(self, message):
        # A lost reply can follow a successful write. Read back before accepting another edit.
        self._policy_generation += 1
        self._protocol_ready = False
        self._apply_policy()
        if self._client is self._screen.apiclient:
            self._screen.show_popup_message(message, 2)
        self.refresh()
