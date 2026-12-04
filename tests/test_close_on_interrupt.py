from __future__ import annotations

import contextlib
import io
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from tkinter import ttk
from typing import Any, Callable, Dict, List, Set, Tuple

from pytradeviz import END_SIGNALS, PyTradeViz
from test_price_updater import end_process

ROOT = Path(__file__).resolve().parents[1]
# The signals that close the window, of which Windows lacks one.
SIGNALS = [getattr(signal, name) for name in END_SIGNALS if hasattr(signal, name)]


def handlers() -> Dict[int, Any]:
    """What each of the signals does at the moment."""
    return {number: signal.getsignal(number) for number in SIGNALS}


@unittest.skipUnless(
    os.environ.get("DISPLAY") or sys.platform in ("win32", "darwin"),
    "A graphical display is required for Tk integration tests",
)
class CloseOnInterruptTests(unittest.TestCase):
    def setUp(self) -> None:
        # Whatever a test does with the signals, the next one finds them as they were.
        for number, handler in handlers().items():
            self.addCleanup(signal.signal, number, handler)
        # The signals as they are in a program started from a terminal. In one started in the
        # background, as the tests may be, Ctrl+C is turned off.
        for number in SIGNALS:
            signal.signal(
                number, signal.default_int_handler if number == signal.SIGINT else signal.SIG_DFL)
        with contextlib.redirect_stdout(io.StringIO()):
            self.viz = PyTradeViz(tk, ttk, {"price_data": []})
        self.addCleanup(self.destroy_window)
        self.closed = False
        self.viz.window.bind("<Destroy>", self.note_closed, add="+")
        self.viz.window.update()

    def destroy_window(self) -> None:
        with contextlib.suppress(tk.TclError):
            self.viz.window.destroy()

    def note_closed(self, event: Any) -> None:
        if event.widget is self.viz.window:
            self.closed = True

    def run_events(self, seconds: float) -> bool:
        """Let the window handle what happens for this long, or until it is closed. Returns
        whether it is closed."""
        deadline = time.monotonic() + seconds
        while not self.closed and time.monotonic() < deadline:
            self.viz.window.update()
            time.sleep(0.01)
        return self.closed

    def pending(self) -> Set[str]:
        """The calls that the window is still to make at a later time."""
        return set(self.viz.window.tk.splitlist(self.viz.window.tk.call("after", "info")))

    def assert_signal_closes_the_window(self, number: int) -> None:
        before = handlers()
        self.viz.close_on_interrupt()
        # The signal is sent only once the program is seen to take note of it. Sent before that,
        # it would end the tests.
        self.assertNotEqual(signal.getsignal(number), before[number])
        signal.raise_signal(number)
        self.assertTrue(self.run_events(5), "the window is still open")
        # With the window closed, the signals do again what they did before.
        self.assertEqual(handlers(), before)

    def test_ctrl_c_closes_the_window(self) -> None:
        self.assert_signal_closes_the_window(signal.SIGINT)

    def test_a_kill_closes_the_window(self) -> None:
        self.assert_signal_closes_the_window(signal.SIGTERM)

    @unittest.skipUnless(hasattr(signal, "SIGHUP"), "Windows has no SIGHUP")
    def test_the_terminal_being_closed_closes_the_window(self) -> None:
        self.assert_signal_closes_the_window(signal.SIGHUP)

    def test_a_signal_that_arrives_while_tk_calls_the_program_closes_the_window(self) -> None:
        # A KeyboardInterrupt raised there is reported, and the program goes on.
        reported: List[Any] = []
        self.viz.window.report_callback_exception = lambda *error: reported.append(error)
        self.viz.close_on_interrupt()
        self.assertIsNot(signal.getsignal(signal.SIGINT), signal.default_int_handler)
        self.viz.window.after(0, lambda: signal.raise_signal(signal.SIGINT))
        self.assertTrue(self.run_events(5), "the window is still open")
        self.assertEqual(reported, [])

    def test_the_window_stays_open_while_no_signal_arrives(self) -> None:
        self.viz.close_on_interrupt()
        self.assertFalse(self.run_events(1))
        self.assertTrue(self.viz.window.winfo_exists())

    def test_closing_the_window_gives_the_signals_back_and_stops_the_look_for_them(self) -> None:
        before = handlers()
        calls = self.pending()
        self.viz.close_on_interrupt()
        self.assertTrue(all(handlers()[number] != before[number] for number in SIGNALS))
        # The next look for a signal is the one call that was added.
        (look,) = self.pending() - calls
        left: List[Set[str]] = []
        self.viz.window.bind(
            "<Destroy>",
            lambda event: left.append(self.pending()) if event.widget is self.viz.window else None,
            add="+")
        # As the Exit item of the File menu closes it.
        self.viz.window.destroy()
        self.assertEqual(handlers(), before)
        self.assertNotIn(look, left[0])

    def test_the_end_of_a_part_of_the_window_changes_nothing(self) -> None:
        self.viz.close_on_interrupt()
        noted = handlers()
        calls = self.pending()
        # What is inside the main window reports its end to the window too.
        tk.Button(self.viz.window).destroy()
        self.assertEqual(handlers(), noted)
        self.assertEqual(self.pending(), calls)
        signal.raise_signal(signal.SIGINT)
        self.assertTrue(self.run_events(5), "the window is still open")

    def test_a_signal_that_the_program_was_started_to_ignore_stays_ignored(self) -> None:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        self.viz.close_on_interrupt()
        self.assertEqual(signal.getsignal(signal.SIGINT), signal.SIG_IGN)
        signal.raise_signal(signal.SIGINT)
        self.assertFalse(self.run_events(1))
        # The others still close the window, and leave this one ignored. A kill that the program
        # did not take note of would end the tests.
        self.assertNotEqual(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
        signal.raise_signal(signal.SIGTERM)
        self.assertTrue(self.run_events(5), "the window is still open")
        self.assertEqual(signal.getsignal(signal.SIGINT), signal.SIG_IGN)


# main.py as a program of its own, which says when its window is shown and when the window is
# closed. With "run" after the path of main.py, a run of the price updater is going on by then,
# for which a process that does nothing takes the place of Firefox.
PROGRAM = r"""
import atexit, os, runpy, signal, subprocess, sys, threading, tkinter

def report():
    threads = sorted(thread.name.split()[-1] for thread in threading.enumerate() if thread.daemon)
    print("left:", threads, len(price_updater._Browser._open), flush=True)

# Registered before the price updater's own hook, and so run after it.
atexit.register(report)
import price_updater

popen = subprocess.Popen
mainloop = tkinter.Misc.mainloop

def stand_in(args):
    # It is given nothing of the program to write to: left running, it would otherwise keep the
    # tests waiting for the end of what the program writes.
    browser = popen(
        [sys.executable, "-c", "import time\ntime.sleep(600)\n"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print("browser:", browser.pid, flush=True)
    return browser

def announced(window, n=0):
    # A name that no other window has: the tests have the window manager close the window by it.
    window.title(f"PyTradeViz test {os.getpid()}")
    window.wait_visibility()
    print("ready", flush=True)
    mainloop(window, n)
    print("closed", flush=True)

tkinter.Misc.mainloop = announced
# The signals as they are in a program started from a terminal. In one started in the background,
# as the tests may be, Ctrl+C is turned off.
signal.signal(signal.SIGINT, signal.default_int_handler)
for name in ("SIGTERM", "SIGHUP"):
    signal.signal(getattr(signal, name), signal.SIG_DFL)
if sys.argv[2:] == ["run"]:
    subprocess.Popen = stand_in
    price_updater.PriceUpdater().run("NVDA")
runpy.run_path(sys.argv[1], run_name="__main__")
"""


@unittest.skipIf(sys.platform == "win32", "sends signals and looks for processes the POSIX way")
@unittest.skipUnless(
    os.environ.get("DISPLAY") or sys.platform == "darwin",
    "A graphical display is required for Tk integration tests",
)
class MainProgramTests(unittest.TestCase):
    def end_of_program(self, end: Callable[[Any], Any], run: bool = False) -> Tuple[int, str, str]:
        """The exit code of main.py and what it wrote from the moment its window was shown, after
        ``end`` was done to it and a look that a run has left nothing. With ``run``, a run of the
        price updater is going on when ``end`` is done."""
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        snap = Path(home.name) / "snap" / "firefox" / "common"
        snap.mkdir(parents=True)
        # The packages of the user's own site-packages folder are found through HOME.
        environment = dict(os.environ, HOME=home.name, PYTHONPATH=os.pathsep.join(sys.path))
        with subprocess.Popen(
            [sys.executable, "-B", "-c", PROGRAM, str(ROOT / "main.py"), *(["run"] if run else [])],
            cwd=ROOT, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as program:
            watchdog = threading.Timer(60, program.kill)
            watchdog.start()
            self.addCleanup(watchdog.cancel)
            pid = None
            for line in program.stdout:
                if line.startswith("browser: "):
                    pid = int(line.split()[1])
                    self.addCleanup(end_process, pid)
                if line == "ready\n":
                    break
            else:
                self.fail(f"the window was not shown: {program.stderr.read()}")
            # The window has nothing to handle by now. Tk on its own would not look at a signal
            # before something happens in the window.
            time.sleep(0.5)
            if run:
                self.assertIsNotNone(pid, "the run did not start its browser")
                # The run is still going: its browser has not been closed.
                os.kill(pid, 0)
            end(program)
            output, errors = program.communicate()
        if run:
            with self.assertRaises(ProcessLookupError, msg="the browser was left running"):
                os.kill(pid, 0)
        self.assertEqual(os.listdir(snap), [], "the profile was left behind")
        return program.returncode, output, errors

    def press_close_button(self, program: Any) -> None:
        # The window manager is asked to close the window, as it is by the window's close button.
        done = subprocess.run(
            ["wmctrl", "-F", "-c", f"PyTradeViz test {program.pid}"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))

    def test_ctrl_c_closes_the_program(self) -> None:
        ended = self.end_of_program(lambda program: program.send_signal(signal.SIGINT))
        self.assertEqual(ended, (0, "closed\nleft: [] 0\n", ""))

    def test_ctrl_c_during_a_run_closes_the_browser(self) -> None:
        ended = self.end_of_program(lambda program: program.send_signal(signal.SIGINT), run=True)
        self.assertEqual(ended, (0, "closed\nleft: [] 0\n", ""))

    def test_a_kill_during_a_run_closes_the_browser(self) -> None:
        ended = self.end_of_program(lambda program: program.send_signal(signal.SIGTERM), run=True)
        self.assertEqual(ended, (0, "closed\nleft: [] 0\n", ""))

    def test_the_terminal_being_closed_during_a_run_closes_the_browser(self) -> None:
        ended = self.end_of_program(lambda program: program.send_signal(signal.SIGHUP), run=True)
        self.assertEqual(ended, (0, "closed\nleft: [] 0\n", ""))

    @unittest.skipUnless(shutil.which("wmctrl"), "wmctrl is what asks the window manager to close a window")
    def test_the_close_button_of_the_window_during_a_run_closes_the_browser(self) -> None:
        ended = self.end_of_program(self.press_close_button, run=True)
        self.assertEqual(ended, (0, "closed\nleft: [] 0\n", ""))


if __name__ == "__main__":
    unittest.main()
