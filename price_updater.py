""" Reads a ticker's daily prices from its Yahoo history page with a headless Firefox.
"""
import asyncio
import atexit
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from concurrent.futures import Future, InvalidStateError
from datetime import date
from pathlib import Path
from tkinter import messagebox
from typing import Any, List, Optional
from urllib.parse import parse_qs, quote, unquote, urlsplit
from geckordp.actors.events import Events
from geckordp.actors.root import RootActor
from geckordp.actors.string import StringActor
from geckordp.actors.web_console import WebConsoleActor
from geckordp.firefox import Firefox
from geckordp.rdp_client import RDPClient
from geckordp.actors.descriptors.tab import TabActor


class PriceUpdateError(RuntimeError):
    pass


class _Browser():
    # A headless Firefox with a profile of its own: new and empty, deleted when the browser closes.
    _prefs = """
    user_pref("devtools.debugger.remote-enabled", true);
    user_pref("devtools.chrome.enabled", true);
    user_pref("devtools.debugger.prompt-connection", false);
    user_pref("browser.aboutwelcome.enabled", false);
    user_pref("browser.shell.checkDefaultBrowser", false);
    user_pref("datareporting.policy.dataSubmissionEnabled", false);
    user_pref("browser.startup.homepage_override.mstone", "ignore");
    user_pref("startup.homepage_welcome_url", "about:blank");
    user_pref("startup.homepage_welcome_url.additional", "");
    """
    _open = set()

    def __init__(self):
        self.process = None
        self.profile = None
        self.port = None
        # The end of the program closes a browser from another thread than the one of its run.
        self._lock = threading.Lock()

    def start(self, url:str):
        with self._lock:
            try:
                # A free port for the debugger server.
                with socket.socket() as s:
                    s.bind(("127.0.0.1", 0))
                    self.port = s.getsockname()[1]
                # The Firefox snap cannot read /tmp, so there the profile goes into the snap's own folder.
                snap = Path.home() / "snap" / "firefox" / "common"
                self.profile = tempfile.mkdtemp(prefix="pytradeviz-price-updater-", dir=snap if snap.is_dir() else None)
                self._open.add(self)
                Path(self.profile, "user.js").write_text(self._prefs, encoding="utf-8")
                self.process = subprocess.Popen([
                    Firefox.get_binary_path(), "-new-instance", "-no-remote", "-no-default-browser-check",
                    "-profile", self.profile, "--start-debugger-server", str(self.port),
                    "-headless", "-new-window", url,
                ])
            except (OSError, RuntimeError) as error:
                raise PriceUpdateError(f"Firefox could not be started: {error}") from error

    def close(self):
        with self._lock:
            if self.process is not None and self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(10)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
            if self.profile is not None:
                # Firefox's other processes can outlive it for a moment and still write here.
                for _ in range(10):
                    shutil.rmtree(self.profile, ignore_errors=True)
                    if not os.path.exists(self.profile):
                        break
                    time.sleep(0.2)
            self._open.discard(self)


# The Future of each run in progress, and the thread that does the run.
_runs = {}


@atexit.register
def _close_runs(grace:float=5):
    # For the runs cut off by the end of the program. Their threads are daemons, which end with
    # the program wherever they are and never reach a finally. So each run is cancelled and its
    # thread given a moment to close what it opened. A browser still open then is closed from
    # here, also when a second Ctrl+C cuts that moment short.
    runs = list(_runs.items())
    try:
        for future, _ in runs:
            future.cancel()
        deadline = time.monotonic() + grace
        for _, thread in runs:
            thread.join(max(deadline - time.monotonic(), 0))
    finally:
        for browser in list(_Browser._open):
            browser.close()


def _pause(stop:threading.Event, seconds:float=0):
    # A sleep that a cancelled run does not sit out: it ends at once, with the error that ends the run.
    if stop.wait(seconds):
        raise PriceUpdateError("The update was cancelled.")


def _disconnect(client:RDPClient):
    # geckordp's disconnect() only tells its thread to stop reading. Nothing of geckordp waits for
    # that thread or closes its socket and its event loop, so they are reached here by their inner
    # names, those of geckordp 1.0.3. Under other names they are left to Python's garbage
    # collector, as all of them were before.
    client.disconnect()
    thread = getattr(client, "_RDPClient__loop_thread", None)
    loop = getattr(client, "_RDPClient__loop", None)
    writer = getattr(client, "_RDPClient__writer", None)
    if thread is not None:
        thread.join(5)
        if thread.is_alive():
            return
    if loop is None or loop.is_running() or loop.is_closed():
        return
    if writer is not None:
        # Not close(), which waits until all that was written is sent.
        writer.transport.abort()
    # The socket is closed by a call that the loop makes, and the loop has stopped: one more turn.
    loop.run_until_complete(asyncio.sleep(0))
    loop.close()


_months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _date(text:str) -> str:
    # "Dec 3, 2026" -> "2026-12-03"
    found = re.fullmatch(r"([A-Z][a-z]{2}) ([0-9]{1,2}), ([0-9]{4})", text.strip())
    if not found:
        raise ValueError(f"not a date: {text!r}")
    month, day, year = found.groups()
    return date(int(year), _months.index(month) + 1, int(day)).isoformat()


def _number(text:str) -> str:
    # "1,234.50" -> "1234.5", the way the files in data/ write numbers
    text = text.strip().replace(",", "")
    if not re.fullmatch(r"[0-9]+(\.[0-9]+)?", text):
        raise ValueError(f"not a number: {text!r}")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _csv_lines(rows:List[List[str]]) -> List[str]:
    lines = []
    for cells in rows:
        # A price row is Date, Open, High, Low, Close, Adj Close, Volume. Dividends and splits
        # have fewer cells.
        if len(cells) != 7:
            continue
        try:
            line = [_date(cells[0])] + [_number(cell) for cell in cells[1:5]]
        except ValueError:
            continue
        try:
            line.append(_number(cells[6]))
        except ValueError:
            # Yahoo shows "-" where it has no volume.
            line.append("")
        lines.append(",".join(line))
    # ISO dates sort as text: oldest first, like the files in data/.
    return sorted(lines)


def _same_page(url:str, wanted:str) -> bool:
    # Yahoo ends the address with a slash and may add a query to it.
    def page(address):
        parts = urlsplit(address)
        return parts.scheme, parts.netloc.lower(), unquote(parts.path).rstrip("/").lower()
    return page(url) == page(wanted)


class PriceUpdater():

    def __init__(self):
        pass

    _js = """
    (() => {
        var rows=[]
        var table_body=document.getElementsByTagName('tbody')
        for (var e of table_body){
            var table_row = e.getElementsByTagName('tr')
            for (var ee of table_row){
                var table_data = Array.from(ee.getElementsByTagName('td'))
                rows.push(table_data.map(eee => eee.innerText))
            }
        }
        return JSON.stringify({url:location.href, state:document.readyState, rows:rows});
    })()
    """
    _base_url="https://finance.yahoo.com/quote/TICKER/history"
    _timeout=30

    def _connect(self, browser:_Browser, deadline:float, stop:threading.Event) -> RDPClient:
        # A plain connection tells when the debugger port has opened: geckordp waits out its
        # whole timeout on a port that is still closed.
        while True:
            if browser.process.poll() is not None:
                raise PriceUpdateError("Firefox closed before the prices were read.")
            try:
                socket.create_connection(("127.0.0.1", browser.port), timeout=1).close()
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise PriceUpdateError("Firefox did not open its debugger port.") from None
            _pause(stop, 0.1)
        # A page that is busy loading can take seconds to answer, so a request may wait as long
        # as the run has left.
        client = RDPClient(timeout_sec=max(deadline - time.monotonic(), 1))
        if client.connect("127.0.0.1", browser.port) is None:
            _disconnect(client)
            raise PriceUpdateError("Firefox's debugger did not answer.")
        return client

    def _evaluate(self, client:RDPClient, tab:dict, stop:threading.Event) -> Optional[dict]:
        # What _js returns in the tab, or None while the tab cannot answer.
        target = TabActor(client, tab["actor"]).get_target()
        if not isinstance(target, dict) or "consoleActor" not in target:
            return None
        console_actor_id = target["consoleActor"]
        results = queue.Queue()
        # A coroutine, which geckordp calls on the thread that reads the connection. A plain
        # function it hands to a pool of threads, and those stay when the connection is closed.
        async def listener(data:dict):
            results.put(data)
        client.add_event_listener(console_actor_id, Events.WebConsole.EVALUATION_RESULT, listener)
        try:
            reply = WebConsoleActor(client, console_actor_id).evaluate_js_async(self._js)
            if not isinstance(reply, dict) or "resultID" not in reply:
                return None
            # The result comes after the reply, as an event. It is waited for a moment at a time,
            # so that a cancelled run does not wait for it at all.
            waited = time.monotonic() + client.timeout_sec
            data = {}
            while data.get("resultID") != reply["resultID"]:
                _pause(stop)
                if time.monotonic() >= waited:
                    return None
                try:
                    data = results.get(timeout=0.1)
                except queue.Empty:
                    pass
        finally:
            client.remove_event_listener(console_actor_id, Events.WebConsole.EVALUATION_RESULT, listener)
        if data.get("hasException"):
            raise PriceUpdateError(f"The page script failed: {data.get('exceptionMessage')}")
        result = data.get("result")
        # A text of 10,000 characters or more comes as a reference to it, with its start only.
        if isinstance(result, dict) and result.get("type") == "longString":
            result = StringActor(client, result["actor"]).substring(0, result["length"])
        return json.loads(result) if isinstance(result, str) else None

    def _read_table(self, client:RDPClient, browser:_Browser, url:str, deadline:float, stop:threading.Event) -> List[List[str]]:
        tabs = []
        row_count = 0
        while time.monotonic() < deadline:
            if browser.process.poll() is not None or not client.connected():
                raise PriceUpdateError("Firefox closed before the prices were read.")
            listed = RootActor(client).list_tabs()
            tabs = listed if isinstance(listed, list) else tabs
            page = None
            for tab in tabs:
                address = tab.get("url") or ""
                # Firefox's own page for an address it could not load, as when there is no network.
                # Its address holds the error's name and, for most errors, a sentence about it.
                if address.startswith(("about:neterror", "about:certerror")):
                    error = parse_qs(urlsplit(address).query)
                    reason = f"{error.get('e', [''])[0]}. {error.get('d', [''])[0]}".strip()
                    raise PriceUpdateError(f"Firefox could not load {url}: {reason}")
                if _same_page(address, url):
                    page = self._evaluate(client, tab, stop)
                    break
            if page and page["state"] != "loading" and _same_page(page["url"], url):
                # The table is all there once two reads find the same number of rows.
                if page["rows"] and len(page["rows"]) == row_count:
                    return page["rows"]
                row_count = len(page["rows"])
            else:
                row_count = 0
            _pause(stop, 0.5)
        where = ", ".join(f"{tab.get('url')} ({tab.get('title')})" for tab in tabs) or "no page"
        raise PriceUpdateError(f"No price table was found at {url} within {self._timeout} seconds. Firefox was at {where}.")

    def _read_prices(self, ticker_symbol:str, stop:threading.Event) -> List[str]:
        url = self._base_url.replace("TICKER", quote(ticker_symbol, safe=""))
        deadline = time.monotonic() + self._timeout
        browser = _Browser()
        client = None
        try:
            _pause(stop)
            browser.start(url)
            client = self._connect(browser, deadline, stop)
            rows = self._read_table(client, browser, url, deadline, stop)
        finally:
            # The connection goes first: geckordp logs an error when Firefox is the one to close it.
            try:
                if client is not None:
                    _disconnect(client)
            finally:
                browser.close()

        lines = _csv_lines(rows)
        if not lines:
            raise PriceUpdateError(f"The table at {url} holds no prices.")
        return lines

    def _work(self, future:Future, stop:threading.Event, ticker_symbol:str):
        # What the thread of a run does.
        lines = error = None
        try:
            lines = self._read_prices(ticker_symbol, stop)
        except Exception as e:
            error = e
        del _runs[future]
        try:
            # Only now, with the browser closed, is the Future given what the run came to.
            if error is None:
                future.set_result(lines)
            else:
                future.set_exception(error)
        except InvalidStateError:
            # It was cancelled meanwhile, and is done already.
            pass

    def _update_price(self, ticker_symbol:str, window: Any) -> Optional[Future]:
        if not ticker_symbol:
            messagebox.showerror("Unable to update prices", "No ticker is loaded.", parent=window)
            return

        # The Future stays pending for the whole run: only a pending one can be cancelled.
        future = Future()
        stop = threading.Event()
        future.add_done_callback(lambda _: stop.set())
        # A daemon, so that the program can end during a run. _close_runs sees to the browser then.
        thread = threading.Thread(target=self._work, args=(future, stop, ticker_symbol), daemon=True)
        _runs[future] = thread
        thread.start()
        return future

    def run(self, t:str, w:Any=None) -> Optional[Future]:
        """ Starts reading the ticker's daily prices on a thread of its own and returns at once.
        The Future's result() gives them as "date,open,high,low,close,volume" lines, oldest first,
        the way the files in data/ hold them, or raises PriceUpdateError when they cannot be read.
        Its cancel() ends the run, which then closes its browser.
        A window asks done() from an after() call: what add_done_callback() is given runs on the
        thread of the run, and Tk is not to be used from there.
        """
        return self._update_price(t,w)
