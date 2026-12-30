import logging
import math
import os
import queue
import re
import subprocess
import threading
import time
from collections import defaultdict
from concurrent.futures import Future
from random import choice, gauss, randint, random, uniform
from typing import Callable, Optional
from urllib.parse import unquote, urlparse

from camoufox.addons import DefaultAddons
from camoufox.sync_api import Camoufox
from invisible_playwright.sync_api import Error as InvisibleError
from invisible_playwright.sync_api import InvisiblePlaywright
from playwright.sync_api import Error as CamoufoxError

import utils
from connect_to_relay import ConnectToRelay

BROWSER_START_TIMEOUT = 180
CAMOUFOX_OS = os.environ.get("CAMOUFOX_OS", "linux")
# invisible: invisible-playwright's Firefox, which presents itself as Windows. From 2026-12-30 Turnstile
# answers Camoufox 600010 from a Linux container in every setup tried, and passes this one (Maryland, NC).
BROWSER_ENGINE = os.environ.get("BROWSER_ENGINE", "camoufox").lower()
if BROWSER_ENGINE not in ("camoufox", "invisible"):
    raise Exception("BROWSER_ENGINE must be camoufox or invisible, not %r" % BROWSER_ENGINE)
# Camoufox evaluates in an isolated world unless the script starts with "mw:"; invisible always in the page's
MAIN_WORLD = "mw:" if BROWSER_ENGINE == "camoufox" else ""
# Each engine ships its own Playwright client, with its own exception classes
PlaywrightError = (CamoufoxError, InvisibleError)
# As Byparr runs it: JSON answers stay raw text, and no cross-origin isolation or HTTPS upgrade
INVISIBLE_PREFS = {
    "devtools.jsonview.enabled": False,
    "browser.tabs.remote.useCrossOriginOpenerPolicy": False,
    "browser.tabs.remote.useCrossOriginEmbedderPolicy": False,
    "dom.security.https_first": False,
}
_INPUT_LOCKS = defaultdict(threading.Lock)


class Display:
    """A private Xvfb screen: keyboard focus is per display, so browsers solving at once
    on a shared one would steal each other's key presses."""
    WIDTH, HEIGHT = 1920, 1080

    def __init__(self):
        read_fd, write_fd = os.pipe()
        self.proc = subprocess.Popen(
            ["Xvfb", "-displayfd", str(write_fd), "-screen", "0", f"{self.WIDTH}x{self.HEIGHT}x24", "-nolisten", "tcp"],
            pass_fds=(write_fd,), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.close(write_fd)
        with os.fdopen(read_fd) as f:
            number = f.readline().strip()
        if not number:
            self.proc.kill()
            raise Exception("Xvfb did not start.")
        self.name = f":{number}"

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()


class XKeys:
    """Real key presses through XTEST. Playwright's synthetic keys never reach the
    Cloudflare checkbox: it sits in a cross-origin iframe inside a closed shadow root."""

    def __init__(self, display: str, extra_env: Optional[dict] = None):
        self.env = {**os.environ, "DISPLAY": display}
        # a None value removes the variable (invisible-playwright's launch_env())
        for name, value in (extra_env or {}).items():
            if value is None:
                self.env.pop(name, None)
            else:
                self.env[name] = value

    def place_pointer(self, width: int, height: int):
        """Anywhere on a new screen, while the browser shows a blank page: the site's first event is
        then the start of a move, as with a person whose pointer is just somewhere. The browser's
        start puts it in the exact middle, and a jump at the first click is an event no hand makes."""
        self._xdotool("mousemove", str(randint(40, width - 40)), str(randint(40, height - 40)))

    def _xdotool(self, *args, check=True) -> str:
        return subprocess.run(["xdotool", *args], env=self.env, capture_output=True, text=True,
                              timeout=10, check=check).stdout

    def focus(self, page):
        for window_class in ("camoufox", "firefox"):
            ids = self._xdotool("search", "--onlyvisible", "--class", window_class, check=False).split()
            if ids:
                # --sync waits for a window manager that Xvfb does not have
                self._xdotool("windowfocus", ids[-1])
                return
        raise Exception(f"Browser window not found on display {self.env['DISPLAY']}.")

    def key(self, name: str):
        self._xdotool("key", "--delay", "120", name)

    # Fitts's law, T = a + b * log2(D / W + 1), with the constants Pydoll uses; W is the checkbox
    FITTS_A, FITTS_B, TARGET_WIDTH, MAX_MOVE = 0.070, 0.150, 24, 2.5
    TREMOR_PX = 1.0
    OVERSHOOT_FROM_PX, OVERSHOOT_P = 300, 0.7

    def click(self, x: int, y: int):
        """A real left click at screen x, y, moved there the way a hand moves: a bent path, a
        minimum-jerk speed profile over a Fitts's-law duration, a little tremor, on long moves
        often past the target and back, and the button held for a moment."""
        x0, y0 = (int(v) for v in re.findall(r"\d+", self._xdotool("getmouselocation"))[:2])
        logging.debug("Pointer from %s,%s to %s,%s", x0, y0, x, y)
        distance = math.hypot(x - x0, y - y0)
        if distance > self.OVERSHOOT_FROM_PX and random() < self.OVERSHOOT_P:
            past = min(uniform(0.03, 0.08) * distance, 25)
            ox, oy = x + (x - x0) / distance * past, y + (y - y0) / distance * past
            self._move(x0, y0, ox, oy)
            time.sleep(uniform(0.05, 0.15))
            self._move(ox, oy, x, y)
        else:
            self._move(x0, y0, x, y)
        time.sleep(uniform(0.05, 0.2))
        self._xdotool("mousedown", "1")
        time.sleep(uniform(0.05, 0.15))
        self._xdotool("mouseup", "1")

    # Pydoll's humanized scroll: duration, CSS easing, frame timing, pauses and overshoot
    SCROLL_EASE = (0.645, 0.045, 0.355, 1.0)
    SCROLL_FRAME, SCROLL_PAUSE_P, SCROLL_OVERSHOOT_P = 0.012, 0.05, 0.15

    def scroll(self, notches: int, down: bool, x: int, y: int, notch_px: float):
        """Turns the real wheel by notches with the pointer at screen x, y: a notch goes out each
        time the eased curve passes the next one, so it speeds up and slows down."""
        x0, y0 = (int(v) for v in re.findall(r"\d+", self._xdotool("getmouselocation"))[:2])
        logging.debug("Pointer from %s,%s to %s,%s to scroll", x0, y0, x, y)
        self._move(x0, y0, x, y)
        time.sleep(uniform(0.1, 0.3))
        forward, back = ("5", "4") if down else ("4", "5")
        extra = 1 if random() < self.SCROLL_OVERSHOOT_P else 0
        total = notches + extra
        duration = min(uniform(0.5, 1.5) * (1 + 0.2 * total * notch_px / 1000), 3.0)
        sent, began = 0, time.monotonic()
        while sent < total:
            t = min((time.monotonic() - began) / duration, 1.0)
            due = total if t >= 1 else int(self._ease(t) * total)
            while sent < due:
                self._xdotool("click", forward)
                sent += 1
            time.sleep(self.SCROLL_FRAME + uniform(-0.002, 0.002))
            if random() < self.SCROLL_PAUSE_P:
                pause = uniform(0.02, 0.05)
                time.sleep(pause)
                began += pause
        if extra:
            time.sleep(uniform(0.1, 0.2))
            self._xdotool("click", back)

    @classmethod
    def _ease(cls, t: float) -> float:
        """y of the CSS cubic Bezier at x = t."""
        x1, y1, x2, y2 = cls.SCROLL_EASE
        def bez(u, a, b):
            return 3 * (1 - u) ** 2 * u * a + 3 * (1 - u) * u * u * b + u ** 3
        lo, hi = 0.0, 1.0
        for _ in range(30):
            mid = (lo + hi) / 2
            if bez(mid, x1, x2) < t:
                lo = mid
            else:
                hi = mid
        return bez((lo + hi) / 2, y1, y2)

    def _move(self, x0: float, y0: float, x: float, y: float):
        distance = math.hypot(x - x0, y - y0)
        if distance < 1:
            return
        duration = min(self.FITTS_A + self.FITTS_B * math.log2(distance / self.TARGET_WIDTH + 1), self.MAX_MOVE)
        duration *= uniform(0.85, 1.15)
        # two control points off the straight line, each 10-30% of the distance to one side
        nx, ny = -(y - y0) / distance, (x - x0) / distance
        side = choice((-1, 1))
        c1 = (x0 + (x - x0) / 3 + nx * side * uniform(0.1, 0.3) * distance,
              y0 + (y - y0) / 3 + ny * side * uniform(0.1, 0.3) * distance)
        c2 = (x0 + 2 * (x - x0) / 3 + nx * side * uniform(0.1, 0.3) * distance,
              y0 + 2 * (y - y0) / 3 + ny * side * uniform(0.1, 0.3) * distance)
        began = time.monotonic()
        while True:
            t = min((time.monotonic() - began) / duration, 1.0)
            s = 10 * t ** 3 - 15 * t ** 4 + 6 * t ** 5
            u = 1 - s
            px = u ** 3 * x0 + 3 * u * u * s * c1[0] + 3 * u * s * s * c2[0] + s ** 3 * x
            py = u ** 3 * y0 + 3 * u * u * s * c1[1] + 3 * u * s * s * c2[1] + s ** 3 * y
            if t < 1:
                # tremor shows when the hand is slow: largest at the start and the end, none at the target
                shake = self.TREMOR_PX * (1 - 30 * t * t * (1 - t) * (1 - t) / 1.875)
                px, py = px + gauss(0, shake), py + gauss(0, shake)
            self._xdotool("mousemove", str(max(0, round(px))), str(max(0, round(py))))
            if t >= 1:
                return
            time.sleep(uniform(0.008, 0.016))


class WinKeys:
    """Real key presses through SendInput, for running on Windows with a visible window."""
    VK = {"Tab": (0x09, 0x0F), "space": (0x20, 0x39)}

    def __init__(self):
        import ctypes
        from ctypes import wintypes

        class KeyInput(ctypes.Structure):
            _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

        class _Union(ctypes.Union):
            _fields_ = [("ki", KeyInput), ("pad", ctypes.c_byte * 32)]

        class Input(ctypes.Structure):
            _anonymous_ = ("u",)
            _fields_ = [("type", wintypes.DWORD), ("u", _Union)]

        self._ctypes, self._key_input, self._input = ctypes, KeyInput, Input
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)

    def focus(self, page):
        page.bring_to_front()
        time.sleep(0.6)

    def key(self, name: str):
        vk, scan = self.VK[name]
        for flags in (0, 2):
            event = self._input(type=1)
            event.ki = self._key_input(vk, scan, flags, 0, 0)
            self._user32.SendInput(1, self._ctypes.byref(event), self._ctypes.sizeof(event))
            if flags == 0:
                time.sleep(0.09)


def playwright_proxy(proxy: Optional[dict]) -> Optional[dict]:
    if not proxy or not proxy.get('url'):
        return None
    url = urlparse(proxy['url'])
    server = f"{url.scheme}://{url.hostname}" + (f":{url.port}" if url.port else "")
    res = {"server": server}
    username = proxy.get('username') or (unquote(url.username) if url.username else None)
    password = proxy.get('password') or (unquote(url.password) if url.password else None)
    if username:
        res["username"] = username
        res["password"] = password or ""
    return res


def _url_pattern(pattern: str) -> re.Pattern:
    # same wildcard syntax as CDP's Network.setBlockedURLs, which the Chrome build used
    return re.compile(".*".join(re.escape(part) for part in pattern.split("*")))


# A page that stays open grows: ~150 MB/min per session rendering Turnstile on Maryland (12-23), and a
# reload keeps most of it (the page's content process stays). A new tab in the same context frees it.
PAGE_REQUESTS = int(os.environ.get("PAGE_REQUESTS", "20"))


class Browser:
    """One Camoufox on its own thread: Playwright's sync API only works on the thread that
    started it, and waitress serves each request on whichever thread is free."""

    def __init__(self, proxy: Optional[dict] = None, main_world: bool = False):
        self.proxy = proxy
        self.relay: Optional[ConnectToRelay] = None
        self.main_world = main_world or BROWSER_ENGINE == "invisible"
        self.requests = 0
        self.page_requests = PAGE_REQUESTS
        self.display: Optional[Display] = None
        self.page = None
        self.keys = None
        self.input_lock = None
        # None: the sidecar's CLICK_MODE
        self.click_mode: Optional[str] = None
        self.user_agent = None
        self._blocked = []
        self._blocked_patterns = []
        self._routed = False
        self._jobs = queue.Queue()
        self._abandoned = False
        started = Future()
        self._thread = threading.Thread(target=self._run, args=(started,), daemon=True, name="camoufox")
        self._thread.start()
        try:
            started.result(timeout=BROWSER_START_TIMEOUT)
        except Exception:
            self._abandoned = True
            raise

    def _launch_options(self) -> dict:
        # The host's own system by default: Turnstile refuses a Windows fingerprint on a Linux
        # host (error 600010 on Maryland 12-22) and passes the same browser claiming Linux.
        # No uBlock Origin: its filter lists held ~1 GB per browser, two solves no longer fit
        # in a 3Gi sidecar (kernel OOM, exit 137 on NC 12-22).
        options = {"headless": False, "humanize": True, "geoip": utils.get_config_geoip(),
                   "os": CAMOUFOX_OS, "env": dict(os.environ), "exclude_addons": [DefaultAddons.UBO]}
        if self.main_world:
            options["main_world_eval"] = True
        proxy = self._browser_proxy()
        if proxy:
            logging.debug("Using browser proxy: %s", proxy["server"])
            options["proxy"] = proxy
        options["locale"] = self._locale()
        if self.display:
            options["virtual_display"] = self.display.name
        return options

    def _invisible_options(self) -> dict:
        # headless: its own hidden Xvfb screen, read back in _run for the real clicks.
        # BROWSER_TIMEZONE empty: the zone of the proxy's exit, looked up through it.
        options = {"headless": utils.get_config_headless(), "humanize": True, "show_cursor": False,
                   "locale": self._locale(), "timezone": os.environ.get("BROWSER_TIMEZONE", ""),
                   "extra_prefs": INVISIBLE_PREFS}
        proxy = self._browser_proxy()
        if proxy:
            logging.debug("Using browser proxy: %s", proxy["server"])
            options["proxy"] = proxy
        return options

    @staticmethod
    def _locale() -> str:
        # geoip would take the language from the proxy's country, and Cloudflare then titles
        # its challenge "Even geduld..." instead of "Just a moment..." (CHALLENGE_TITLES)
        language = os.environ.get('LANG', '').split('.')[0]
        return language.replace('_', '-') if language not in ("", "C", "POSIX") else "en-US"

    def _browser_proxy(self) -> Optional[dict]:
        """Playwright's proxy; with connectTo a localhost relay that tunnels to IPs stands in for it."""
        if self.proxy and self.proxy.get('url') and self.proxy.get('connectTo'):
            self.relay = ConnectToRelay(self.proxy)
            return {"server": self.relay.url}
        return playwright_proxy(self.proxy)

    def _close_relay(self):
        if self.relay:
            self.relay.close()
            self.relay = None

    def _run(self, started: Future):
        try:
            invisible = BROWSER_ENGINE == "invisible"
            if os.name == 'nt':
                self.keys, lock_key = WinKeys(), "desktop"
            elif not invisible:
                if utils.get_config_headless():
                    self.display = Display()
                display = self.display.name if self.display else os.environ.get("DISPLAY", "")
                self.keys, lock_key = XKeys(display), display
            launcher = InvisiblePlaywright(**self._invisible_options()) if invisible \
                else Camoufox(**self._launch_options())
            with launcher as browser:
                hidden = getattr(launcher, "_virtual_display", None) if invisible else None
                if self.keys is None:
                    env = hidden.launch_env() if hidden else {}
                    display = env.get("DISPLAY") or os.environ.get("DISPLAY", "")
                    self.keys, lock_key = XKeys(display, env), display
                self.input_lock = _INPUT_LOCKS[lock_key]
                # browser.new_page()'s own context takes no second page, and new_tab() needs one
                self.page = browser.new_context().new_page()
                if self.display or hidden:
                    self.keys.place_pointer(Display.WIDTH, Display.HEIGHT)
                self.user_agent = self._read_user_agent()
                started.set_result(None)
                if not self._abandoned:
                    self._serve()
        except Exception as e:
            if not started.done():
                started.set_exception(e)
            else:
                logging.error("Browser thread failed: %s", e)
        finally:
            self._close_relay()
            if self.display:
                self.display.stop()

    def _read_user_agent(self) -> str:
        # a new page is still on its first navigation for a moment
        for _ in range(20):
            try:
                return self.page.evaluate("navigator.userAgent")
            except PlaywrightError:
                time.sleep(0.25)
        return self.page.evaluate("navigator.userAgent")

    def _serve(self):
        while True:
            job = self._jobs.get()
            if job is None:
                return
            fn, future = job
            if not future.set_running_or_notify_cancel():
                continue
            try:
                future.set_result(fn(self))
            except BaseException as e:
                future.set_exception(e)

    def call(self, fn: Callable[["Browser"], object], timeout: float):
        if not self._thread.is_alive():
            raise Exception("The browser is no longer running.")
        future = Future()
        self._jobs.put((fn, future))
        return future.result(timeout=timeout)

    def close(self):
        self._jobs.put(None)
        self._thread.join(timeout=30)

    def page_for_request(self):
        """The page for the next request: a new tab once the current one has served page_requests (0: never)."""
        if self.page_requests and self.requests >= self.page_requests:
            self.new_tab()
            logging.info(f"New page after {self.requests} requests")
            self.requests = 0
        self.requests += 1
        return self.page

    def new_tab(self):
        """A new page in the same context (cookies kept) in place of the current one."""
        old, self.page = self.page, self.page.context.new_page()
        old.close()
        self._routed = False
        self.block(self._blocked_patterns)
        return self.page

    def block(self, patterns: list):
        """Abort requests to these URL patterns; an empty list lifts a reused session's block."""
        self._blocked_patterns = patterns
        self._blocked = [_url_pattern(p) for p in patterns]
        if self._blocked and not self._routed:
            self.page.route("**/*", self._route)
            self._routed = True
        elif not self._blocked and self._routed:
            self.page.unroute("**/*", self._route)
            self._routed = False

    def _route(self, route):
        if any(p.fullmatch(route.request.url) for p in self._blocked):
            route.abort()
        else:
            route.continue_()
