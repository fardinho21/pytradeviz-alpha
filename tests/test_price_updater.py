from __future__ import annotations

import contextlib
import gc
import http.server
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
from concurrent.futures import CancelledError, Future
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Sequence, Tuple, Union
from unittest import mock

import price_updater
from price_updater import PriceUpdateError, PriceUpdater

# No test below starts a browser, except those of the last class. For the others subprocess.Popen
# is replaced by FakeFirefox: a debugger server on the port the module chose, answering the way
# Firefox does. The tests of the end of the program start a process that does nothing in its place.

# A history table as Yahoo shows it: newest first, Adj Close before Volume, a dividend in between.
ROWS = [
    ["Dec 3, 2026", "146.17", "152.33", "146.10", "150.57", "150.57", "264,097,100"],
    ["Dec 2, 2026", "0.25 Dividend"],
    ["Dec 2, 2026", "148.00", "149.50", "144.90", "146.00", "145.75", "185,759,600"],
    ["Nov 30, 2026", "1,274.00", "1,280.25", "1,270.00", "1,279.90", "1,279.90", "9,642,000"],
]
LINES = [
    "2026-11-30,1274,1280.25,1270,1279.9,9642000",
    "2026-12-02,148,149.5,144.9,146,185759600",
    "2026-12-03,146.17,152.33,146.1,150.57,264097100",
]
OTHER_ROWS = [["Dec 3, 2026", "229.11", "233.00", "228.01", "232.50", "232.50", "74,108,100"]]
OTHER_LINES = ["2026-12-03,229.11,233,228.01,232.5,74108100"]

Page = Dict[str, Any]


def long_rows(count: int) -> List[List[str]]:
    """One row a day back from Dec 3, 2026, each a dollar above the one after it."""
    rows = []
    for index in range(count):
        day = date(2026, 12, 3) - timedelta(days=index)
        start = 100 + index
        rows.append([
            f"{day.strftime('%b')} {day.day}, {day.year}", f"{start:.2f}", f"{start + 1.5:.2f}",
            f"{start - 1.25:.2f}", f"{start + 0.5:.2f}", f"{start + 0.5:.2f}", f"{1_000_000 + index:,}",
        ])
    return rows


def read_prices(ticker: str, updater: Union[PriceUpdater, None] = None) -> List[str]:
    """What a run comes to once it is over: the prices, or the error, which is raised here."""
    return (updater or PriceUpdater()).run(ticker).result(timeout=60)


def run_threads(wait: float = 10) -> List[str]:
    """The threads of the module's runs and of geckordp's connections that are still alive after
    at most ``wait`` seconds. The thread of a run ends a moment after its Future is done."""
    deadline = time.monotonic() + wait
    while True:
        names = [
            thread.name for thread in threading.enumerate() if thread.name.endswith(("(_work)", "(__connect)"))
        ]
        if not names or time.monotonic() >= deadline:
            return names
        time.sleep(0.01)


class FakeFirefox:
    """In place of subprocess.Popen: no browser, only its debugger server.

    ``pages`` are what the ticker's tab shows, one after the other, each time the page script
    runs in it; the last one stays. A page is ``rows`` and, when they are not the usual ones,
    ``state`` and ``url``. A ``silent`` one takes connections and never says a word.
    """

    def __init__(
        self,
        args: List[str],
        pages: Union[Sequence[Page], Callable[[str], Sequence[Page]]],
        other_tabs: Sequence[Dict[str, str]] = (),
        exit_code: Union[int, None] = None,
        script_error: str = "",
        silent: bool = False,
    ) -> None:
        self.args = args
        self.port = int(args[args.index("--start-debugger-server") + 1])
        self.profile = Path(args[args.index("-profile") + 1])
        self.url = args[-1]
        self.profile_at_start = sorted(entry.name for entry in self.profile.iterdir())
        self.prefs = (self.profile / "user.js").read_text(encoding="utf-8")
        self.pages = pages(self.url) if callable(pages) else pages
        self.other_tabs = list(other_tabs)
        self.script_error = script_error
        self.silent = silent
        self.looks = 0
        self.consoles: List[str] = []
        self.returncode = exit_code
        self._connections: List[socket.socket] = []
        if exit_code is None:
            self._listener = socket.create_server(("127.0.0.1", self.port))
            self._listener.settimeout(0.05)
            threading.Thread(target=self._serve, daemon=True).start()

    def poll(self) -> Union[int, None]:
        return self.returncode

    def wait(self, timeout: Union[float, None] = None) -> Union[int, None]:
        return self.returncode

    def terminate(self) -> None:
        if self.returncode is None:
            self.returncode = -15
            # A browser that goes away takes its connections with it.
            for connection in self._connections:
                with contextlib.suppress(OSError):
                    connection.shutdown(socket.SHUT_RDWR)

    kill = terminate

    def _serve(self) -> None:
        with self._listener:
            while self.returncode is None:
                try:
                    connection, _ = self._listener.accept()
                except socket.timeout:
                    continue
                self._connections.append(connection)
                threading.Thread(target=self._answer, args=(connection,), daemon=True).start()

    def _page(self) -> Page:
        page = self.pages[min(self.looks, len(self.pages) - 1)]
        return {"url": page.get("url", self.url + "/"), "state": page.get("state", "complete"), "rows": page["rows"]}

    def _answer(self, connection: socket.socket) -> None:
        long_strings: Dict[str, str] = {}
        with contextlib.suppress(OSError), connection, connection.makefile("rwb") as stream:

            def send(packet: Dict[str, Any]) -> None:
                text = json.dumps(packet).encode()
                stream.write(b"%d:%s" % (len(text), text))
                stream.flush()

            if not self.silent:
                send({"from": "root", "applicationType": "browser", "traits": {}})
            while True:
                size = b""
                while not size.endswith(b":"):
                    byte = stream.read(1)
                    if not byte:
                        return
                    size += byte
                request = json.loads(stream.read(int(size[:-1])))
                to, kind = request["to"], request["type"]
                if kind == "listTabs":
                    tab = {"actor": "tab", "url": self._page()["url"], "title": "Prices"}
                    send({"from": to, "tabs": self.other_tabs + [tab]})
                elif kind == "getTarget":
                    send({"from": to, "frame": {"actor": to + "/target", "consoleActor": to + "/console"}})
                elif kind == "evaluateJSAsync":
                    self.consoles.append(to)
                    result_id = f"result{len(self.consoles)}"
                    send({"from": to, "resultID": result_id})
                    event = {"from": to, "type": "evaluationResult", "resultID": result_id, "hasException": False}
                    if self.script_error:
                        event.update(result={"type": "undefined"}, hasException=True, exceptionMessage=self.script_error)
                    else:
                        text = json.dumps(self._page() if to == "tab/console" else {"url": "", "state": "complete", "rows": OTHER_ROWS})
                        self.looks += to == "tab/console"
                        if len(text) < 10000:
                            event["result"] = text
                        else:
                            # Firefox sends a long text as a reference to it, with its first 1,000 characters.
                            actor = f"longString{len(self.consoles)}"
                            long_strings[actor] = text
                            event["result"] = {"type": "longString", "actor": actor, "length": len(text), "initial": text[:1000]}
                    send(event)
                elif kind == "substring":
                    send({"from": to, "substring": long_strings[to][request["start"]:request["end"]]})
                else:
                    send({"from": to, "error": "unrecognizedPacketType"})


class CsvLinesTests(unittest.TestCase):
    def test_price_rows_become_lines_like_those_of_the_data_files(self) -> None:
        self.assertEqual(price_updater._csv_lines(ROWS), LINES)

    def test_rows_that_are_not_prices_are_left_out(self) -> None:
        rows = [
            ["Dec 2, 2026", "0.25 Dividend"],
            ["Jun 10, 2024", "10:1 Stock Splits"],
            ["Dec 4, 2026", "-", "-", "-", "-", "-", "-"],
            ["Feb 30, 2026", "1.00", "1.00", "1.00", "1.00", "1.00", "100"],
            ["3 Dec 2026", "1.00", "1.00", "1.00", "1.00", "1.00", "100"],
            ["Dec 3, 2026", "1.00", "n/a", "1.00", "1.00", "1.00", "100"],
            ["Dec 3, 2026", "1.00", "-1.00", "1.00", "1.00", "1.00", "100"],
        ]
        self.assertEqual(price_updater._csv_lines(rows), [])

    def test_a_missing_volume_is_left_empty(self) -> None:
        rows = [["Dec 3, 2026", "1.0850", "1.0900", "1.0800", "1.0875", "1.0875", "-"]]
        self.assertEqual(price_updater._csv_lines(rows), ["2026-12-03,1.085,1.09,1.08,1.0875,"])

    def test_only_zeros_after_the_point_are_dropped(self) -> None:
        rows = [["Jan 5, 2026", "100", "1,200.00", "90", "100.0", "100.0", "0"]]
        self.assertEqual(price_updater._csv_lines(rows), ["2026-01-05,100,1200,90,100,0"])


class SamePageTests(unittest.TestCase):
    WANTED = "https://finance.yahoo.com/quote/%5EGSPC/history"

    def test_the_page_asked_for_is_known_by_its_address(self) -> None:
        for url in (
            "https://finance.yahoo.com/quote/%5EGSPC/history",
            "https://finance.yahoo.com/quote/%5EGSPC/history/",
            "https://finance.yahoo.com/quote/^GSPC/history/?guccounter=1",
            "https://Finance.Yahoo.com/quote/%5Egspc/history/",
        ):
            with self.subTest(url=url):
                self.assertTrue(price_updater._same_page(url, self.WANTED))

    def test_other_pages_are_not_taken_for_it(self) -> None:
        for url in (
            "",
            "about:blank",
            "https://finance.yahoo.com/quote/%5EGSPC/",
            "https://finance.yahoo.com/quote/NVDA/history/",
            "https://finance.yahoo.com/lookup?s=%5EGSPC",
            "https://consent.yahoo.com/quote/%5EGSPC/history",
            "http://finance.yahoo.com/quote/%5EGSPC/history",
        ):
            with self.subTest(url=url):
                self.assertFalse(price_updater._same_page(url, self.WANTED))


class RunTests(unittest.TestCase):
    def setUp(self) -> None:
        # The module puts the browser's profile under ~/snap/firefox/common when that folder
        # exists. A home of the test's own keeps the real one out of it.
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.snap = Path(home.name) / "snap" / "firefox" / "common"
        self.snap.mkdir(parents=True)
        patcher = mock.patch.dict(os.environ, {"HOME": home.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.started: List[FakeFirefox] = []

    def firefox(self, pages: Union[Sequence[Page], Callable[[str], Sequence[Page]]], **options: Any) -> None:
        """From here on the module starts a FakeFirefox showing these pages."""

        def popen(args: List[str]) -> FakeFirefox:
            self.started.append(FakeFirefox(args, pages, **options))
            self.addCleanup(self.started[-1].terminate)
            return self.started[-1]

        patcher = mock.patch.object(price_updater.subprocess, "Popen", popen)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        # A run that a failed test left going is ended here. Then what a run left open, as
        # geckordp alone leaves its socket and its event loop, shows when it is collected.
        price_updater._close_runs()
        self.assertEqual(run_threads(), [], "a thread was left running")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            gc.collect()
        self.assertEqual([str(warning.message) for warning in caught if warning.category is ResourceWarning], [])

    def wait_until(self, condition: Callable[[], Any], seconds: float = 10) -> None:
        deadline = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), deadline, "waited too long")
            time.sleep(0.01)

    def assert_nothing_is_left(self) -> None:
        self.assertEqual(run_threads(), [], "a thread was left running")
        for firefox in self.started:
            self.assertIsNotNone(firefox.poll(), "a browser was left running")
        self.assertEqual(os.listdir(self.snap), [], "a profile was left behind")
        self.assertEqual(price_updater._Browser._open, set())
        self.assertEqual(price_updater._runs, {})

    def test_run_returns_the_prices_as_csv_lines(self) -> None:
        self.firefox([{"rows": ROWS}])
        self.assertEqual(read_prices("NVDA"), LINES)

    def test_run_returns_before_the_prices_are_read(self) -> None:
        self.firefox([{"rows": ROWS}])
        start_firefox = price_updater.subprocess.Popen
        go_on = threading.Event()
        threads: List[threading.Thread] = []

        def held_back(args: List[str]) -> FakeFirefox:
            threads.append(threading.current_thread())
            go_on.wait(30)
            return start_firefox(args)

        with mock.patch.object(price_updater.subprocess, "Popen", held_back):
            future = PriceUpdater().run("NVDA")
            # run() is back, and the browser has yet to start: on another thread than this one.
            self.assertIsInstance(future, Future)
            self.wait_until(lambda: threads)
            self.assertIsNot(threads[0], threading.current_thread())
            self.assertFalse(future.done())
            self.assertEqual(self.started, [])
            go_on.set()
            self.assertEqual(future.result(timeout=60), LINES)
        self.assert_nothing_is_left()

    def test_the_future_is_done_once_the_browser_is_closed(self) -> None:
        self.firefox([{"rows": ROWS}])
        seen: List[Any] = []
        looked = threading.Event()

        def look(_future: Future) -> None:
            seen.extend([self.started[0].poll(), os.listdir(self.snap), set(price_updater._Browser._open)])
            seen.append(dict(price_updater._runs))
            looked.set()

        future = PriceUpdater().run("NVDA")
        future.add_done_callback(look)
        self.assertEqual(future.result(timeout=60), LINES)
        self.assertTrue(looked.wait(10))
        self.assertEqual(seen, [-15, [], set(), {}])

    def test_two_runs_at_once_each_read_their_own_ticker(self) -> None:
        tables = {"NVDA": ROWS, "AMZN": OTHER_ROWS}
        self.firefox(lambda url: [{"rows": tables[url.split("/")[-2]]}])
        updater = PriceUpdater()
        first, second = updater.run("NVDA"), updater.run("AMZN")
        self.assertEqual(second.result(timeout=60), OTHER_LINES)
        self.assertEqual(first.result(timeout=60), LINES)
        self.assertEqual(len(self.started), 2)
        self.assertNotEqual(self.started[0].port, self.started[1].port)
        self.assert_nothing_is_left()

    def test_a_cancelled_run_closes_its_browser(self) -> None:
        # A page that never shows a table keeps the run going.
        self.firefox([{"rows": []}])
        with self.assertNoLogs("geckordp", level="ERROR"):
            future = PriceUpdater().run("NVDA")
            self.wait_until(lambda: self.started and self.started[0].looks > 1)
            cancelled = time.monotonic()
            self.assertTrue(future.cancel())
            # The Future is done at once. Its thread closes the browser a moment later.
            self.assertTrue(future.cancelled())
            with self.assertRaises(CancelledError):
                future.result(timeout=0)
            self.assert_nothing_is_left()
            self.assertLess(time.monotonic() - cancelled, 5)

    def test_a_run_cancelled_as_soon_as_it_starts_leaves_nothing(self) -> None:
        self.firefox([{"rows": ROWS}])
        future = PriceUpdater().run("NVDA")
        self.assertTrue(future.cancel())
        self.assert_nothing_is_left()

    @unittest.skipUnless(os.path.isdir("/proc/self/fd"), "the open files of a process are listed there on Linux")
    def test_a_run_leaves_no_file_open(self) -> None:
        def open_files() -> int:
            # The stand-in for Firefox closes its own sockets a moment after it is told to end.
            self.wait_until(
                lambda: not [
                    thread for thread in threading.enumerate() if thread.name.endswith(("(_serve)", "(_answer)"))
                ]
            )
            return len(os.listdir("/proc/self/fd"))

        self.firefox([{"rows": ROWS}])
        gc.collect()
        before = open_files()
        read_prices("NVDA")
        self.assert_nothing_is_left()
        # Without a word to the garbage collector, which closes what geckordp alone leaves open.
        self.assertEqual(open_files(), before)

    def test_a_long_table_is_read_in_full(self) -> None:
        self.firefox([{"rows": long_rows(250)}])
        lines = read_prices("NVDA")
        self.assertEqual(len(lines), 250)
        self.assertEqual(lines[0], "2026-03-29,349,350.5,347.75,349.5,1000249")
        self.assertEqual(lines[-1], "2026-12-03,100,101.5,98.75,100.5,1000000")

    def test_the_browser_is_headless_on_a_new_profile_of_its_own(self) -> None:
        self.firefox([{"rows": ROWS}])
        read_prices("NVDA")
        firefox = self.started[0]
        self.assertEqual(firefox.url, "https://finance.yahoo.com/quote/NVDA/history")
        self.assertIn("-headless", firefox.args)
        self.assertIn("-no-remote", firefox.args)
        self.assertEqual(firefox.profile.parent, self.snap)
        self.assertEqual(firefox.profile_at_start, ["user.js"])
        self.assertIn('user_pref("devtools.debugger.remote-enabled", true);', firefox.prefs)
        self.assertIn('user_pref("devtools.chrome.enabled", true);', firefox.prefs)
        self.assertIn('user_pref("devtools.debugger.prompt-connection", false);', firefox.prefs)

    def test_without_the_snap_folder_the_profile_is_a_temporary_folder(self) -> None:
        self.snap.rmdir()
        self.firefox([{"rows": ROWS}])
        read_prices("NVDA")
        self.assertEqual(self.started[0].profile.parent, Path(tempfile.gettempdir()))
        self.assertFalse(self.started[0].profile.exists())

    def test_the_browser_is_closed_and_its_profile_deleted(self) -> None:
        self.firefox([{"rows": ROWS}])
        # geckordp logs an error when the browser goes before the connection to it is closed.
        with self.assertNoLogs("geckordp", level="ERROR"):
            read_prices("NVDA")
            self.assert_nothing_is_left()

    def test_each_run_reads_its_own_ticker(self) -> None:
        tables = {"NVDA": ROWS, "AMZN": OTHER_ROWS}
        self.firefox(lambda url: [{"rows": tables[url.split("/")[-2]]}])
        updater = PriceUpdater()
        self.assertEqual(read_prices("NVDA", updater), LINES)
        self.assertEqual(read_prices("AMZN", updater), OTHER_LINES)
        self.assertEqual(len(self.started), 2)
        self.assertNotEqual(self.started[0].profile, self.started[1].profile)
        self.assert_nothing_is_left()

    def test_the_table_is_read_when_it_is_all_there(self) -> None:
        rows = long_rows(40)
        self.firefox([
            {"rows": rows[:10], "state": "loading"},
            {"rows": rows[:10], "state": "loading"},
            {"rows": rows[:25], "state": "interactive"},
            {"rows": rows, "state": "interactive"},
        ])
        self.assertEqual(len(read_prices("NVDA")), 40)

    def test_the_tab_of_the_ticker_is_the_one_read(self) -> None:
        other = {"actor": "other", "url": "https://finance.yahoo.com/", "title": "Yahoo Finance"}
        self.firefox([{"rows": ROWS}], other_tabs=[other])
        self.assertEqual(read_prices("NVDA"), LINES)
        self.assertEqual(set(self.started[0].consoles), {"tab/console"})

    def test_the_ticker_is_quoted_in_the_address(self) -> None:
        self.firefox([{"rows": ROWS}])
        for ticker, quoted in (("^GSPC", "%5EGSPC"), ("NVDA/USD", "NVDA%2FUSD")):
            with self.subTest(ticker=ticker):
                self.assertEqual(read_prices(ticker), LINES)
                self.assertEqual(self.started[-1].url, f"https://finance.yahoo.com/quote/{quoted}/history")

    def test_no_ticker_shows_a_message_and_starts_nothing(self) -> None:
        self.firefox([{"rows": ROWS}])
        window = object()
        with mock.patch.object(price_updater.messagebox, "showerror") as showerror:
            self.assertIsNone(PriceUpdater().run("", window))
        showerror.assert_called_once_with("Unable to update prices", "No ticker is loaded.", parent=window)
        self.assertEqual(self.started, [])

    def test_a_page_without_a_table_is_reported_after_the_timeout(self) -> None:
        self.firefox([{"rows": [], "url": "https://finance.yahoo.com/lookup?s=NOPE"}])
        updater = PriceUpdater()
        updater._timeout = 1.5
        with self.assertRaises(PriceUpdateError) as raised:
            read_prices("NOPE", updater)
        self.assertIn("https://finance.yahoo.com/quote/NOPE/history within 1.5 seconds", str(raised.exception))
        self.assertIn("https://finance.yahoo.com/lookup?s=NOPE", str(raised.exception))
        self.assert_nothing_is_left()

    def test_a_page_firefox_cannot_load_is_reported_at_once(self) -> None:
        # The addresses of Firefox's own error pages: no such server, and a certificate it does not trust.
        url = "https%3A//finance.yahoo.com/quote/NVDA/history"
        sentence = "We%20can%E2%80%99t%20connect%20to%20the%20server%20at%20finance.yahoo.com."
        for address, reason in (
            (
                f"about:neterror?e=dnsNotFound&u={url}&c=UTF-8&captivePortalState=unknown&d={sentence}&a=",
                "dnsNotFound. We can’t connect to the server at finance.yahoo.com.",
            ),
            (f"about:certerror?e=nssBadCert&u={url}&c=UTF-8&d=%20&a=", "nssBadCert."),
        ):
            with self.subTest(address=address):
                self.firefox([{"rows": [], "url": address}])
                started = time.monotonic()
                with self.assertRaises(PriceUpdateError) as raised:
                    read_prices("NVDA")
                self.assertLess(time.monotonic() - started, 5)
                self.assertEqual(
                    str(raised.exception),
                    f"Firefox could not load https://finance.yahoo.com/quote/NVDA/history: {reason}",
                )
                self.assert_nothing_is_left()

    def test_a_table_without_prices_is_reported(self) -> None:
        self.firefox([{"rows": [["Dec 2, 2026", "0.25 Dividend"]]}])
        with self.assertRaisesRegex(PriceUpdateError, "holds no prices"):
            read_prices("NVDA")
        self.assert_nothing_is_left()

    def test_a_failing_page_script_is_reported(self) -> None:
        self.firefox([{"rows": ROWS}], script_error="ReferenceError: nope is not defined")
        with self.assertRaisesRegex(PriceUpdateError, "ReferenceError: nope is not defined"):
            read_prices("NVDA")
        self.assert_nothing_is_left()

    def test_a_browser_that_closes_at_once_is_reported_at_once(self) -> None:
        self.firefox([{"rows": ROWS}], exit_code=1)
        started = time.monotonic()
        with self.assertRaisesRegex(PriceUpdateError, "Firefox closed"):
            read_prices("NVDA")
        self.assertLess(time.monotonic() - started, 5)
        self.assert_nothing_is_left()

    def test_a_browser_that_does_not_answer_is_reported(self) -> None:
        self.firefox([{"rows": ROWS}], silent=True)
        updater = PriceUpdater()
        updater._timeout = 1.5
        with self.assertRaisesRegex(PriceUpdateError, "debugger did not answer"):
            read_prices("NVDA", updater)
        self.assert_nothing_is_left()

    def test_a_firefox_that_cannot_be_started_is_reported(self) -> None:
        missing = FileNotFoundError(2, "No such file or directory", "firefox")
        with mock.patch.object(price_updater.subprocess, "Popen", side_effect=missing):
            with self.assertRaisesRegex(PriceUpdateError, "Firefox could not be started"):
                read_prices("NVDA")
        self.assert_nothing_is_left()

    def test_a_browser_still_open_when_the_program_ends_is_closed(self) -> None:
        self.firefox([{"rows": ROWS}])
        price_updater._Browser().start("https://finance.yahoo.com/quote/NVDA/history")
        self.assertIsNone(self.started[0].poll())
        price_updater._close_runs()
        self.assert_nothing_is_left()

    def test_the_end_of_the_program_ends_a_run_and_closes_its_browser(self) -> None:
        self.firefox([{"rows": []}])
        future = PriceUpdater().run("NVDA")
        self.wait_until(lambda: self.started and self.started[0].looks > 1)
        with self.assertNoLogs("geckordp", level="ERROR"):
            price_updater._close_runs()
        # All of it is over when the hook returns: nothing is waited for here.
        self.assertTrue(future.cancelled())
        self.assertEqual(run_threads(wait=0), [])
        self.assert_nothing_is_left()

    def test_the_end_of_the_program_closes_the_browser_of_a_run_that_cannot_be_ended(self) -> None:
        # geckordp waits for a browser's first word for as long as the run has left, and nothing
        # reaches the run's thread there.
        self.firefox([{"rows": ROWS}], silent=True)
        updater = PriceUpdater()
        updater._timeout = 3
        future = updater.run("NVDA")
        self.wait_until(lambda: any(name.endswith("(__connect)") for name in run_threads(wait=0)))
        # geckordp logs an error when the browser is closed under it, as it is here.
        with mock.patch.object(logging.getLogger("geckordp"), "disabled", True):
            ended = time.monotonic()
            price_updater._close_runs(0.3)
            self.assertLess(time.monotonic() - ended, 2)
            self.assertTrue(future.cancelled())
            self.assertIsNotNone(self.started[0].poll(), "the browser was left running")
            self.assertEqual(os.listdir(self.snap), [], "the profile was left behind")
            # The thread is still there. It ends when geckordp's wait is over.
            self.assertTrue(any(name.endswith("(_work)") for name in run_threads(wait=0)))
            self.assert_nothing_is_left()


class ImportTests(unittest.TestCase):
    def test_importing_the_module_starts_and_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            # The packages of the user's own site-packages folder are found through HOME.
            environment = dict(os.environ, HOME=home, PYTHONPATH=os.pathsep.join(sys.path))
            code = "import threading, price_updater; assert threading.active_count() == 1"
            done = subprocess.run(
                [sys.executable, "-B", "-c", code], env=environment, capture_output=True, text=True, timeout=60
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(done.stdout + done.stderr, "")
            self.assertEqual(os.listdir(home), [])


# What the tests of the end of the program run, as a program of its own with a run going on. In
# place of Firefox it starts a process that does nothing: one that never opens the debugger port,
# so that the run keeps waiting for it, or one that opens it and never says a word, which leaves
# the run inside geckordp, where nothing reaches it.
PROGRAM = r"""
import atexit, signal, subprocess, sys, threading, time

def report():
    threads = sorted(thread.name.split()[-1] for thread in threading.enumerate() if thread.daemon)
    print("left:", threads, len(price_updater._Browser._open), flush=True)

# Registered before the module's own hook, and so run after it.
atexit.register(report)
import price_updater

browser, then = sys.argv[1:]
waiting = "import time\ntime.sleep(600)\n"
silent = (
    "import socket, sys\nserver = socket.create_server(('127.0.0.1', int(sys.argv[1])))\n"
    "held = []\nwhile True:\n    held.append(server.accept())\n"
)
popen = subprocess.Popen
started = []

def stand_in(args):
    port = args[args.index("--start-debugger-server") + 1]
    started.append(popen([sys.executable, "-c", silent if browser == "silent" else waiting, port]))
    return started[-1]

subprocess.Popen = stand_in
# Ctrl+C is turned off in a program that was started in the background, as the tests may be.
signal.signal(signal.SIGINT, signal.default_int_handler)
price_updater.PriceUpdater().run("NVDA")
while not started or browser == "silent" and "(__connect)" not in str(threading.enumerate()):
    time.sleep(0.01)
time.sleep(0.2)
print("browser:", started[0].pid, flush=True)
if then == "wait":
    time.sleep(600)
"""


def end_process(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)


@unittest.skipIf(sys.platform == "win32", "sends signals and looks for processes the POSIX way")
class EndOfProgramTests(unittest.TestCase):
    def end_of_program(self, browser: str, then: str, interrupts: int = 0) -> Tuple[int, str, str]:
        """The exit code and the output of PROGRAM, after a look that its stand-in for Firefox
        is gone and the profile deleted. ``interrupts`` are Ctrl+C a second apart."""
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        snap = Path(home.name) / "snap" / "firefox" / "common"
        snap.mkdir(parents=True)
        # The packages of the user's own site-packages folder are found through HOME.
        environment = dict(os.environ, HOME=home.name, PYTHONPATH=os.pathsep.join(sys.path))
        with subprocess.Popen(
            [sys.executable, "-B", "-c", PROGRAM, browser, then],
            env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as program:
            watchdog = threading.Timer(60, program.kill)
            watchdog.start()
            self.addCleanup(watchdog.cancel)
            line = program.stdout.readline()
            if not line.startswith("browser: "):
                self.fail(f"the program did not start its run: {line!r} {program.stderr.read()}")
            pid = int(line.split()[1])
            self.addCleanup(end_process, pid)
            for index in range(interrupts):
                time.sleep(1 if index else 0)
                program.send_signal(signal.SIGINT)
            output, errors = program.communicate()
        with self.assertRaises(ProcessLookupError, msg="the browser was left running"):
            os.kill(pid, 0)
        self.assertEqual(os.listdir(snap), [], "the profile was left behind")
        return program.returncode, output, errors

    def test_a_program_that_ends_during_a_run_closes_the_browser(self) -> None:
        self.assertEqual(self.end_of_program("waiting", "end"), (0, "left: [] 0\n", ""))

    def test_ctrl_c_during_a_run_closes_the_browser(self) -> None:
        code, output, errors = self.end_of_program("waiting", "wait", interrupts=1)
        self.assertEqual((code, output), (-signal.SIGINT, "left: [] 0\n"))
        self.assertTrue(errors.endswith("KeyboardInterrupt\n"), errors)

    def test_a_program_that_ends_closes_the_browser_of_a_run_that_cannot_be_ended(self) -> None:
        started = time.monotonic()
        code, output, _ = self.end_of_program("silent", "end")
        # The run's thread is given five seconds, not the thirty that geckordp waits there.
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(code, 0)
        self.assertRegex(output, r"^left: \[.*'\(_work\)'\] 0\n$")

    def test_a_second_ctrl_c_still_closes_the_browser(self) -> None:
        # It comes while the first one is being seen to, the run's thread being waited for.
        code, output, errors = self.end_of_program("silent", "wait", interrupts=2)
        self.assertEqual(code, -signal.SIGINT)
        self.assertRegex(output, r"^left: \[.*\] 0\n$")
        self.assertIn("KeyboardInterrupt", errors)


@unittest.skipUnless(
    os.environ.get("PRICE_UPDATER_FIREFOX"), "starts a real Firefox; set PRICE_UPDATER_FIREFOX=1 to run it"
)
class RealFirefoxTests(unittest.TestCase):
    def serve(self, body: str) -> PriceUpdater:
        """A PriceUpdater for which NVDA's history page is this one, served from this machine."""
        html = (
            "<!doctype html><html><head><meta charset='utf-8'><title>NVDA history</title></head>"
            f"<body>{body}</body></html>\n"
        ).encode()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                found = self.path == "/NVDA.html"
                self.send_response(200 if found else 404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html) if found else 0))
                self.end_headers()
                if found:
                    self.wfile.write(html)

            def log_message(self, *args: Any) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        self.started: List[subprocess.Popen] = []
        popen = subprocess.Popen

        def recording_popen(args: List[str]) -> subprocess.Popen:
            self.started.append(popen(args))
            self.addCleanup(self.started[-1].kill)
            return self.started[-1]

        patcher = mock.patch.object(price_updater.subprocess, "Popen", recording_popen)
        patcher.start()
        self.addCleanup(patcher.stop)
        updater = PriceUpdater()
        updater._base_url = f"http://127.0.0.1:{server.server_port}/TICKER.html"
        return updater

    def assert_nothing_is_left(self) -> None:
        self.assertEqual(run_threads(wait=30), [], "a thread was left running")
        self.assertEqual(len(self.started), 1)
        self.assertIsNotNone(self.started[0].poll(), "the browser was left running")
        profile = self.started[0].args[self.started[0].args.index("-profile") + 1]
        self.assertFalse(os.path.exists(profile), "the profile was left behind")

    def test_a_served_table_is_read_and_nothing_is_left_behind(self) -> None:
        rows = long_rows(250)
        rows.insert(3, ["Nov 30, 2026", "0.25 Dividend"])
        body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>\n" for row in rows)
        updater = self.serve(
            "<table><thead><tr><th>Date</th><th>Open</th><th>High</th><th>Low</th><th>Close</th><th>Adj Close</th>"
            f"<th>Volume</th></tr></thead><tbody>\n{body}</tbody></table>"
        )
        lines = updater.run("NVDA").result(timeout=120)

        self.assertEqual(len(lines), 250)
        self.assertEqual(lines[0], "2026-03-29,349,350.5,347.75,349.5,1000249")
        self.assertEqual(lines[-1], "2026-12-03,100,101.5,98.75,100.5,1000000")
        self.assert_nothing_is_left()

    def test_a_cancelled_run_closes_the_browser_and_leaves_nothing_behind(self) -> None:
        updater = self.serve("<p>No table here.</p>")
        future = updater.run("NVDA")
        # Once geckordp's thread is there, the browser is up and its page is asked for the table.
        waited = time.monotonic() + 60
        while not any(name.endswith("(__connect)") for name in run_threads(wait=0)):
            self.assertLess(time.monotonic(), waited, "the browser did not open its debugger port")
            time.sleep(0.05)
        time.sleep(1)
        self.assertTrue(future.cancel())
        self.assert_nothing_is_left()


if __name__ == "__main__":
    unittest.main()
