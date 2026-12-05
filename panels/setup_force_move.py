import logging
import gi
import os
import pathlib

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GdkPixbuf, GLib, Pango
from ks_includes.foam_images import printer_matches_model, resolve_foam_image_path
from ks_includes.screen_panel import ScreenPanel
from ks_includes.z_move import build_z_move, get_z_move_operation

klipperscreendir = pathlib.Path(__file__).parent.resolve().parent

class Panel(ScreenPanel):
    distances = ['10', '50']
    distance = distances[0]

    def __init__(self, screen, title):
        super().__init__(screen, title)

        self.move_operation = get_z_move_operation(screen, GLib.timeout_add_seconds, GLib.source_remove)
        manual_path = os.path.join(
            klipperscreendir, "ks_includes", "locales", "en", "manual"
        )
        if self._printer.use_bed_move():
            self.image_path = os.path.join(manual_path, "remove_foam_bed_move.png")
        else:
            self.image_path = resolve_foam_image_path(
                manual_path,
                self._printer,
                self._screen,
                "remove_foam2.jpg",
            )
        self.init_ui()

    def init_ui(self):
        grid = self._gtk.HomogeneousGrid()
        
        # Row 0: Previous button (1/6) + empty space + Next button (1/6)
        prev_btn = self._gtk.Button("arrow-left", None, "color1", .66)
        prev_btn.connect("clicked", self.on_previous_click)
        grid.attach(prev_btn, 0, 0, 1, 1)
        self.prev_btn = prev_btn
        
        z_up_image = "z-farther"
        z_up_label = _("Z Raise")
        if self._printer.use_bed_move():
            z_up_image = "bed_up"
            z_up_label = _("Bed Raise")
            
        self.z_raise_btn = self._gtk.Button(z_up_image, None, "color3", scale=.66)
        self.z_raise_btn.connect("clicked", self.move_z_up)
        grid.attach(self.z_raise_btn, 2, 0, 1, 1)
        
        self.next_btn = self._gtk.Button("arrow-right", None, "color1", .66)
        self.next_btn.connect("clicked", self.on_next_click)
        grid.attach(self.next_btn, 4, 0, 1, 1)
        
        self.image = Gtk.Image()
        self.update_image()
        grid.attach(self.image, 0, 1, 5, 4)

        instruction_text = _(
            "Please press the Z‑axis lift button to raise the Z‑axis, then "
            "remove the foam padding and the tool box located around the "
            "bottom of the machine chassis."
        ) if printer_matches_model(self._printer, self._screen, "MD_T450") else _(
            "Please click the Z raise button to raise the Z axis to remove "
            "the foam around the bottom of the case."
        )
            
        tip_label = Gtk.Label()
        self.tip_label = tip_label
        self.instruction_text = instruction_text
        tip_label.set_markup(f'<span foreground="red">{instruction_text}</span>')
        # 设置自动换行以防止文字越界
        tip_label.set_line_wrap(True)
        tip_label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        tip_label.set_justify(Gtk.Justification.CENTER)
        tip_label.set_hexpand(True)
        tip_label.set_halign(Gtk.Align.CENTER)
        # Center the text using columns 2-3 (2/6 width)
        grid.attach(tip_label, 0, 5, 5, 1)
        
        self.activate()
        
        self.content.add(grid)

    def change_distance(self, widget, dist):
        logging.info(f"Changing distance to {dist}")
        self.labels[self.distance].get_style_context().remove_class("distbutton_active")
        self.labels[dist].get_style_context().add_class("distbutton_active")
        self.distance = dist

    def move_z_up(self, widget):
        if self.move_operation.locked or self.move_operation.setup_complete or self._screen.setup_init >= 4:
            return
        dist = -70.0 if self._printer.use_bed_move() else 70.0
        try:
            plan = build_z_move(self._printer, dist)
        except ValueError as error:
            self._screen.show_popup_message(_(str(error)))
            return
        self.move_operation.start(plan, purpose="setup")

    def activate(self):
        self.move_operation.listener = self._move_status_changed
        self._move_status_changed()

    def deactivate(self):
        if self.move_operation.listener == self._move_status_changed:
            self.move_operation.listener = None

    def _move_status_changed(self):
        operation = self.move_operation
        completed = operation.setup_complete or self._screen.setup_init >= 4
        self.next_btn.set_sensitive(completed and not operation.locked)
        self.z_raise_btn.set_sensitive(not completed and not operation.locked)
        self.prev_btn.set_sensitive(not operation.locked)
        status = {
            "moving": _("Moving. Please wait."),
            "recovering": _("Restoring movement state. Please wait."),
            "unknown": _("Movement result is unknown. Do not repeat the move; check the printer."),
            "failed": _("Move failed. Check the printer position before retrying."),
            "complete": _("Complete"),
        }.get(operation.state, "")
        if operation.message and operation.state in ("failed", "unknown"):
            notice = (operation.serial, operation.state, operation.message)
            if getattr(self, "_last_move_notice", None) != notice:
                self._last_move_notice = notice
                self._screen.show_popup_message(_(operation.message))
        text = GLib.markup_escape_text(self.instruction_text + ("\n" + status if status else ""))
        self.tip_label.set_markup(f'<span foreground="red">{text}</span>')

    def on_previous_click(self, widget):
        if self.move_operation.locked:
            return
        # Go back to the setup image
        self._screen.save_init_step()
        self._screen.show_panel("setup_image", _("Remove Foam"), remove_all=True)
        
    def on_next_click(self, widget):
        if self.move_operation.locked or not (self.move_operation.setup_complete or self._screen.setup_init >= 4):
            return
        # Continue to language selection
        if self._screen.setup_init < 4:
            self._screen.setup_init = 4
        self._screen.save_init_step()
        self._screen.show_panel("select_wifi", _("Select WiFi"), remove_all=True)

    def update_image(self):
        if os.path.exists(self.image_path):
            # Reduce image sizes to prevent overflow
            new_width = 700
            new_height = 350
            if self._screen.width == 1280 and self._screen.height == 800:
                new_width = 1000
                new_height = 480
            elif self._screen.width == 800 and self._screen.height == 480:
                new_width = 500
                new_height = 250
            
            scaled_pixbuf = self.scale_image(self.image_path, new_width, new_height)
            self.image.set_from_pixbuf(scaled_pixbuf)
        else:
            # If image not found, show a placeholder
            self.image.set_from_icon_name("image-missing", Gtk.IconSize.DIALOG)
    
    def scale_image(self, filename, new_width, new_height):
        if self._printer.use_bed_move():
            # Keep the full photo and vertical lift arrow in their original proportions.
            return GdkPixbuf.Pixbuf.new_from_file_at_scale(filename, new_width, new_height, True)

        # Load the image from the file
        pixbuf = GdkPixbuf.Pixbuf.new_from_file(filename)
        
        # Scale the Pixbuf
        scaled_pixbuf = pixbuf.scale_simple(new_width, new_height, GdkPixbuf.InterpType.BILINEAR)
        
        return scaled_pixbuf
