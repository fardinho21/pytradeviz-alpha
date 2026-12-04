from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import time
import tkinter as tk
import unittest
from concurrent.futures import Future
from pathlib import Path
from tkinter import ttk
from typing import Any, Callable, List, Optional, Tuple
from unittest import mock

from paginated_price_data import PaginatedPriceData
from price_updater import PriceUpdateError
from pytradeviz import PyTradeViz, price_source_ticker
from test_strategies_window import collect_callback_errors
from test_wifi_item import ink_colors, picture_rows

# A data file whose latest day is 2026-11-25.
FILE_TEXT = (
    "NVDA/USD\n"
    "date,open,high,low,close,volume\n"
    "2026-11-23,150,152,149,151,1000\n"
    "2026-11-24,151,153,150,152,1100\n"
    "2026-11-25,152,154,151,153,1200\n"
)
# What a price update reads for its ticker: two days that the file has, and three that it lacks.
FETCHED = [
    "2026-11-24,151,153,150,152,1100",
    "2026-11-25,152,154,151,153,1200",
    "2026-11-27,153,155,152,154,1300",
    "2026-11-30,154,156,153,155,1400",
    "2026-12-01,155,157,154,156,1500",
]
MISSING_TEXT = "".join(line + "\n" for line in FETCHED[2:])


class PriceSourceTickerTests(unittest.TestCase):
    def test_stock_goes_by_what_is_before_the_slash(self) -> None:
        self.assertEqual(price_source_ticker("NVDA/USD", "Stocks"), "NVDA")
        self.assertEqual(price_source_ticker("F/USD", "Stocks"), "F")

    def test_crypto_goes_by_both_parts_with_a_dash_between_them(self) -> None:
        self.assertEqual(price_source_ticker("XRP/USD", "Crypto"), "XRP-USD")
        self.assertEqual(price_source_ticker("BTC/USD", "Crypto"), "BTC-USD")

    def test_ticker_without_a_slash_is_asked_for_as_it_is(self) -> None:
        for asset in ("Crypto", "Stocks"):
            self.assertEqual(price_source_ticker("NVDA", asset), "NVDA", asset)
            self.assertEqual(price_source_ticker(" BTC-USD ", asset), "BTC-USD", asset)
            self.assertEqual(price_source_ticker("NVDA/", asset), "NVDA", asset)

    def test_file_without_a_ticker_has_no_name_to_ask_for(self) -> None:
        for asset in ("Crypto", "Stocks"):
            self.assertEqual(price_source_ticker(None, asset), "", asset)
            self.assertEqual(price_source_ticker("", asset), "", asset)
            self.assertEqual(price_source_ticker("/USD", asset), "", asset)


@unittest.skipUnless(
    os.environ.get("DISPLAY") or sys.platform in ("win32", "darwin"),
    "A graphical display is required for Tk integration tests",
)
class PriceUpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.path = self.make_file("NVDA.csv", FILE_TEXT)
        # No browser is started here. Each run that the program asks the price updater for gets
        # a Future that the test brings to its end.
        self.runs: List[Future] = []
        self.updater = self.patch("pytradeviz.PriceUpdater")
        self.updater.return_value.run.side_effect = self.start_run
        # The program looks every few milliseconds whether a run has ended.
        self.patch("pytradeviz.PRICE_UPDATE_CHECK_MS", 5)
        self.showerror = self.patch("pytradeviz.messagebox.showerror")
        self.viz = self.make_program()

    def patch(self, target: str, *replacement: Any) -> Any:
        patcher = mock.patch(target, *replacement)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def make_program(self, rows: Optional[List[List[Any]]] = None, source: Any = None) -> PyTradeViz:
        with contextlib.redirect_stdout(io.StringIO()):
            viz = PyTradeViz(tk, ttk, {"price_data": rows or []}, data_source=source)
        collect_callback_errors(self, viz.window)
        self.addCleanup(self.destroy_window, viz)
        viz.window.update()
        return viz

    def destroy_window(self, viz: PyTradeViz) -> None:
        with contextlib.suppress(tk.TclError):
            viz.window.destroy()

    def make_file(self, name: str, text: str) -> Path:
        path = self.folder / name
        path.write_text(text, encoding="utf-8", newline="")
        return path

    def file_text(self, path: Optional[Path] = None) -> str:
        with open(path or self.path, encoding="utf-8", newline="") as file:
            return file.read()

    def open_file(self, path: Path) -> None:
        with mock.patch("pytradeviz.filedialog.askopenfilename", return_value=str(path)):
            self.viz.open_data_file()
        self.viz.window.update()

    def start_run(self, ticker: str, window: Any = None) -> Optional[Future]:
        """What run() of the price updater does here: hand out the Future of a run."""
        # The real one tells that no ticker is loaded, and starts nothing.
        if not ticker:
            return None
        future: Future = Future()
        self.runs.append(future)
        return future

    def item(self) -> Tuple[str, str]:
        """The picture and the state of the wifi item. The bar that Tk draws has the same."""
        bar = self.viz.menu_bar
        wifi = bar.index("end")
        shown = bar.entrycget(wifi, "image"), bar.entrycget(wifi, "state")
        call = self.viz.window.tk.call
        if call("tk", "windowingsystem") == "x11":
            copy = self.viz.menu_bar_copy()
            drawn = tuple(str(call(copy, "entrycget", wifi, option)) for option in ("-image", "-state"))
            self.assertEqual(drawn, shown)
        return shown

    def click(self) -> None:
        self.viz.menu_bar.invoke(self.viz.menu_bar.index("end"))
        self.viz.window.update()

    def let_time_pass(self, seconds: float = 0.05) -> None:
        """Long enough for the program to look several times whether a run has ended."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.viz.window.update()
            time.sleep(0.005)

    def wait_until(self, reached: Callable[[], bool]) -> None:
        deadline = time.monotonic() + 5
        while not reached():
            self.assertLess(time.monotonic(), deadline, "the program did not get there")
            self.viz.window.update()
            time.sleep(0.005)

    def end_run(self, lines: Optional[List[str]] = None, error: Optional[Exception] = None) -> None:
        """End the run that is going, with the lines that it read or with what went wrong, and
        wait for the program to find out."""
        if error is None:
            self.runs[-1].set_result(lines)
        else:
            self.runs[-1].set_exception(error)
        self.wait_until(lambda: self.item()[0] == str(self.viz.wifi_icon))

    # When the item can be chosen.

    def test_item_cannot_be_chosen_while_no_file_is_open(self) -> None:
        self.assertEqual(self.item(), (str(self.viz.wifi_icon), "disabled"))
        self.click()
        # Nor does the function of the item start anything.
        self.viz.on_wifi_click()
        self.updater.assert_not_called()

    def test_item_can_be_chosen_while_a_file_is_open(self) -> None:
        self.open_file(self.path)
        self.assertEqual(self.item(), (str(self.viz.wifi_icon), "normal"))
        self.viz.close_data_file()
        self.viz.window.update()
        self.assertEqual(self.item(), (str(self.viz.wifi_icon), "disabled"))
        self.open_file(self.path)
        self.assertEqual(self.item(), (str(self.viz.wifi_icon), "normal"))

    def test_item_can_be_chosen_in_a_program_that_starts_with_a_file(self) -> None:
        self.viz.window.destroy()
        source = PaginatedPriceData(self.path, require_named_columns=True)
        self.viz = self.make_program(source.load_initial(), source)
        self.assertEqual(self.item(), (str(self.viz.wifi_icon), "normal"))

    def test_item_cannot_be_chosen_when_the_candles_come_from_no_file(self) -> None:
        self.viz.window.destroy()
        rows = PaginatedPriceData(self.path, require_named_columns=True).load_initial()
        # The program is given the candles only, so there is no file to add prices to.
        self.viz = self.make_program(rows)
        self.assertEqual(len(self.viz.price_data), 3)
        self.assertEqual(self.item(), (str(self.viz.wifi_icon), "disabled"))

    # What a click starts.

    def test_click_asks_for_the_prices_of_the_file_s_ticker(self) -> None:
        self.open_file(self.path)
        self.click()
        # A stock, as the program starts with. The price updater gets the main window for what
        # it may have to tell.
        self.updater.return_value.run.assert_called_once_with("NVDA", self.viz.window)
        self.assertEqual(len(self.runs), 1)

    def test_click_asks_for_a_crypto_pair_when_the_settings_say_crypto(self) -> None:
        self.viz.price_update_settings = {"asset": "Crypto", "source": "Yahoo Finance"}
        self.open_file(self.make_file("XRP.csv", FILE_TEXT.replace("NVDA", "XRP")))
        self.click()
        self.updater.return_value.run.assert_called_once_with("XRP-USD", self.viz.window)

    def test_file_without_a_ticker_starts_no_update(self) -> None:
        self.open_file(self.make_file("unnamed.csv", FILE_TEXT.partition("\n")[2]))
        self.click()
        # The price updater is asked, and tells that no ticker is loaded.
        self.updater.return_value.run.assert_called_once_with("", self.viz.window)
        self.assertEqual(self.item(), (str(self.viz.wifi_icon), "normal"))
        self.let_time_pass()
        self.showerror.assert_not_called()

    def test_click_during_an_update_starts_no_second_one(self) -> None:
        self.open_file(self.path)
        self.click()
        self.click()
        self.assertEqual(len(self.runs), 1)
        # Once it has ended, a click starts the next one.
        self.end_run(FETCHED)
        self.click()
        self.assertEqual(len(self.runs), 2)
        self.assertEqual(self.item(), (str(self.viz.wifi_busy_icon), "normal"))

    # The color of the item.

    def test_item_is_blue_while_the_prices_are_fetched(self) -> None:
        self.open_file(self.path)
        self.click()
        busy = self.viz.wifi_busy_icon
        # It can still be chosen, or Tk would draw it faded.
        self.assertEqual(self.item(), (str(busy), "normal"))
        # The same symbol, in the blue that the lines of the chart can have.
        self.assertEqual(picture_rows(busy), picture_rows(self.viz.wifi_icon))
        self.assertEqual(ink_colors(busy), {(30, 136, 229)})
        # It stays blue for as long as the run takes.
        self.let_time_pass()
        self.assertEqual(self.item(), (str(busy), "normal"))
        self.end_run(FETCHED)
        self.assertEqual(self.item(), (str(self.viz.wifi_icon), "normal"))
        self.assertEqual(ink_colors(self.viz.wifi_icon), {(0, 0, 0)})

    def test_item_is_black_again_after_an_update_that_failed(self) -> None:
        self.open_file(self.path)
        self.click()
        self.assertEqual(self.item(), (str(self.viz.wifi_busy_icon), "normal"))
        self.end_run(error=PriceUpdateError("Firefox closed before the prices were read."))
        self.assertEqual(self.item(), (str(self.viz.wifi_icon), "normal"))

    # What an update does to the file.

    def test_days_that_the_file_lacks_are_added_at_its_end(self) -> None:
        self.open_file(self.path)
        self.click()
        self.end_run(FETCHED)
        self.assertEqual(self.file_text(), FILE_TEXT + MISSING_TEXT)
        self.showerror.assert_not_called()

    def test_added_days_are_what_the_load_buttons_show_next(self) -> None:
        self.open_file(self.path)
        buttons = (self.viz.load_more_button, self.viz.load_all_button)
        for button in buttons:
            self.assertIn("disabled", button.state())
        self.click()
        self.end_run(FETCHED)
        # The chart is as it was, and there is more to load now.
        self.assertEqual(len(self.viz.price_data), 3)
        for button in buttons:
            self.assertNotIn("disabled", button.state())
        self.viz.load_more_button.invoke()
        self.viz.window.update()
        self.assertEqual(
            [row[0] for row in self.viz.price_data[3:]],
            [["2026", "11", "27"], ["2026", "11", "30"], ["2026", "12", "01"]])
        self.assertEqual(self.viz.price_data[-1][1:5], [155.0, 157.0, 154.0, 156.0])
        self.assertEqual(len(self.viz.canvas.find_withtag("candle_5")), 2)
        for button in buttons:
            self.assertIn("disabled", button.state())

    def test_file_that_lacks_nothing_is_left_as_it_is(self) -> None:
        self.open_file(self.path)
        self.click()
        self.end_run(FETCHED[:2])
        self.assertEqual(self.file_text(), FILE_TEXT)
        self.showerror.assert_not_called()
        self.assertIn("disabled", self.viz.load_more_button.state())

    def test_second_update_adds_only_what_is_still_missing(self) -> None:
        self.open_file(self.path)
        self.click()
        self.end_run(FETCHED)
        self.click()
        self.end_run(FETCHED + ["2026-12-02,156,158,155,157,1600"])
        self.assertEqual(
            self.file_text(), FILE_TEXT + MISSING_TEXT + "2026-12-02,156,158,155,157,1600\n")
        self.showerror.assert_not_called()

    # What goes wrong.

    def test_update_that_fails_is_told_and_writes_nothing(self) -> None:
        self.open_file(self.path)
        # The price updater's own error, and one of another kind that a run may end with.
        for error in (PriceUpdateError("Firefox could not be started: no browser"), KeyError("actor")):
            self.showerror.reset_mock()
            self.click()
            self.end_run(error=error)
            self.showerror.assert_called_once_with(
                "Unable to update prices", str(error), parent=self.viz.window)
            self.assertEqual(self.file_text(), FILE_TEXT)
            self.assertIn("disabled", self.viz.load_more_button.state())

    def test_prices_that_cannot_be_added_are_told(self) -> None:
        self.open_file(self.path)
        self.click()
        # The first day that the file lacks comes without a volume, and the file keeps one.
        self.end_run(FETCHED[:2] + ["2026-11-27,153,155,152,154,"])
        self.showerror.assert_called_once()
        title, message = self.showerror.call_args.args
        self.assertEqual(title, "Unable to update prices")
        self.assertRegex(message, "2026-11-27.*volume")
        self.assertEqual(self.file_text(), FILE_TEXT)

    def test_prices_are_not_added_to_a_file_that_was_changed_meanwhile(self) -> None:
        self.open_file(self.path)
        self.click()
        # Another program writes to the file while the prices are fetched.
        changed = FILE_TEXT + "2026-11-26,1,2,0.5,1.5,10\n"
        self.make_file(self.path.name, changed)
        self.end_run(FETCHED)
        self.showerror.assert_called_once()
        title, message = self.showerror.call_args.args
        self.assertEqual(title, "Unable to update prices")
        self.assertIn("NVDA.csv has changed", message)
        self.assertEqual(self.file_text(), changed)

    # A file that is closed or replaced during an update.

    def test_closing_the_file_ends_the_update(self) -> None:
        self.open_file(self.path)
        self.click()
        self.viz.close_data_file()
        self.viz.window.update()
        # Cancelled, which is what has the price updater close its browser.
        self.assertTrue(self.runs[0].cancelled())
        self.assertEqual(self.item(), (str(self.viz.wifi_icon), "disabled"))
        self.let_time_pass()
        self.assertEqual(self.file_text(), FILE_TEXT)
        self.showerror.assert_not_called()

    def test_opening_another_file_ends_the_update_of_the_first(self) -> None:
        other_text = FILE_TEXT.replace("NVDA", "AMZN")
        other = self.make_file("AMZN.csv", other_text)
        self.open_file(self.path)
        self.click()
        self.open_file(other)
        self.assertTrue(self.runs[0].cancelled())
        self.assertEqual(self.item(), (str(self.viz.wifi_icon), "normal"))
        self.let_time_pass()
        self.assertEqual((self.file_text(), self.file_text(other)), (FILE_TEXT, other_text))
        # The next click is for the file that is open now.
        self.click()
        self.updater.return_value.run.assert_called_with("AMZN", self.viz.window)
        self.end_run(FETCHED)
        self.assertEqual(
            (self.file_text(), self.file_text(other)), (FILE_TEXT, other_text + MISSING_TEXT))
        self.showerror.assert_not_called()


if __name__ == "__main__":
    unittest.main()
