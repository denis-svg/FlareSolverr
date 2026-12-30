"""Experimental: sessions that hold tabs. A session created with "tabs": true runs its Camoufox as a
Playwright server, and a session created with "tab": "<that session>" is a new context of the same
browser, with its own proxy and cookies. Each session drives the browser from its own thread, so
tabs still solve at the same time. Plain sessions do not go through this file."""
import base64
import logging
import os
import re
import signal
import subprocess
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from typing import Optional

import orjson
from camoufox.ip import Proxy, public_ip
from camoufox.locale import get_geolocation
from camoufox.server import LAUNCH_SCRIPT, get_nodejs, to_camel_case_dict
from camoufox.utils import launch_options
from playwright.sync_api import sync_playwright

import utils
from browser import BROWSER_START_TIMEOUT, _INPUT_LOCKS, Browser, Display, WinKeys, XKeys


class _Server:
    """The browser of a tabs session and its tabs. Stops with its last session."""

    def __init__(self, options: dict, display: Optional[Display], relay=None):
        self.display = display
        # the connectTo relay of the launch proxy: tabs without a proxy of their own still use it
        self.relay = relay
        self._users = 0
        self._lock = threading.Lock()
        # one page opens at a time, so the window that appears is that page's
        self.opening = threading.Lock()
        node = get_nodejs()
        self.proc = subprocess.Popen(
            [node, str(LAUNCH_SCRIPT)], cwd=Path(node).parent / "package", text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            start_new_session=os.name != 'nt')
        # the server refuses a null where launch() skips a None, e.g. no proxy
        config = {k: v for k, v in launch_options(**options).items() if v is not None}
        self.proc.stdin.write(base64.b64encode(orjson.dumps(to_camel_case_dict(config))).decode())
        self.proc.stdin.close()
        endpoint = Future()
        threading.Thread(target=self._read, args=(endpoint,), daemon=True, name="camoufox-server").start()
        try:
            self.ws = endpoint.result(timeout=BROWSER_START_TIMEOUT)
        except BaseException:
            self.kill()
            raise

    def _read(self, endpoint: Future):
        # keeps draining the server's output, or a full pipe would block it
        for line in self.proc.stdout:
            line = re.sub(r"\x1b\[[0-9;]*m", "", line).strip()
            logging.debug("Camoufox server: %s", line)
            found = re.search(r"wss?://\S+", line)
            if found and not endpoint.done():
                endpoint.set_result(found.group(0))
        if not endpoint.done():
            endpoint.set_exception(Exception("The browser server exited before it started."))

    def acquire(self):
        with self._lock:
            if self.proc.poll() is not None:
                raise Exception("The browser is no longer running.")
            self._users += 1

    def release(self):
        with self._lock:
            self._users -= 1
            if self._users > 0:
                return
        self.kill()

    def kill(self):
        # the server's Firefox is its child: the whole process group goes
        if os.name == 'nt':
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.proc.pid)], capture_output=True)
        else:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
                self.proc.wait(10)
            except ProcessLookupError:
                pass
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
        if self.relay:
            self.relay.close()
        if self.display:
            self.display.stop()


class _TabKeys(XKeys):
    """Tabs are windows of one browser on one display, all titled "Camoufox", and Firefox sends
    keys to the one it holds active: a session presses into the window that appeared when it
    opened its page, activated inside Firefox, then raised and focused on the display."""

    def __init__(self, display: str):
        super().__init__(display)
        self.display = display
        self.window: Optional[str] = None

    def windows(self) -> set:
        found = set()
        for window_class in ("camoufox", "firefox"):
            found.update(self._xdotool("search", "--onlyvisible", "--class", window_class, check=False).split())
        return found

    def focus(self, page):
        if self.window is None:
            return super().focus(page)
        page.bring_to_front()
        # --sync waits for a window manager that Xvfb does not have
        self._xdotool("windowraise", self.window)
        self._xdotool("windowfocus", self.window)
        time.sleep(0.2)


class TabBrowser(Browser):
    """A tabs session (host None) or a tab of one (host the tabs session's browser)."""

    def __init__(self, proxy: Optional[dict] = None, host: Optional["TabBrowser"] = None, main_world: bool = False):
        self.host = host
        self.server: Optional[_Server] = None
        # a tab runs in its host's browser, launched with the host's options
        super().__init__(proxy, host.main_world if host else main_world)

    def _start_server(self):
        if os.name == 'nt':
            self.keys, lock_key = WinKeys(), "desktop"
        else:
            if utils.get_config_headless():
                self.display = Display()
            name = self.display.name if self.display else os.environ.get("DISPLAY", "")
            self.keys, lock_key = _TabKeys(name), name
        self.input_lock = _INPUT_LOCKS[lock_key]
        try:
            self.server = _Server(self._launch_options(), self.display, self.relay)
            self.relay = None
        except BaseException:
            if self.display:
                self.display.stop()
            raise

    def _tab_options(self) -> dict:
        """The tab's own proxy, and the timezone and location of its exit: the browser took
        them from the tabs session's proxy at launch."""
        proxy = self._browser_proxy()
        if not proxy:
            return {}
        options = {"proxy": proxy}
        if utils.get_config_geoip():
            where = get_geolocation(public_ip(Proxy(**proxy).as_string()))
            options["timezone_id"] = where.timezone
            options["geolocation"] = {"latitude": where.latitude, "longitude": where.longitude}
        return options

    def new_tab(self):
        # presses must go to the new page's window, as at the session's start
        with self.server.opening:
            before = self.keys.windows() if isinstance(self.keys, _TabKeys) else set()
            page = super().new_tab()
            self._own_window(before)
        return page

    def _own_window(self, before: set):
        if not isinstance(self.keys, _TabKeys):
            return
        for _ in range(20):
            new = self.keys.windows() - before
            if new:
                self.keys.window = max(new, key=int)
                return
            time.sleep(0.25)
        logging.warning("The new page's window was not seen; presses go to the newest window.")

    def _run(self, started: Future):
        acquired = False
        try:
            if self.host is None:
                self._start_server()
                context_options = {}
            else:
                self.server, self.input_lock = self.host.server, self.host.input_lock
                host_keys = self.host.keys
                self.keys = _TabKeys(host_keys.display) if isinstance(host_keys, _TabKeys) else host_keys
                context_options = self._tab_options()
            self.server.acquire()
            acquired = True
            with sync_playwright() as playwright:
                connection = playwright.firefox.connect(self.server.ws)
                context = connection.new_context(**context_options)
                with self.server.opening:
                    before = self.keys.windows() if isinstance(self.keys, _TabKeys) else set()
                    self.page = context.new_page()
                    self._own_window(before)
                if self.host is None and self.display:
                    self.keys.place_pointer(Display.WIDTH, Display.HEIGHT)
                self.user_agent = self._read_user_agent()
                started.set_result(None)
                if not self._abandoned:
                    self._serve()
                context.close()
                connection.close()
        except Exception as e:
            if not started.done():
                started.set_exception(e)
            else:
                logging.error("Browser thread failed: %s", e)
        finally:
            self._close_relay()
            if acquired:
                self.server.release()
            elif self.host is None and self.server is not None:
                self.server.kill()
