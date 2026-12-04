from __future__ import annotations

import contextlib
import io
import os
import sys
import tkinter as tk
import unittest
from tkinter import ttk
from typing import List, Tuple

from pytradeviz import PRICE_SOURCES, PRICE_UPDATE_ASSETS, PyTradeViz
from test_strategies_window import (
    assert_on_one_line, descendants, find_button, in_reading_order, opened_windows,
)
from test_strategy_rules_window import choose

# What the program starts with.
DEFAULTS = {"asset": "Stocks", "source": "Yahoo Finance"}


@unittest.skipUnless(
    os.environ.get("DISPLAY") or sys.platform in ("win32", "darwin"),
    "A graphical display is required for Tk integration tests",
)
class PriceUpdateSettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            self.viz = PyTradeViz(tk, ttk, {"price_data": []})
        self.addCleanup(self.destroy_window)
        self.viz.window.update()

    def destroy_window(self) -> None:
        with contextlib.suppress(tk.TclError):
            self.viz.window.destroy()

    def file_menu(self) -> tk.Menu:
        return self.viz.menu_bar.nametowidget(self.viz.menu_bar.entrycget("File", "menu"))

    def open_window(self) -> tk.Toplevel:
        """Choose Price Update Settings from the File drop-down and return the window it opens."""
        self.file_menu().invoke("Price Update Settings")
        self.viz.window.update()
        (window,) = opened_windows(self.viz.window)
        return window

    def radio_buttons(self, window: tk.Toplevel) -> List[tk.Radiobutton]:
        return in_reading_order(window, tk.Radiobutton)

    def source_box(self, window: tk.Toplevel) -> ttk.Combobox:
        (box,) = descendants(window, ttk.Combobox)
        return box

    def shown(self, window: tk.Toplevel) -> Tuple[str, str]:
        """What the window shows as chosen: what to update, and the price source."""
        (variable,) = {str(button.cget("variable")) for button in self.radio_buttons(window)}
        return window.getvar(variable), self.source_box(window).get()

    def press(self, window: tk.Toplevel, text: str) -> None:
        find_button(window, text).invoke()
        self.viz.window.update()

    # The item and its window.

    def test_item_follows_the_data_file_items_of_the_file_menu(self) -> None:
        menu = self.file_menu()
        labels = [menu.entrycget(index, "label") for index in range(menu.index("end") + 1)]
        self.assertEqual(
            labels, ["Open Data File", "Close Data File", "Price Update Settings", "About", "Exit"])

    def test_item_opens_a_modal_window(self) -> None:
        window = self.open_window()
        self.assertEqual(window.title(), "Price Update Settings")
        self.assertTrue(window.winfo_viewable())
        self.assertEqual(str(window.grab_current()), str(window))

    def test_window_has_a_radio_button_for_crypto_and_one_for_stocks(self) -> None:
        self.assertEqual(PRICE_UPDATE_ASSETS, ("Crypto", "Stocks"))
        window = self.open_window()
        crypto, stocks = self.radio_buttons(window)
        self.assertEqual((crypto.cget("text"), stocks.cget("text")), ("Crypto", "Stocks"))
        assert_on_one_line(self, [crypto, stocks])
        # The two share a variable, so choosing one lets go of the other.
        stocks.invoke()
        self.assertEqual(self.shown(window)[0], "Stocks")
        crypto.invoke()
        self.assertEqual(self.shown(window)[0], "Crypto")

    def test_drop_down_holds_yahoo_finance_and_nothing_else(self) -> None:
        self.assertEqual(PRICE_SOURCES, ("Yahoo Finance",))
        box = self.source_box(self.open_window())
        self.assertEqual(box.tk.splitlist(box.cget("values")), ("Yahoo Finance",))
        self.assertEqual(box.get(), "Yahoo Finance")
        # A choice is made from the list, and nothing can be typed.
        self.assertEqual(str(box.cget("state")), "readonly")
        # The text of a choice is not offered to other programs as the selection.
        self.assertFalse(box.tk.getboolean(box.cget("exportselection")))

    def test_text_of_a_choice_is_not_left_selected(self) -> None:
        box = self.source_box(self.open_window())
        choose(box, "Yahoo Finance")
        self.assertEqual(box.get(), "Yahoo Finance")
        self.assertFalse(box.selection_present())

    def test_each_choice_is_named_on_its_line(self) -> None:
        window = self.open_window()
        update, source = in_reading_order(window, tk.Label)
        self.assertEqual((update.cget("text"), source.cget("text")), ("Update:", "Price source:"))
        assert_on_one_line(self, [update] + self.radio_buttons(window))
        assert_on_one_line(self, [source, self.source_box(window)])

    def test_cancel_and_apply_are_the_only_buttons(self) -> None:
        window = self.open_window()
        buttons = in_reading_order(window, tk.Button)
        self.assertEqual([button.cget("text") for button in buttons], ["Cancel", "Apply"])
        assert_on_one_line(self, buttons)
        # They are under the choices.
        box = self.source_box(window)
        self.assertGreaterEqual(buttons[0].winfo_rooty(), box.winfo_rooty() + box.winfo_height())

    # What the buttons do.

    def test_program_starts_with_stocks_and_yahoo_finance(self) -> None:
        self.assertEqual(self.viz.price_update_settings, DEFAULTS)
        self.assertEqual(self.shown(self.open_window()), ("Stocks", "Yahoo Finance"))

    def test_apply_keeps_the_choices_and_closes_the_window(self) -> None:
        window = self.open_window()
        self.radio_buttons(window)[0].invoke()
        # Nothing is kept before Apply is pressed.
        self.assertEqual(self.viz.price_update_settings, DEFAULTS)
        self.press(window, "Apply")
        self.assertEqual(self.viz.price_update_settings, {"asset": "Crypto", "source": "Yahoo Finance"})
        self.assertEqual(opened_windows(self.viz.window), [])
        # The main window has the mouse and the keyboard again.
        self.assertIsNone(self.viz.window.grab_current())

    def test_cancel_closes_the_window_and_keeps_nothing(self) -> None:
        window = self.open_window()
        self.radio_buttons(window)[0].invoke()
        self.assertEqual(self.shown(window), ("Crypto", "Yahoo Finance"))
        self.press(window, "Cancel")
        self.assertEqual(opened_windows(self.viz.window), [])
        self.assertEqual(self.viz.price_update_settings, DEFAULTS)
        # Nor does the window remember the choice when it is opened again.
        self.assertEqual(self.shown(self.open_window()), ("Stocks", "Yahoo Finance"))

    def test_close_button_of_the_window_keeps_nothing(self) -> None:
        window = self.open_window()
        self.radio_buttons(window)[0].invoke()
        # What the window manager has the program do when the close button is pressed.
        window.tk.call(window.protocol("WM_DELETE_WINDOW"))
        self.viz.window.update()
        self.assertEqual(opened_windows(self.viz.window), [])
        self.assertEqual(self.viz.price_update_settings, DEFAULTS)

    def test_window_opens_with_what_was_applied(self) -> None:
        window = self.open_window()
        self.radio_buttons(window)[0].invoke()
        self.press(window, "Apply")
        window = self.open_window()
        self.assertEqual(self.shown(window), ("Crypto", "Yahoo Finance"))
        # And back again.
        self.radio_buttons(window)[1].invoke()
        self.press(window, "Apply")
        self.assertEqual(self.viz.price_update_settings, DEFAULTS)
        self.assertEqual(self.shown(self.open_window()), ("Stocks", "Yahoo Finance"))

    def test_reset_leaves_the_settings_as_they_are(self) -> None:
        window = self.open_window()
        self.radio_buttons(window)[0].invoke()
        self.press(window, "Apply")
        # Reset is for the indicators and the drawings of the chart.
        self.viz.reset_chart_configuration()
        self.assertEqual(self.viz.price_update_settings, {"asset": "Crypto", "source": "Yahoo Finance"})


if __name__ == "__main__":
    unittest.main()
