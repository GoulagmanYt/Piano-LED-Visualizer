import ast
import time

from lib import sequence_store
from lib.functions import fastColorWipe, find_between, clamp, get_note_position, clear_ledstrip_state
from lib.rpi_drivers import Color


class LedSettings:
    def __init__(self, usersettings):
        self.step_number = None
        self.sequence_active_name = None
        self.count_steps = None
        self.control_number = None
        self.next_step = None
        self.sequences_tree = None
        self.ledstrip = None
        self.menu = None
        self._range_preview = None
        self._range_preview_source = None
        self.usersettings = usersettings
        self._load_settings()

    @property
    def mode(self):
        return getattr(self, "_mode", None)

    @mode.setter
    def mode(self, value):
        previous = getattr(self, "_mode", None)
        self._mode = value
        ledstrip = getattr(self, "ledstrip", None)
        if ledstrip is None:
            return
        strip = ledstrip.strip
        enabled_api = callable(getattr(type(strip), "set_output_enabled", None))
        if value == "Disabled":
            if enabled_api:
                strip.set_output_enabled(False)
            clear_ledstrip_state(ledstrip, show=not enabled_api)
            self.close_range_preview()
            menu = getattr(self, "menu", None)
            if menu is not None:
                menu.is_animation_running = False
                menu.is_idle_animation_running = False
        elif previous == "Disabled":
            if enabled_api:
                strip.set_output_enabled(True)
            fastColorWipe(strip, True, self)

    def close_range_preview(self):
        """Release the LCD guide layer when leaving its editor."""
        view = getattr(self, "_range_preview", None)
        self._range_preview = None
        self._range_preview_source = None
        if view is not None:
            view.close()

    def _clean_colormap_value(self, value, default):
        """Trim whitespace and return a safe colormap name with fallback."""
        if value is None:
            return default
        cleaned = str(value).strip()
        return cleaned or default

    def _load_settings(self):
        """Load all settings from usersettings. Can be called to reload settings without recreating the object."""
        us = self.usersettings
        
        self.red = int(us.get_setting_value("red"))
        self.green = int(us.get_setting_value("green"))
        self.blue = int(us.get_setting_value("blue"))
        self.mode = us.get_setting_value("mode")
        self.fadingspeed = int(us.get_setting_value("fadingspeed"))
        velocity_speed_val = us.get_setting_value("velocity_speed")
        self.velocity_speed = int(velocity_speed_val) if velocity_speed_val else 1000
        pedal_speed_val = us.get_setting_value("pedal_speed")
        self.pedal_speed = int(pedal_speed_val) if pedal_speed_val else 1000
        self.pulse_animation_speed = int(us.get_setting_value("pulse_animation_speed"))
        self.pulse_animation_distance = int(us.get_setting_value("pulse_animation_distance"))
        self.pulse_flicker_strength = int(us.get_setting_value("pulse_flicker_strength"))
        pulse_flicker_speed_val = us.get_setting_value("pulse_flicker_speed")
        self.pulse_flicker_speed = float(pulse_flicker_speed_val) if pulse_flicker_speed_val else 30.0
        self.fadepedal_notedrop = int(us.get_setting_value("fadepedal_notedrop"))
        self.color_mode = us.get_setting_value("color_mode")
        self.rainbow_offset = int(us.get_setting_value("rainbow_offset"))
        self.rainbow_scale = int(us.get_setting_value("rainbow_scale"))
        self.rainbow_timeshift = int(us.get_setting_value("rainbow_timeshift"))
        raw_rainbow_cmap = us.get_setting_value("rainbow_colormap")
        self.rainbow_colormap = raw_rainbow_cmap  # keep raw (LCD menu expects exact value)
        self.rainbow_colormap_safe = self._clean_colormap_value(raw_rainbow_cmap, "Rainbow")
        self.velocityrainbow_offset = int(us.get_setting_value("velocityrainbow_offset"))
        self.velocityrainbow_scale = int(us.get_setting_value("velocityrainbow_scale"))
        self.velocityrainbow_curve = int(us.get_setting_value("velocityrainbow_curve"))
        raw_velocity_cmap = us.get_setting_value("velocityrainbow_colormap")
        self.velocityrainbow_colormap = raw_velocity_cmap
        self.velocityrainbow_colormap_safe = self._clean_colormap_value(raw_velocity_cmap, "Rainbow-FastLED")

        self.multicolor = ast.literal_eval(us.get_setting_value("multicolor"))
        self.multicolor_range = ast.literal_eval(us.get_setting_value("multicolor_range"))
        self.multicolor_index = 0
        self.multicolor_iteration = ast.literal_eval(us.get_setting_value("multicolor_iteration"))

        self.sequence_active = us.get_setting_value("sequence_active")

        self.backlight_brightness = int(us.get_setting_value("backlight_brightness"))
        self.backlight_brightness_percent = int(us.get_setting_value("backlight_brightness_percent"))
        self.disable_backlight_on_idle = us.get_setting_value("disable_backlight_on_idle")
        self.backlight_stopped = False

        self.led_animation_brightness_percent = int(us.get_setting_value("led_animation_brightness_percent"))
        
        # Animation speed settings
        self.animation_speed_slow = int(us.get_setting_value("animation_speed_slow") or 50)
        self.animation_speed_medium = int(us.get_setting_value("animation_speed_medium") or 20)
        self.animation_speed_fast = int(us.get_setting_value("animation_speed_fast") or 5)
        self.led_animation_speed = us.get_setting_value("led_animation_speed") or ""

        self.backlight_red = int(us.get_setting_value("backlight_red"))
        self.backlight_green = int(us.get_setting_value("backlight_green"))
        self.backlight_blue = int(us.get_setting_value("backlight_blue"))

        self.adjacent_mode = us.get_setting_value("adjacent_mode")
        self.adjacent_red = int(us.get_setting_value("adjacent_red"))
        self.adjacent_green = int(us.get_setting_value("adjacent_green"))
        self.adjacent_blue = int(us.get_setting_value("adjacent_blue"))

        self.skipped_notes = us.get_setting_value("skipped_notes")

        self.note_offsets = ast.literal_eval(us.get_setting_value("note_offsets"))

        self.speed_period_in_seconds = 0.8

        self.speed_slowest = {"red": int(us.get_setting_value("speed_slowest_red")),
                              "green": int(us.get_setting_value("speed_slowest_green")),
                              "blue": int(us.get_setting_value("speed_slowest_blue"))}

        self.speed_fastest = {"red": int(us.get_setting_value("speed_fastest_red")),
                              "green": int(us.get_setting_value("speed_fastest_green")),
                              "blue": int(us.get_setting_value("speed_fastest_blue"))}

        self.speed_period_in_seconds = float(us.get_setting_value("speed_period_in_seconds"))
        self.speed_max_notes = int(us.get_setting_value("speed_max_notes"))

        self.gradient_start = {"red": int(us.get_setting_value("gradient_start_red")),
                               "green": int(us.get_setting_value("gradient_start_green")),
                               "blue": int(us.get_setting_value("gradient_start_blue"))}

        self.gradient_end = {"red": int(us.get_setting_value("gradient_end_red")),
                             "green": int(us.get_setting_value("gradient_end_green")),
                             "blue": int(us.get_setting_value("gradient_end_blue"))}

        self.key_in_scale = {"red": int(us.get_setting_value("key_in_scale_red")),
                             "green": int(us.get_setting_value("key_in_scale_green")),
                             "blue": int(us.get_setting_value("key_in_scale_blue"))}

        self.key_not_in_scale = {"red": int(us.get_setting_value("key_not_in_scale_red")),
                                 "green": int(us.get_setting_value("key_not_in_scale_green")),
                                 "blue": int(us.get_setting_value("key_not_in_scale_blue"))}

        self.scales = ["C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B", "C m", "C# m", "D m", "Eb m",
                       "E m", "F m", "F# m", "G m", "G# m", "A bm", "A m", "Bb m", "B m"]
        self.scale_key = int(us.get_setting_value("scale_key"))

        self.sequence_number = 0

        self.incoming_setting_change = False

        # if self.mode == "Disabled" and self.color_mode != "disabled":
        #    usersettings.change_setting_value("color_mode", "disabled")

    def reload_settings(self):
        """Reload all settings from usersettings. Useful when settings have been updated externally."""
        self.close_range_preview()
        self._load_settings()

    def add_instance(self, menu, ledstrip):
        self.menu = menu
        self.ledstrip = ledstrip
        menu.update_multicolor(self.multicolor)
        if self.mode == "Disabled":
            self.mode = "Disabled"

    def add_note_offset(self):
        self.note_offsets.insert(0, [100, 1])
        self.usersettings.change_setting_value("note_offsets", self.note_offsets)

    def append_note_offset(self):
        self.note_offsets.append([1, 1])
        self.usersettings.change_setting_value("note_offsets", self.note_offsets)

    def del_note_offset(self, slot):
        del self.note_offsets[int(slot) - 1]
        self.usersettings.change_setting_value("note_offsets", self.note_offsets)

    def update_note_offset(self, slot, data):
        pair = data.split(",")
        self.note_offsets[int(slot) - 1][0] = int(pair[0])
        self.note_offsets[int(slot) - 1][1] = int(pair[1])
        self.usersettings.change_setting_value("note_offsets", self.note_offsets)

    def update_note_offset_lcd(self, current_choice, currentlocation, value):
        slot = int(currentlocation.replace('Offset', '')) - 1
        if current_choice == "LED Number":
            self.note_offsets[slot][0] += value
        else:
            self.note_offsets[slot][1] += value
        self.usersettings.change_setting_value("note_offsets", self.note_offsets)

    def addcolor(self):
        self.multicolor.append([0, 255, 0])
        self.multicolor_range.append([20, 108])

        self.usersettings.change_setting_value("multicolor", self.multicolor)
        self.usersettings.change_setting_value("multicolor_range", self.multicolor_range)

        self.menu.update_multicolor(self.multicolor)
        self.menu.show()
        self.incoming_setting_change = True

    def deletecolor(self, key):
        del self.multicolor[int(key) - 1]
        del self.multicolor_range[int(key) - 1]

        self.usersettings.change_setting_value("multicolor", self.multicolor)
        self.usersettings.change_setting_value("multicolor_range", self.multicolor_range)

        self.menu.update_multicolor(self.multicolor)
        self.menu.go_back()
        self.menu.show()
        self.incoming_setting_change = True

    def change_multicolor(self, choice, location, value):
        self.sequence_active = False
        location = location.replace('RGB_Color', '')
        location = int(location) - 1
        if choice == "Red":
            choice = 0
        elif choice == "Green":
            choice = 1
        else:
            choice = 2
        self.multicolor[int(location)][choice] += int(value)
        self.multicolor[int(location)][choice] = clamp(self.multicolor[int(location)][choice], 0, 255)

        self.usersettings.change_setting_value("multicolor", self.multicolor)
        self.incoming_setting_change = True

    def change_multicolor_range(self, choice, location, value):
        location = location.replace('Key_range', '')
        location = int(location) - 1
        if choice == "Start":
            choice = 0
        else:
            choice = 1

        self.multicolor_range[int(location)][choice] += int(value)
        self.usersettings.change_setting_value("multicolor_range", self.multicolor_range)
        self.incoming_setting_change = True

    def get_multicolors(self, number):
        number = int(number) - 1
        return str(self.multicolor[int(number)][0]) + ", " + str(self.multicolor[int(number)][1]) + ", " + str(
            self.multicolor[int(number)][2])

    def light_keys_in_range(self, location):
        strip = self.ledstrip.strip
        if self.mode == "Disabled":
            self.close_range_preview()
            return
        if callable(getattr(type(strip), "priority_view", None)):
            if (getattr(self, "_range_preview", None) is None
                    or self._range_preview_source is not strip):
                self.close_range_preview()
                self._range_preview = strip.priority_view()
                self._range_preview_source = strip
            output = self._range_preview
        else:
            output = strip
        fastColorWipe(output, False, self)
        if strip.numPixels() > 0:
            for rgb, (start, end) in zip(self.multicolor, self.multicolor_range):
                color = Color(*(int(channel) for channel in rgb))
                for note in (start, end):
                    position = get_note_position(note, self.ledstrip, self)
                    if 0 <= position < strip.numPixels():
                        output.setPixelColor(position, color)
        output.show()

    def change_color(self, color, value):
        self.sequence_active = False
        self.usersettings.change_setting_value("sequence_active", self.sequence_active)
        self.color_mode = "Single"
        self.usersettings.change_setting_value("color_mode", self.color_mode)
        if color == "Red":
            if 255 >= self.red >= 0:
                self.red += int(value)
                self.red = clamp(self.red, 0, 255)
                self.usersettings.change_setting_value("red", self.red)
        elif color == "Green":
            if 255 >= self.green >= 0:
                self.green += int(value)
                self.green = clamp(self.green, 0, 255)
                self.usersettings.change_setting_value("green", self.green)
        elif color == "Blue":
            if 255 >= self.blue >= 0:
                self.blue += int(value)
                self.blue = clamp(self.blue, 0, 255)
                self.usersettings.change_setting_value("blue", self.blue)
        self.incoming_setting_change = True

    def change_color_name(self, color):
        self.sequence_active = False
        self.usersettings.change_setting_value("sequence_active", self.sequence_active)
        self.color_mode = "Single"
        self.usersettings.change_setting_value("color_mode", self.color_mode)
        self.red = int(find_between(str(color), "red=", ","))
        self.green = int(find_between(str(color), "green=", ","))
        self.blue = int(find_between(str(color), "blue=", ")"))

        self.usersettings.change_setting_value("red", self.red)
        self.usersettings.change_setting_value("green", self.green)
        self.usersettings.change_setting_value("blue", self.blue)

    def get_color(self, color):
        if color == "Red":
            return self.red
        elif color == "Green":
            return self.green
        elif color == "Blue":
            return self.blue

    def get_colors(self):
        return str(self.red) + ", " + str(self.green) + ", " + str(self.blue)

    def get_backlight_color(self, color):
        if color == "Red":
            return self.backlight_red
        elif color == "Green":
            return self.backlight_green
        elif color == "Blue":
            return self.backlight_blue

    def get_backlight_colors(self):
        return str(self.backlight_red) + ", " + str(self.backlight_green) + ", " + str(self.backlight_blue)

    def get_adjacent_color(self, color):
        if color == "Red":
            return self.adjacent_red
        elif color == "Green":
            return self.adjacent_green
        elif color == "Blue":
            return self.adjacent_blue

    def get_adjacent_colors(self):
        return str(self.adjacent_red) + ", " + str(self.adjacent_green) + ", " + str(self.adjacent_blue)

    def set_sequence(self, sequence, step, direct_step=False, *, raise_lookup_errors=False):
        try:
            requested_step = int(step)
            load_sequence = requested_step == 0 or direct_step
            if load_sequence:
                sequence_number = int(sequence) + 1
                step_number = requested_step + 1 if direct_step else 1
                document = sequence_store.read()
                sequence_node = document.sequence(sequence_number)
                step_node = document.step(sequence_node, step_number)
                next_step = sequence_node.getElementsByTagName("next_step")[0].firstChild.nodeValue
                control_number = sequence_node.getElementsByTagName("control_number")[0].firstChild.nodeValue
                count_steps = 0
                while True:
                    try:
                        candidate = document.step(sequence_node, count_steps + 1)
                        if candidate.getElementsByTagName("color")[0].firstChild is None:
                            break
                    except (sequence_store.SequenceInputError, IndexError):
                        break
                    count_steps += 1
            else:
                step_number = self.step_number + 1
                if step_number > self.count_steps:
                    step_number = 1
                sequence_node = self.sequences_tree.getElementsByTagName(f"sequence_{self.sequence_number}")[0]
                step_node = sequence_node.getElementsByTagName(f"step_{step_number}")[0]

            color_mode = step_node.getElementsByTagName("color")[0].firstChild.nodeValue
            mode = step_node.getElementsByTagName("light_mode")[0].firstChild.nodeValue
            if load_sequence:
                self.sequences_tree = document.tree
                self.sequence_number = str(sequence_number)
                self.next_step = next_step
                self.control_number = control_number
                self.count_steps = count_steps
                self.sequence_active = True
                self.sequence_active_name = sequence
            self.step_number = step_number
            self.color_mode = color_mode
            self.mode = mode

            if self.mode == "Fading":
                try:
                    speed_node = self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                                               0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "fadingspeed")[0].firstChild.nodeValue
                    self.fadingspeed = int(speed_node)
                except (ValueError, IndexError, AttributeError):
                    self.fadingspeed = 1000
            elif self.mode == "Velocity":
                try:
                    speed_node = self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                                               0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "velocity_speed")[0].firstChild.nodeValue
                    self.velocity_speed = int(speed_node)
                except (ValueError, IndexError, AttributeError):
                    # Fallback to fadingspeed for backward compatibility
                    try:
                        speed_node = self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                                                   0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                            "fadingspeed")[0].firstChild.nodeValue
                        self.velocity_speed = int(speed_node)
                    except (ValueError, IndexError, AttributeError):
                        self.velocity_speed = 1000
            elif self.mode == "Pedal":
                try:
                    speed_node = self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                                               0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "pedal_speed")[0].firstChild.nodeValue
                    self.pedal_speed = int(speed_node)
                except (ValueError, IndexError, AttributeError):
                    # Fallback to fadingspeed for backward compatibility
                    try:
                        speed_node = self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                                                   0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                            "fadingspeed")[0].firstChild.nodeValue
                        self.pedal_speed = int(speed_node)
                    except (ValueError, IndexError, AttributeError):
                        self.pedal_speed = 1000
            elif self.mode == "Pulse":
                try:
                    speed_node = self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                                               0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "pulse_animation_speed")[0].firstChild.nodeValue
                    self.pulse_animation_speed = int(speed_node)
                except (ValueError, IndexError, AttributeError):
                    self.pulse_animation_speed = 1000
                try:
                    distance_node = self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                                               0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "pulse_animation_distance")[0].firstChild.nodeValue
                    self.pulse_animation_distance = int(distance_node)
                except (ValueError, IndexError, AttributeError):
                    self.pulse_animation_distance = 10
                try:
                    flicker_strength_node = self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                                               0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "pulse_flicker_strength")[0].firstChild.nodeValue
                    self.pulse_flicker_strength = int(flicker_strength_node)
                except (ValueError, IndexError, AttributeError):
                    self.pulse_flicker_strength = 5
                try:
                    flicker_speed_node = self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                                               0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "pulse_flicker_speed")[0].firstChild.nodeValue
                    self.pulse_flicker_speed = float(flicker_speed_node)
                except (ValueError, IndexError, AttributeError):
                    self.pulse_flicker_speed = 30.0  # Default: ~4.77 Hz in radians/sec
            if self.color_mode == "RGB" or self.color_mode == "Single":
                self.color_mode = "Single"
                self.red = int(self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                                   0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                    "Red")[0].firstChild.nodeValue)
                self.green = int(self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                                     0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                    "Green")[0].firstChild.nodeValue)
                self.blue = int(self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                                    0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                    "Blue")[0].firstChild.nodeValue)

            if self.color_mode == "Rainbow":
                self.rainbow_offset = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName("Offset")[
                        0].firstChild.nodeValue)
                self.rainbow_scale = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName("Scale")[
                        0].firstChild.nodeValue)
                self.rainbow_timeshift = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName("Timeshift")[
                        0].firstChild.nodeValue)
                raw_rainbow_cmap = self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName("Colormap")[
                        0].firstChild.nodeValue
                self.rainbow_colormap = raw_rainbow_cmap
                self.rainbow_colormap_safe = self._clean_colormap_value(raw_rainbow_cmap, "Rainbow")

            if self.color_mode == "VelocityRainbow":
                self.velocityrainbow_scale = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "Scale")[0].firstChild.nodeValue)
                self.velocityrainbow_offset = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "Offset")[0].firstChild.nodeValue)
                self.velocityrainbow_curve = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "Curve")[0].firstChild.nodeValue)
                raw_velocity_cmap = self.sequences_tree.getElementsByTagName("sequence_" + str(
                    self.sequence_number))[0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                    "Colormap")[0].firstChild.nodeValue
                self.velocityrainbow_colormap = raw_velocity_cmap
                self.velocityrainbow_colormap_safe = self._clean_colormap_value(raw_velocity_cmap, "Rainbow-FastLED")


            if self.color_mode == "Speed":
                self.speed_slowest["red"] = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "speed_slowest_red")[0].firstChild.nodeValue)
                self.speed_slowest["green"] = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "speed_slowest_green")[0].firstChild.nodeValue)
                self.speed_slowest["blue"] = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "speed_slowest_blue")[0].firstChild.nodeValue)

                self.speed_fastest["red"] = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "speed_fastest_red")[0].firstChild.nodeValue)
                self.speed_fastest["green"] = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "speed_fastest_green")[0].firstChild.nodeValue)
                self.speed_fastest["blue"] = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "speed_fastest_blue")[0].firstChild.nodeValue)

                self.speed_period_in_seconds = float(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "speed_period_in_seconds")[0].firstChild.nodeValue)
                self.speed_max_notes = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "speed_max_notes")[0].firstChild.nodeValue)

            if self.color_mode == "Gradient":
                self.gradient_start["red"] = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "gradient_start_red")[0].firstChild.nodeValue)
                self.gradient_start["green"] = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "gradient_start_green")[0].firstChild.nodeValue)
                self.gradient_start["blue"] = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "gradient_start_blue")[0].firstChild.nodeValue)

                self.gradient_end["red"] = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "gradient_end_red")[0].firstChild.nodeValue)
                self.gradient_end["green"] = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "gradient_end_green")[0].firstChild.nodeValue)
                self.gradient_end["blue"] = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "gradient_end_blue")[0].firstChild.nodeValue)

            if self.color_mode == "Scale":
                self.key_in_scale["red"] = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "key_in_scale_red")[0].firstChild.nodeValue)
                self.key_in_scale["green"] = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "key_in_scale_green")[0].firstChild.nodeValue)
                self.key_in_scale["blue"] = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "key_in_scale_blue")[0].firstChild.nodeValue)

                self.key_not_in_scale["red"] = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "key_not_in_scale_red")[0].firstChild.nodeValue)
                self.key_not_in_scale["green"] = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "key_not_in_scale_green")[0].firstChild.nodeValue)
                self.key_not_in_scale["blue"] = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                        "key_not_in_scale_blue")[0].firstChild.nodeValue)

                self.scale_key = int(
                    self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                        0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName("scale_key")[
                        0].firstChild.nodeValue)

            if self.color_mode == "Multicolor":
                self.multicolor = []
                self.multicolor_range = []
                multicolor_number = 1
                multicolor_range_number = 1
                while True:
                    try:
                        colors = self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                            0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                            "color_" + str(multicolor_number))[0].firstChild.nodeValue
                        colors = colors.split(',')
                        red = colors[0].replace(" ", "")
                        green = colors[1].replace(" ", "")
                        blue = colors[2].replace(" ", "")
                        self.multicolor.append([int(red), int(green), int(blue)])
                        multicolor_number += 1
                    except:
                        break
                while True:
                    try:
                        colors_range = \
                            self.sequences_tree.getElementsByTagName("sequence_" + str(self.sequence_number))[
                                0].getElementsByTagName("step_" + str(self.step_number))[0].getElementsByTagName(
                                "color_range_" + str(multicolor_range_number))[0].firstChild.nodeValue
                        colors_range = colors_range.split(',')
                        start = colors_range[0].replace(" ", "")
                        end = colors_range[1].replace(" ", "")
                        self.multicolor_range.append([int(start), int(end)])
                        multicolor_range_number += 1
                    except:
                        break
            self.incoming_setting_change = True
        except (sequence_store.SequenceInputError, sequence_store.SequenceFileError):
            if raise_lookup_errors:
                raise
            return False
        except Exception:
            return False

    def change_backlight_brightness(self, value):
        self.backlight_brightness_percent += value
        self.backlight_brightness_percent = clamp(self.backlight_brightness_percent, 0, 100)
        self.backlight_brightness = 255 * self.backlight_brightness_percent / 100
        self.usersettings.change_setting_value("backlight_brightness", int(self.backlight_brightness))
        self.usersettings.change_setting_value("backlight_brightness_percent", self.backlight_brightness_percent)
        fastColorWipe(self.ledstrip.strip, True, self)

    def change_backlight_color(self, color, value):
        if color == "Red":
            if 255 >= self.backlight_red >= 0:
                self.backlight_red += int(value)
                self.backlight_red = clamp(self.backlight_red, 0, 255)
        elif color == "Green":
            if 255 >= self.backlight_green >= 0:
                self.backlight_green += int(value)
                self.backlight_green = clamp(self.backlight_green, 0, 255)
        elif color == "Blue":
            if 255 >= self.backlight_blue >= 0:
                self.backlight_blue += int(value)
                self.backlight_blue = clamp(self.backlight_blue, 0, 255)
        self.usersettings.change_setting_value("backlight_red", self.backlight_red)
        self.usersettings.change_setting_value("backlight_green", self.backlight_green)
        self.usersettings.change_setting_value("backlight_blue", self.backlight_blue)

        fastColorWipe(self.ledstrip.strip, True, self)

    def change_adjacent_color(self, color, value):
        self.adjacent_mode = "RGB"
        self.usersettings.change_setting_value("adjacent_mode", self.adjacent_mode)
        if color == "Red":
            if 255 >= self.adjacent_red >= 0:
                self.adjacent_red += int(value)
                self.adjacent_red = clamp(self.adjacent_red, 0, 255)
        elif color == "Green":
            if 255 >= self.adjacent_green >= 0:
                self.adjacent_green += int(value)
                self.adjacent_green = clamp(self.adjacent_green, 0, 255)
        elif color == "Blue":
            if 255 >= self.adjacent_blue >= 0:
                self.adjacent_blue += int(value)
                self.adjacent_blue = clamp(self.adjacent_blue, 0, 255)
        self.usersettings.change_setting_value("adjacent_red", self.adjacent_red)
        self.usersettings.change_setting_value("adjacent_green", self.adjacent_green)
        self.usersettings.change_setting_value("adjacent_blue", self.adjacent_blue)
        fastColorWipe(self.ledstrip.strip, True, self)
