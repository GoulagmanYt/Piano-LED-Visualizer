#!/usr/bin/env python3

import sys
import unittest

sys.path.append("./")
sys.path.append("../")

from lib.display_refresh_policy import DisplayRefreshPolicy


class TestDisplayRefreshPolicy(unittest.TestCase):
    def test_static_menu_is_restored_only_once_after_hold_time(self):
        policy = DisplayRefreshPolicy()

        first = policy.should_show_static_menu(elapsed_time=20, hold_time=16, scroll_needed=False, should_refresh=True)
        second = policy.should_show_static_menu(elapsed_time=20, hold_time=16, scroll_needed=False, should_refresh=True)

        self.assertTrue(first)
        self.assertFalse(second)

    def test_hold_period_reset_allows_future_restore(self):
        policy = DisplayRefreshPolicy()

        policy.should_show_static_menu(elapsed_time=20, hold_time=16, scroll_needed=False, should_refresh=True)
        policy.should_show_static_menu(elapsed_time=5, hold_time=16, scroll_needed=False, should_refresh=True)
        third = policy.should_show_static_menu(elapsed_time=20, hold_time=16, scroll_needed=False, should_refresh=True)

        self.assertTrue(third)

    def test_scrolling_menu_can_still_refresh_repeatedly(self):
        policy = DisplayRefreshPolicy()

        first = policy.should_show_static_menu(elapsed_time=20, hold_time=16, scroll_needed=True, should_refresh=True)
        second = policy.should_show_static_menu(elapsed_time=20, hold_time=16, scroll_needed=True, should_refresh=True)

        self.assertTrue(first)
        self.assertTrue(second)

    def test_reset_static_menu_enables_refresh(self):
        policy = DisplayRefreshPolicy()

        first = policy.should_show_static_menu(elapsed_time=20, hold_time=16, scroll_needed=False, should_refresh=True)
        second = policy.should_show_static_menu(elapsed_time=20, hold_time=16, scroll_needed=False, should_refresh=True)
        self.assertTrue(first)
        self.assertFalse(second)

        policy.reset_static_menu()
        third = policy.should_show_static_menu(elapsed_time=20, hold_time=16, scroll_needed=False, should_refresh=True)
        self.assertTrue(third)


def test_housekeeping_renders_one_frame_for_scroll_and_saver_exit(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from lib.menulcd import MenuLCD
    if sys.platform == "win32":
        monkeypatch.setitem(sys.modules, "fcntl", SimpleNamespace())
    from visualizer import VisualizerApp

    clock = [20.0]
    monkeypatch.setattr("visualizer.time.monotonic", lambda: clock[0])
    menu = MenuLCD.__new__(MenuLCD)
    menu.screensaver_is_running = True
    menu.screen_status = 0
    menu.screen_on = 1
    menu.scroll_needed = True
    menu.current_location = "menu"
    menu.LCD = SimpleNamespace(LCD_ShowImage=Mock())

    def wake(*, reinit_registers):
        assert reinit_registers
        menu.screen_status = 1

    monkeypatch.setattr(menu, "wake_screen", wake)
    monkeypatch.setattr(menu, "_show_locked", lambda *args: menu.LCD.LCD_ShowImage())
    app = VisualizerApp.__new__(VisualizerApp)
    app.ci = SimpleNamespace()
    app.display_refresh_policy = DisplayRefreshPolicy()
    app.screen_hold_time = 16
    app.state_manager = SimpleNamespace(is_active_use=lambda: True, should_refresh_screen=lambda: True,
                                         should_run_screensaver=lambda _: False)

    app.check_screensaver(None, menu)
    app.update_display(20, menu)
    assert menu.LCD.LCD_ShowImage.call_count == 1
    clock[0] = 20.1
    app.update_display(20, menu)
    assert menu.LCD.LCD_ShowImage.call_count == 1
    clock[0] = 20.21
    app.update_display(20, menu)
    assert menu.LCD.LCD_ShowImage.call_count == 2

    menu.scroll_needed = False
    app.update_display(10, menu)
    assert menu.LCD.LCD_ShowImage.call_count == 2
    app.update_display(20, menu)
    app.update_display(20, menu)
    assert menu.LCD.LCD_ShowImage.call_count == 3

    menu.screen_on = 0
    app.update_display(20, menu)
    assert menu.LCD.LCD_ShowImage.call_count == 3
    menu.screen_on = 1
    app.update_display(2, menu)
    assert menu.LCD.LCD_ShowImage.call_count == 4


def test_cancelled_saver_worker_cannot_turn_the_restored_lcd_off(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from lib.menulcd import MenuLCD
    if sys.platform == "win32":
        monkeypatch.setitem(sys.modules, "fcntl", SimpleNamespace())
    from visualizer import VisualizerApp
    from lib import functions

    menu = MenuLCD.__new__(MenuLCD)
    menu.screensaver_settings = dict.fromkeys(("local_ip", "ram", "temp", "network_usage", "sd_card_space"), "0")
    menu.screen_off_delay = 1
    menu.screen_on = menu.screen_status = 1
    menu.screensaver_is_running = False
    menu.wake_screen = Mock()
    gpio = Mock()
    monkeypatch.setattr(functions, "GPIO", gpio)
    monkeypatch.setattr(functions, "manage_idle_animation", lambda *args: None)
    monkeypatch.setattr(functions.time, "perf_counter", lambda: 100.0)
    # Once the worker has reached the state check, the housekeeping pass
    # claims the exit before the worker gets to touch the backlight.
    app = VisualizerApp.__new__(VisualizerApp)
    app.display_refresh_policy = DisplayRefreshPolicy()
    active = [False]
    midi = SimpleNamespace()
    state = SimpleNamespace(is_idle=lambda: False, is_active_use=lambda: active[0])

    def exit_from_housekeeping(*args):
        active[0] = True
        app.check_screensaver(midi, menu)

    state.update_state = exit_from_housekeeping
    app.state_manager = state
    functions.screensaver(menu, midi, SimpleNamespace(start_time=0), None, None, state,
                          restore_menu_on_exit=False)
    assert menu.screen_status == 1
    gpio.output.assert_not_called()
    menu.wake_screen.assert_called_once_with(reinit_registers=False)


if __name__ == "__main__":
    unittest.main()
