from __future__ import annotations

import contextlib
import io
import os
import sys
import tkinter as tk
import tkinter.font as tkfont
import unittest
from tkinter import ttk
from typing import List, Set, Tuple
from unittest import mock

from pytradeviz import PyTradeViz
from test_roi import load_price_rows
from test_ticker_label import NoTickerSource

# The wifi symbol: three arcs over a dot.
WIFI_PICTURE = (
    "......########......",
    "....############....",
    "..#####......#####..",
    ".###............###.",
    ".##....######....##.",
    ".....##########.....",
    "....###......###....",
    "....##........##....",
    "........####........",
    "......########......",
    ".......#....#.......",
    ".........##.........",
    "........####........",
    "........####........",
    ".........##.........",
)


def picture_rows(icon: tk.PhotoImage) -> List[str]:
    """The rows of an icon, with # for a pixel that is drawn and . for one that is clear."""
    return ["".join("." if icon.transparency_get(x, y) else "#" for x in range(icon.width()))
            for y in range(icon.height())]


def ink_colors(icon: tk.PhotoImage) -> Set[tuple]:
    return {icon.get(x, y) for x in range(icon.width()) for y in range(icon.height())
            if not icon.transparency_get(x, y)}


@unittest.skipUnless(
    os.environ.get("DISPLAY") or sys.platform in ("win32", "darwin"),
    "A graphical display is required for Tk integration tests",
)
class WifiItemTests(unittest.TestCase):
    def setUp(self) -> None:
        self.viz = self.make_program()
        self.addCleanup(self.destroy_window)
        # The window keeps the size that it starts with, so the bar is seen as it first appears.
        self.viz.window.update()
        self.bar = self.viz.menu_bar
        self.wifi = self.bar.index("end")
        self.blank = self.wifi - 1

    def make_program(self) -> PyTradeViz:
        # The wifi item can be chosen only while a data file is open, so the program is given
        # what stands for one.
        with contextlib.redirect_stdout(io.StringIO()):
            return PyTradeViz(
                tk, ttk, {"price_data": load_price_rows()}, data_source=NoTickerSource())

    def destroy_window(self) -> None:
        with contextlib.suppress(tk.TclError):
            self.viz.window.destroy()

    def require_x11(self) -> None:
        if self.viz.window.tk.call("tk", "windowingsystem") != "x11":
            self.skipTest("Only on X11 does Tk draw the menu bar itself and tell where its items are")

    def resize(self, size: str) -> None:
        self.viz.window.geometry(size)
        self.viz.window.update()

    def bar_size(self) -> Tuple[int, int]:
        """Width and height of the bar that Tk draws along the top of the window."""
        call = self.viz.window.tk.call
        copy = self.viz.menu_bar_copy()
        return int(call("winfo", "width", copy)), int(call("winfo", "height", copy))

    def item_x(self, index: int) -> int:
        return int(self.viz.window.tk.call(self.viz.menu_bar_copy(), "xposition", index))

    def item_y(self, index: int) -> int:
        return int(self.viz.window.tk.call(self.viz.menu_bar_copy(), "yposition", index))

    def wifi_columns(self) -> Tuple[int, int]:
        """The first and the last column of the drawn bar that the wifi item covers."""
        call = self.viz.window.tk.call
        copy = self.viz.menu_bar_copy()
        width, _ = self.bar_size()
        y = self.item_y(self.wifi) + 5
        columns = [x for x in range(width) if str(call(copy, "index", f"@{x},{y}")) == str(self.wifi)]
        return columns[0], columns[-1]

    def assert_wifi_item_ends_the_bar(self, message: str = "") -> None:
        bar_width, _ = self.bar_size()
        self.assertEqual(bar_width, self.viz.window.winfo_width(), message)
        # One row: the wifi item is level with the items that show text.
        rows = {self.item_y(index) for index in range(self.wifi + 1) if index != self.blank}
        self.assertEqual(len(rows), 1, message)
        # It ends as far from the right edge of the bar as the first item starts from the left
        # edge, and is no wider than at its natural size.
        first, last = self.wifi_columns()
        self.assertEqual(last, bar_width - 1 - self.item_x(0), message)
        self.assertEqual(first, self.item_x(self.wifi), message)
        padding = first - self.item_x(self.blank) - self.viz.menu_spacer.width()
        self.assertEqual(last - first + 1, self.viz.wifi_icon.width() + padding, message)

    # The items.

    def test_wifi_item_is_the_last_item_of_the_menu_bar(self) -> None:
        self.assertEqual(self.bar.type(self.wifi), "command")
        self.assertEqual(self.bar.entrycget(self.wifi, "image"), str(self.viz.wifi_icon))
        self.assertEqual(self.bar.entrycget(self.wifi, "label"), "")
        self.assertEqual(self.bar.entrycget(self.wifi, "state"), "normal")
        self.assertEqual(self.bar.entrycget(self.wifi - 2, "label"), "Reset")

    def test_blank_item_before_the_wifi_item_cannot_be_chosen(self) -> None:
        self.assertEqual(self.bar.type(self.blank), "command")
        self.assertEqual(self.bar.entrycget(self.blank, "image"), str(self.viz.menu_spacer))
        self.assertEqual(self.bar.entrycget(self.blank, "label"), "")
        self.assertEqual(self.bar.entrycget(self.blank, "state"), "disabled")
        self.assertEqual(self.bar.entrycget(self.blank, "command"), "")
        # Nothing is drawn in it, and it is not lit up the way the wifi item is.
        spacer = self.viz.menu_spacer
        self.assertEqual(spacer.height(), 1)
        self.assertTrue(all(spacer.transparency_get(x, 0) for x in range(spacer.width())))
        self.bar.activate(self.blank)
        self.assertIsNone(self.bar.index("active"))
        self.bar.activate(self.wifi)
        self.assertEqual(self.bar.index("active"), self.wifi)

    # The icon.

    def test_icon_shows_the_wifi_symbol_in_a_line_of_the_menu_font(self) -> None:
        icon = self.viz.wifi_icon
        font = tkfont.Font(root=self.viz.window, font=self.bar.cget("font"))
        height = max(15, font.metrics("linespace"))
        self.assertEqual((icon.width(), icon.height()), (20, height))
        # The symbol is in the middle, with an odd row that is left over below it.
        above = (height - 15) // 2
        clear = "." * 20
        rows = picture_rows(icon)
        self.assertEqual(rows[:above], [clear] * above)
        self.assertEqual(tuple(rows[above:above + 15]), WIFI_PICTURE)
        self.assertEqual(rows[above + 15:], [clear] * (height - 15 - above))

    def test_make_wifi_icon_uses_the_color_and_the_height_it_is_given(self) -> None:
        tall = self.viz.make_wifi_icon(tk, "red", 31)
        self.assertEqual((tall.width(), tall.height()), (20, 31))
        self.assertEqual(tuple(picture_rows(tall)[8:23]), WIFI_PICTURE)
        self.assertEqual(ink_colors(tall), {(255, 0, 0)})
        # Never shorter than the symbol.
        short = self.viz.make_wifi_icon(tk, "black", 10)
        self.assertEqual(tuple(picture_rows(short)), WIFI_PICTURE)

    def test_icon_stays_black_in_dark_mode(self) -> None:
        icon = self.viz.wifi_icon
        self.assertEqual(ink_colors(icon), {(0, 0, 0)})
        self.viz.toggle_dark_mode()
        self.assertEqual(self.bar.entrycget(self.wifi, "image"), str(icon))
        self.assertEqual(ink_colors(icon), {(0, 0, 0)})

    # Clicking. What a click starts is in test_price_update.

    def test_clicking_the_wifi_item_calls_on_wifi_click(self) -> None:
        # The item keeps the function that it was given, so the program is made again while the
        # function is replaced.
        self.destroy_window()
        with mock.patch.object(PyTradeViz, "on_wifi_click") as on_wifi_click:
            self.viz = self.make_program()
        self.viz.menu_bar.invoke(self.blank)
        on_wifi_click.assert_not_called()
        self.viz.menu_bar.invoke(self.wifi)
        on_wifi_click.assert_called_once_with()

    # Where the item is.

    def test_wifi_item_ends_the_bar_when_the_program_starts(self) -> None:
        self.require_x11()
        self.assert_wifi_item_ends_the_bar()

    def test_wifi_item_ends_the_bar_after_the_window_is_resized(self) -> None:
        self.require_x11()
        _, height = self.bar_size()
        for size in ("1200x800", "1400x900", "1021x750", "1020x750"):
            self.resize(size)
            self.assert_wifi_item_ends_the_bar(size)
            self.assertEqual(self.bar_size()[1], height, size)

    def test_wifi_item_is_above_the_time_frame_tabs(self) -> None:
        self.require_x11()
        call = self.viz.window.tk.call
        copy = self.viz.menu_bar_copy()
        tabs = self.viz.timeframe_bar
        for size in ("1020x750", "1400x900"):
            self.resize(size)
            bar_x, bar_y = int(call("winfo", "rootx", copy)), int(call("winfo", "rooty", copy))
            # Within the columns of the row of tabs, which ends at the right edge of the window.
            first, last = self.wifi_columns()
            self.assertGreaterEqual(bar_x + first, tabs.winfo_rootx(), size)
            self.assertLess(bar_x + last, tabs.winfo_rootx() + tabs.winfo_width(), size)
            # The tabs are the first thing under the bar.
            gap = tabs.winfo_rooty() - (bar_y + self.bar_size()[1])
            self.assertTrue(0 <= gap < tabs.winfo_height(), (size, gap))

    def test_bar_is_not_fitted_again_when_the_window_only_gets_taller(self) -> None:
        self.require_x11()
        spacer = self.viz.menu_spacer
        with mock.patch.object(spacer, "configure", wraps=spacer.configure) as configure:
            self.resize("1020x900")
            configure.assert_not_called()
            self.resize("1100x900")
            configure.assert_called()
        self.assert_wifi_item_ends_the_bar()

    def test_bar_is_fitted_again_after_a_window_too_narrow_for_its_items(self) -> None:
        self.require_x11()
        # The program does not let its window get this narrow, so the test lifts the limit.
        self.viz.window.minsize(300, 300)
        width, height = self.bar_size()
        # What the items need: the bar without the stretch of the blank item.
        needed = width - (self.viz.menu_spacer.width() - 1)
        # Any narrower, and Tk wraps the bar: the wifi item starts a second row.
        self.resize(f"{needed - 20}x500")
        self.assertGreater(self.item_y(self.wifi), self.item_y(0))
        self.assertEqual(self.viz.menu_spacer.width(), 1)
        # Back at the width that it had, the bar is one row again and the wifi item ends it.
        self.resize(f"{width}x750")
        self.assertEqual(self.bar_size(), (width, height))
        self.assert_wifi_item_ends_the_bar()
        # A window just wide enough for the items leaves the blank one a single pixel wide.
        self.resize(f"{needed}x500")
        self.assertEqual(self.viz.menu_spacer.width(), 1)
        self.assert_wifi_item_ends_the_bar()


if __name__ == "__main__":
    unittest.main()
