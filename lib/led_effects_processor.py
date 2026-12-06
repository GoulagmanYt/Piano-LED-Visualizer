import math
import time
from lib.rpi_drivers import Color


class LEDEffectsProcessor:
    def __init__(self, ledstrip, ledsettings, menu, color_mode, last_sustain, pedal_deadzone, runtime_diagnostics=None):
        self.ledstrip = ledstrip
        self.ledsettings = ledsettings
        self.menu = menu
        self.color_mode = color_mode
        self.last_sustain = last_sustain
        self.pedal_deadzone = pedal_deadzone
        self.runtime_diagnostics = runtime_diagnostics
        self._pulse_rgb = [[0.0, 0.0, 0.0] for _ in range(ledstrip.led_number)]
        self._pulse_seen = [False] * ledstrip.led_number
        self._pulse_touched = []
        self.needs_effect_tick = False

    def process_fade_effects(self, event_loop_time):
        any_led_changed = False
        self.needs_effect_tick = False
        active_leds = 0
        ledstrip = self.ledstrip
        ledsettings = self.ledsettings
        keylist = ledstrip.keylist
        keylist_status = ledstrip.keylist_status
        keylist_sustained = ledstrip.keylist_sustained
        keylist_color = ledstrip.keylist_color
        external_software = getattr(ledstrip, "keylist_external_software", None)
        guide_lights = getattr(ledstrip, "keylist_guide", None)
        use_hand_colors = getattr(ledsettings, "skipped_notes", "Normal") != "Finger-based"
        guide_colors = getattr(ledstrip, "guide_colors", None)
        color_guides = bool(guide_colors) and not use_hand_colors
        moving_color = bool(getattr(self.color_mode, "timeshift", 0))
        mode = ledsettings.mode
        pulse_leds = getattr(ledstrip, "_pulse_leds", None)
        if mode != "Pulse":
            if pulse_leds:
                pulse_leds.clear()
                any_led_changed = True
            if ledstrip.active_pulses:
                ledstrip.active_pulses.clear()
        color_update = self.color_mode.ColorUpdate
        set_pixel_color = ledstrip.strip.setPixelColor
        get_pixel_color = getattr(ledstrip.strip, "getPixelColor", None)
        set_adjacent_colors = ledstrip.set_adjacent_colors
        screensaver_is_running = self.menu.screensaver_is_running
        sustain_value = getattr(ledstrip, "sustain_value", self.last_sustain)
        has_active_pulses = mode == "Pulse" and bool(ledstrip.active_pulses or pulse_leds)

        if mode == "Fading":
            speed = ledsettings.fadingspeed
        elif mode == "Velocity":
            speed = ledsettings.velocity_speed
        elif mode == "Pedal":
            speed = ledsettings.pedal_speed
        else:
            speed = ledsettings.fadingspeed

        decrease_amount = max(0.0, event_loop_time) * 1000000.0 / max(1.0, float(speed))

        # Resolve active key indices in O(K) via ActiveIndexList (with safe fallback for mock lists)
        active_indices_set = getattr(keylist, "active_indices", None)
        if active_indices_set is not None:
            if not active_indices_set and not has_active_pulses and not color_guides:
                if self.runtime_diagnostics is not None:
                    self.runtime_diagnostics.set_gauge("active_leds", 0)
                return any_led_changed
            candidate_indices = tuple(active_indices_set) if active_indices_set else ()
        else:
            candidate_indices = tuple(i for i, s in enumerate(keylist) if s > 0)
            if not candidate_indices and not has_active_pulses and not color_guides:
                if self.runtime_diagnostics is not None:
                    self.runtime_diagnostics.set_gauge("active_leds", 0)
                return any_led_changed

        is_velocity_or_pedal = mode in ("Velocity", "Pedal")
        is_fading_mode = (mode == "Fading")
        sustain_on = int(sustain_value) >= self.pedal_deadzone
        cached_backlight_rgb = None

        for n in candidate_indices:
            strength = keylist[n]
            if strength <= 0:
                if active_indices_set is not None:
                    active_indices_set.discard(n)
                continue

            active_leds += 1
            red, green, blue = keylist_color[n]
            led_changed = False

            is_guide = guide_lights is not None and guide_lights[n]
            if not (use_hand_colors and external_software and external_software[n] == 1):
                self.needs_effect_tick |= moving_color and not is_guide
                new_color = color_update(None, n, (red, green, blue))
                if new_color is not None and new_color != (red, green, blue):
                    keylist_color[n] = red, green, blue = new_color
                    led_changed = True

            held = keylist_status[n] == 1
            fading = 1.0
            if mode == "Velocity":
                fading = min(1.0, strength / 999.0)
            elif mode == "Pedal" or (is_fading_mode and not held):
                fading = strength * 0.001

            if ((mode == "Velocity" and not held) or mode == "Pedal"
                    or (is_fading_mode and not held)):
                keylist[n] = max(0, strength - decrease_amount)
                self.needs_effect_tick |= keylist[n] > 0 and not is_guide
                led_changed = True

            if led_changed and fading != 1.0:
                red, green, blue = int(red * fading), int(green * fading), int(blue * fading)
            if is_velocity_or_pedal:
                key_active = keylist_status[n] == 1 or keylist_sustained[n] == 1
                if sustain_on and not key_active:
                    keylist[n] = 1000
                    led_changed = True
                elif not sustain_on and not key_active:
                    keylist[n] = 0
                    red, green, blue = (0, 0, 0)
                    led_changed = True

            retired = keylist[n] <= 0
            if retired:
                if cached_backlight_rgb is None:
                    if screensaver_is_running:
                        cached_backlight_rgb = (0, 0, 0)
                    else:
                        backlight_level = float(ledsettings.backlight_brightness_percent) / 100.0
                        cached_backlight_rgb = tuple(
                            int(ledsettings.get_backlight_color(channel)) * backlight_level
                            for channel in ("Red", "Green", "Blue")
                        )
                red, green, blue = cached_backlight_rgb
                led_changed = True

            if led_changed and not is_guide:
                color = Color(int(red), int(green), int(blue))
                center_changed = get_pixel_color is None or get_pixel_color(n) != color
                if center_changed:
                    set_pixel_color(n, color)
                sides_changed = set_adjacent_colors(n, color, retired, fading)
                # The worker must commit owner retirement even if RGB repeats.
                any_led_changed |= center_changed or bool(sides_changed) or retired
        
        if mode == "Pulse":
            if self.process_pulse_effects():
                any_led_changed = True
            self.needs_effect_tick |= bool(ledstrip.active_pulses)

        if color_guides:
            for position, old_color in guide_colors.items():
                if not guide_lights[position]:
                    continue
                self.needs_effect_tick |= moving_color
                new_color = color_update(None, position, old_color)
                if new_color is not None and new_color != old_color:
                    guide_colors[position] = new_color
                    color = Color(*new_color)
                    set_pixel_color(position, color)
                    set_adjacent_colors(position, color, False)
                    any_led_changed = True

        if self.runtime_diagnostics is not None:
            self.runtime_diagnostics.set_gauge("active_leds_last", active_leds)
            self.runtime_diagnostics.set_gauge("active_pulses_last", len(ledstrip.active_pulses))

        return any_led_changed

    def process_pulse_effects(self):
        ledstrip = self.ledstrip
        previous = getattr(ledstrip, "_pulse_leds", ())
        if not ledstrip.active_pulses and not previous:
            return False

        if len(self._pulse_rgb) != ledstrip.led_number:
            self._pulse_rgb = [[0.0, 0.0, 0.0] for _ in range(ledstrip.led_number)]
            self._pulse_seen = [False] * ledstrip.led_number
            self._pulse_touched.clear()
        now = time.perf_counter()
        pulse_rgb = self._pulse_rgb
        pulse_seen = self._pulse_seen
        touched = self._pulse_touched
        max_dist = self.ledsettings.pulse_animation_distance
        duration = max(1.0, self.ledsettings.pulse_animation_speed) / 1000.0
        flicker_strength = self.ledsettings.pulse_flicker_strength / 100.0

        br, bg, bb = 0, 0, 0
        if not self.menu.screensaver_is_running:
            backlight_level = float(self.ledsettings.backlight_brightness_percent) / 100
            br, bg, bb = (int(self.ledsettings.get_backlight_color(channel)) * backlight_level
                          for channel in ("Red", "Green", "Blue"))

        surviving = []
        for pulse in ledstrip.active_pulses:
            state = pulse.get("state", "attack")
            center = pulse["position"]
            red, green, blue = pulse["color"]
            attack = min(1.0, (now - pulse["start_time"]) / duration)
            outer = attack * (2 - attack) * max_dist
            inner = 0.0
            if state == "release":
                release = (now - pulse.get("release_time", now)) / duration
                if release >= 1.0:
                    continue
                inner = release * max_dist

            surviving.append(pulse)
            intensity = pulse["velocity"]
            if attack >= 1.0 and state != "release":
                flicker = (math.sin(now * self.ledsettings.pulse_flicker_speed) + 1) / 2
                intensity *= 1.0 - flicker_strength * flicker
                pulse["state"] = "sustain"

            start = max(0, math.ceil(center - outer))
            stop = min(ledstrip.led_number, math.floor(center + outer) + 1)
            for position in range(start, stop):
                dist = abs(position - center)
                if dist < inner:
                    continue
                falloff = float(dist == 0) if outer < 0.01 else 1.0 - dist / outer
                strength = intensity * falloff
                if strength <= 0.005:
                    continue
                if not pulse_seen[position]:
                    pulse_seen[position] = True
                    touched.append(position)
                rgb = pulse_rgb[position]
                rgb[0] += red * strength
                rgb[1] += green * strength
                rgb[2] += blue * strength

        coverage = {position for position in touched if any(pulse_rgb[position])}
        guides = getattr(ledstrip, "keylist_guide", None)
        changed = False
        for position in coverage.union(previous):
            if position >= ledstrip.led_number or (guides is not None and guides[position]):
                continue
            red, green, blue = pulse_rgb[position]
            color = Color(min(255, int(red + br)), min(255, int(green + bg)), min(255, int(blue + bb)))
            ledstrip.strip.setPixelColor(position, color)
            ledstrip.set_adjacent_colors(position, color, False)
            changed = True

        for position in touched:
            pulse_rgb[position][0] = pulse_rgb[position][1] = pulse_rgb[position][2] = 0.0
            pulse_seen[position] = False
        touched.clear()
        ledstrip._pulse_leds = coverage
        if len(surviving) != len(ledstrip.active_pulses):
            ledstrip.active_pulses = surviving
        return changed
