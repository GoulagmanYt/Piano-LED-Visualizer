import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from lib import colormaps as cmap
from lib.activation_guard import validation_active
from lib.functions import startup_animation, fastColorWipe
from lib.learnmidi import LearnMIDI
from lib.ledsettings import LedSettings
from lib.ledstrip import LedStrip
from lib.log_setup import logger, apply_log_setting
from lib.menulcd import MenuLCD
from lib.midi_playback_scheduler import MidiPlaybackScheduler
from lib.midiports import MidiPorts
from lib.platform import PlatformRasp, PlatformNull, Hotspot
from lib.savemidi import SaveMIDI
from lib.usersettings import UserSettings


class ComponentInitializer:
    def __init__(self, args):
        self.args = args
        
        # Phase 1: Initialize independent components in parallel
        with ThreadPoolExecutor(max_workers=3) as executor:
            platform_future = executor.submit(
                lambda: PlatformRasp() if self.args.appmode == "platform" else PlatformNull()
            )
            usersettings_future = executor.submit(UserSettings)
            saving_future = executor.submit(SaveMIDI)
            
            # Wait for all phase 1 components
            self.platform = platform_future.result()
            self.usersettings = usersettings_future.result()
            self.saving = saving_future.result()
            
            apply_log_setting(self.usersettings.get_setting_value("disable_logs"))
        
        # Phase 2: Initialize components that depend on UserSettings in parallel
        with ThreadPoolExecutor(max_workers=2) as executor:
            midiports_future = executor.submit(MidiPorts, self.usersettings, defer_start=True)
            ledsettings_future = executor.submit(LedSettings, self.usersettings)
            
            # Wait for phase 2 components
            self.midiports = midiports_future.result()
            self.ledsettings = ledsettings_future.result()
        
        # Phase 3: Initialize LedStrip (depends on LedSettings)
        self.ledstrip = LedStrip(self.usersettings, self.ledsettings, self.args.leddriver)
        
        # Phase 4: Initialize Hotspot (depends on Platform)
        self.hotspot = Hotspot(self.platform)
        
        # Phase 5: Initialize LearnMIDI (depends on multiple components)
        self.learning = LearnMIDI(self.usersettings, self.ledsettings, self.midiports, self.ledstrip)
        
        # Phase 6: Initialize MenuLCD (depends on everything)
        self.menu = MenuLCD("config/menu.xml", self.args, self.usersettings, self.ledsettings,
                            self.ledstrip, self.learning, self.saving, self.midiports,
                            self.hotspot, self.platform)
        self.playback_scheduler = MidiPlaybackScheduler(
            self.midiports,
            self.saving,
            self.menu,
            self.ledsettings,
            self.ledstrip,
        )
        self.saving.playback_scheduler = self.playback_scheduler
        self.setup_components()

    def setup_components(self):
        logger.info(self.args)
        
        cmap.gradients.update(cmap.load_colormaps())
        # Build lightweight previews for all available gradients (used by web UI)
        cmap.ensure_colormap_previews()
        
        # Determine which colormap(s) are needed based on current color mode
        colormaps_to_generate = []
        if self.ledsettings.color_mode == "Rainbow":
            colormap_name = getattr(self.ledsettings, "rainbow_colormap_safe", self.ledsettings.rainbow_colormap)
            if colormap_name and colormap_name in cmap.gradients:
                colormaps_to_generate.append(colormap_name)
        elif self.ledsettings.color_mode == "VelocityRainbow":
            colormap_name = getattr(self.ledsettings, "velocityrainbow_colormap_safe", self.ledsettings.velocityrainbow_colormap)
            if colormap_name and colormap_name in cmap.gradients:
                colormaps_to_generate.append(colormap_name)
        
        # Generate only the currently selected colormap(s) at startup
        # Others will be generated lazily on first access
        if colormaps_to_generate:
            cmap.generate_colormaps(cmap.gradients, self.ledstrip.led_gamma, colormaps_to_generate)
        
        cmap.update_multicolor(self.ledsettings.multicolor_range, self.ledsettings.multicolor)
        cmap.set_current_gamma(self.ledstrip.led_gamma)

        fastColorWipe(self.ledstrip.strip, True, self.ledsettings)

        self.midiports.add_instance(self.menu)
        self.ledsettings.add_instance(self.menu, self.ledstrip)
        self.saving.add_instance(self.menu)
        self.learning.add_instance(self.menu)

        self.menu.show()
        self.midiports.last_activity = time.time()
        self.hotspot.hotspot_script_time = time.time()

        if not validation_active():
            self.start_background_workers()


    def start_background_workers(self):
        if hasattr(self.platform, "check_and_enable_spi"):
            self.platform.check_and_enable_spi()

        def disable_midi_scripts():
            try:
                self.platform.disable_system_midi_scripts()
            except Exception as error:
                logger.warning("Error disabling system MIDI scripts: %s", error)

        def install_midi2abc():
            try:
                self.platform.install_midi2abc()
            except Exception as error:
                logger.warning("Error installing midi2abc: %s", error)

        if not self.args.skipupdate:
            threading.Thread(target=disable_midi_scripts, daemon=True).start()
        threading.Thread(target=install_midi2abc, daemon=True).start()
        self.midiports.open_ports_and_start()
        self.midiports.start_midi_monitor()
        threading.Thread(target=startup_animation,
                         args=(self.ledstrip, self.ledsettings, 3800, self.midiports),
                         daemon=True).start()
