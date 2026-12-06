class DisplayRefreshPolicy:
    def __init__(self):
        self._static_menu_restored = False
        self._restore_requested = False
        self._screen_was_on = True
        self._last_scroll_tick = float("-inf")

    def reset_static_menu(self, *, immediate=False):
        """Allow another static restore, or request a render on the next pass."""
        self._static_menu_restored = False
        self._restore_requested |= immediate

    def should_show_static_menu(self, elapsed_time, hold_time, scroll_needed, should_refresh):
        if elapsed_time <= hold_time:
            self._static_menu_restored = False
            return False
        if not should_refresh:
            return False
        if scroll_needed:
            return True
        if self._static_menu_restored:
            return False
        self._static_menu_restored = True
        return True

    def render_action(self, *, now, screen_on, scroll_needed, elapsed_time, hold_time, should_refresh):
        if not screen_on:
            self._screen_was_on = False
            self._static_menu_restored = False
            return None

        restore = self._restore_requested or not self._screen_was_on
        self._screen_was_on = True
        self._restore_requested = False
        if scroll_needed:
            self._static_menu_restored = False
            # A forced redraw also advances the title, so it takes this tick.
            if restore or now >= self._last_scroll_tick + 0.2:
                self._last_scroll_tick = now
                return "scroll"
            return None

        if restore:
            self._static_menu_restored = elapsed_time > hold_time
            return "show"
        if self.should_show_static_menu(elapsed_time, hold_time, scroll_needed, should_refresh):
            return "show"
        return None
