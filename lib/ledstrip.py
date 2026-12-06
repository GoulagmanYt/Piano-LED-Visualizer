import os

from lib.functions import *
import lib.colormaps as cmap
from lib.rpi_drivers import PixelStrip, ws
from lib.LED_drivers import PixelStrip_Emu
from lib.async_strip import AsyncPixelStrip, dma_waiter, pixel_uploader
from lib.log_setup import logger

class ActiveIndexList(list):
    """List subclass that tracks indices with positive (> 0) values in O(1) time.

    Reads (`lst[i]`) run at native C list speed; writes (`lst[i] = v`) update
    `active_indices` automatically so callers and tests mutating elements by index
    never desynchronize the active set.
    """
    __slots__ = ("active_indices",)

    def __init__(self, iterable=()):
        super().__init__(iterable)
        self.active_indices = {i for i, val in enumerate(self) if val and val > 0}

    def _rebuild_active_indices(self):
        self.active_indices = {i for i, val in enumerate(self) if val and val > 0}

    def __setitem__(self, index, value):
        super().__setitem__(index, value)
        if isinstance(index, int):
            if index < 0:
                index += len(self)
            if value and value > 0:
                self.active_indices.add(index)
            else:
                self.active_indices.discard(index)
        else:
            self._rebuild_active_indices()

    def clear(self):
        super().clear()
        self.active_indices.clear()

    def append(self, value):
        idx = len(self)
        super().append(value)
        if value and value > 0:
            self.active_indices.add(idx)

    def extend(self, iterable):
        start = len(self)
        super().extend(iterable)
        for i in range(start, len(self)):
            val = self[i]
            if val and val > 0:
                self.active_indices.add(i)


class LedStrip:
    def __init__(self, usersettings, ledsettings, driver="rpi_ws281x"):
        self.usersettings = usersettings
        self.ledsettings = ledsettings
        self.driver = driver

        self.brightness_percent = int(self.usersettings.get_setting_value("brightness_percent"))
        self.led_number = int(self.usersettings.get_setting_value("led_count"))
        self.leds_per_meter = int(self.usersettings.get_setting_value("leds_per_meter"))
        self.shift = int(self.usersettings.get_setting_value("shift"))
        self.reverse = int(self.usersettings.get_setting_value("reverse"))
        self._note_position_cache_key = None
        self._note_position_cache = {}

        self.brightness = 255 * self.brightness_percent / 100
        self.led_gamma = float(usersettings.get_setting_value("led_gamma"))

        # Hold individual led state information, initialized in init_strip()
        self.keylist = None
        self.keylist_status = None
        self.keylist_color = None

        self.current_fps = 0

        # LED strip configuration:
        #self.LED_COUNT = int(self.led_number)  # Number of LED pixels.
        # Read LED pin and channel from settings, with fallback to defaults
        try:
            self.LED_PIN = int(self.usersettings.get_setting_value("led_pin"))
        except (ValueError, TypeError):
            self.LED_PIN = 18  # Default GPIO pin (18 uses PWM!)
        # LED_PIN        = 10      # GPIO pin connected to the pixels (10 uses SPI /dev/spidev0.0).
        self.LED_FREQ_HZ = 800000  # LED signal frequency in hertz (usually 800khz)
        self.LED_DMA = 10  # DMA channel to use for generating signal (try 10)
        #self.LED_BRIGHTNESS = int(self.brightness)  # Set to 0 for darkest and 255 for brightest
        self.LED_INVERT = False  # True to invert the signal (when using NPN transistor level shift)
        try:
            self.LED_CHANNEL = int(self.usersettings.get_setting_value("led_channel"))
        except (ValueError, TypeError):
            self.LED_CHANNEL = 0  # Default channel (set to '1' for GPIOs 13, 19, 41, 45 or 53)

        self.WEBEMU_FPS = 10

        self.init_strip()

    def init_strip(self):
        old_strip = getattr(self, "strip", None)
        if isinstance(old_strip, AsyncPixelStrip):
            old_strip.close()
        self.keylist = ActiveIndexList(0 for _ in range(self.led_number))
        self.keylist_status = ActiveIndexList(0 for _ in range(self.led_number))
        self.keylist_color = [(0, 0, 0)] * self.led_number
        self.keylist_sustained = ActiveIndexList(0 for _ in range(self.led_number))  # Track notes sustained by pedal
        self.keylist_external_software = ActiveIndexList(0 for _ in range(self.led_number))
        self.keylist_guide = ActiveIndexList(0 for _ in range(self.led_number))
        self._pulse_leds = set()
        self.active_pulses = [] # For Pulse mode


        if self.driver == "rpi_ws281x":
            try:
                # Create NeoPixel object with appropriate configuration.
                self.strip = PixelStrip(int(self.led_number), self.LED_PIN, self.LED_FREQ_HZ, self.LED_DMA, self.LED_INVERT,
                                            int(self.brightness), self.LED_CHANNEL, ws.WS2811_STRIP_GRB)
                # Intialize the library (must be called once before other functions).
                self.strip.begin()
                if "releaseGIL" in dir(self.strip):
                    self.strip.releaseGIL()
                backend = self.strip
                upload = None if os.environ.get('PLV_LED_BULK_UPLOAD', '1') == '0' else pixel_uploader(ws, backend)
                self.strip = AsyncPixelStrip(backend, wait_for_dma=dma_waiter(ws, backend), upload_pixels=upload)
                self.strip.set_note_mask_provider(self._note_mask)
                self.strip.set_output_enabled(self.ledsettings.mode != "Disabled")
                self.change_gamma(self.led_gamma)
            except Exception:
                failed_strip = getattr(self, "strip", None)
                if isinstance(failed_strip, AsyncPixelStrip):
                    failed_strip.close()
                elif failed_strip is not None:
                    failed_strip._cleanup()
                logger.exception("LED hardware initialization failed")
                raise
        elif self.driver == "emu":
            self.strip = AsyncPixelStrip(PixelStrip_Emu(int(self.led_number)))
            self.strip.set_note_mask_provider(self._note_mask)
            self.strip.set_output_enabled(self.ledsettings.mode != "Disabled")

    def _note_mask(self):
        """Snapshot musical ownership once per committed note frame, in O(K)."""
        protected = set(self._pulse_leds)
        for states in (self.keylist, self.keylist_status, self.keylist_sustained,
                       self.keylist_external_software, self.keylist_guide):
            indices = getattr(states, "active_indices", None)
            if indices is None:
                protected.update(index for index, value in enumerate(states) if value > 0)
            else:
                protected.update(indices)
        if self.ledsettings.adjacent_mode != "Off":
            for index in tuple(protected):
                if index > 0:
                    protected.add(index - 1)
                if index + 1 < self.led_number:
                    protected.add(index + 1)
        return protected

    def _note_position_state_key(self, ledsettings):
        note_offsets = tuple(tuple(offset) for offset in ledsettings.note_offsets)
        return (
            self.shift,
            self.reverse,
            self.led_number,
            self.leds_per_meter,
            note_offsets,
        )

    def get_note_position(self, note, ledsettings):
        cache_key = self._note_position_state_key(ledsettings)
        if getattr(self, "_note_position_cache_key", None) != cache_key:
            self._note_position_cache_key = cache_key
            self._note_position_cache = {}

        cache = self._note_position_cache
        if note in cache:
            return cache[note]

        note_offsets = cache_key[4]
        note_offset = 0

        for threshold, offset in note_offsets:
            if note > threshold:
                note_offset += offset

        note_offset -= self.shift

        density = self.leds_per_meter / 72
        note_pos_raw = int(density * (note - 20) - note_offset)

        max_idx = max(0, self.led_number - 1)
        if self.reverse:
            note_position = max(0, min(max_idx, self.led_number - note_pos_raw))
        else:
            note_position = max(0, min(max_idx, note_pos_raw))

        cache[note] = note_position
        return note_position


    def change_gamma(self, value):
        self.led_gamma = float(value)
        if 0.01 <= self.led_gamma <= 10.0:
            if self.driver == "rpi_ws281x":
                # rpi_ws281x.py interface has no ported method to set gamma by factor, using direct ws
                self.strip.configure_gamma(ws, self.led_gamma)

            # Rebuild colormaps
            cmap.generate_colormaps(cmap.gradients, self.led_gamma)

    def change_brightness(self, value, ispercent=False):
        if ispercent:
            self.brightness_percent = value
        else:
            self.brightness_percent += value
        self.brightness_percent = clamp(self.brightness_percent, 1, 100)
        self.brightness = 255 * self.brightness_percent / 100

        self.usersettings.change_setting_value("brightness_percent", self.brightness_percent)

        self.strip.setBrightness(int(self.brightness))

    def change_led_count(self, value, fixed_number=False):
        count = max(1, int(value if fixed_number else self.led_number + value))
        self.usersettings.change_setting_value("led_count", count)
        # Rebuild driver, render buffers and every consumer together at restart.
        self.usersettings.pending_reset = True

    def change_shift(self, value, fixed_number=False):
        if fixed_number:
            self.shift = value
        else:
            self.shift += value
        self.usersettings.change_setting_value("shift", self.shift)

    def change_reverse(self, value, fixed_number=False):
        if fixed_number:
            self.reverse = value
        else:
            self.reverse += value
        self.reverse = clamp(self.reverse, 0, 1)
        self.usersettings.change_setting_value("reverse", self.reverse)

    def set_adjacent_colors(self, note, color, led_turn_off, fading=1):
        mode = self.ledsettings.adjacent_mode
        if mode == "Off" or not 1 < note < self.led_number - 2:
            return False
        if mode == "RGB" and color != 0 and not led_turn_off:
            color = Color(int(self.ledsettings.adjacent_red * fading), int(self.ledsettings.adjacent_green * fading),
                          int(self.ledsettings.adjacent_blue * fading))

        guides = getattr(self, "keylist_guide", None)
        get_pixel = getattr(self.strip, "getPixelColor", None)
        changed = False
        for direction in (1, -1):
            index = note + direction
            if (self.keylist_status[index] or self.keylist_status[note + 2 * direction]
                    or (guides is not None and guides[index])):
                continue
            if get_pixel is None or get_pixel(index) != color:
                changed = True
            self.strip.setPixelColor(index, color)
        return changed
