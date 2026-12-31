import base64
import importlib.metadata
import logging
import platform
import sys
import time
from datetime import timedelta
from html import escape
from random import uniform
from typing import Callable, Optional
from urllib.parse import unquote, unquote_plus, quote


import utils
import browser as browser_engine
from browser import Browser, PlaywrightError
from tabs import TabBrowser
from dtos import (STATUS_ERROR, STATUS_OK, ChallengeResolutionResultT,
                  ChallengeResolutionT, HealthResponse, IndexResponse,
                  V1RequestBase, V1ResponseBase)
from sessions import SessionsStorage

ACCESS_DENIED_TITLES = [
    # Cloudflare
    'Access denied',
    # Cloudflare http://bitturk.net/ Firefox
    'Attention Required! | Cloudflare'
]
ACCESS_DENIED_SELECTORS = [
    # Cloudflare
    'div.cf-error-title span.cf-code-label span',
    # Cloudflare http://bitturk.net/ Firefox
    '#cf-error-details div.cf-error-overview h1'
]
CHALLENGE_TITLES = [
    # Cloudflare
    'Just a moment...',
    # DDoS-GUARD
    'DDoS-Guard'
]
CHALLENGE_SELECTORS = [
    # Cloudflare
    '#cf-challenge-running', '.ray_id', '.attack-box', '#cf-please-wait', '#challenge-spinner', '#trk_jschal_js', '#turnstile-wrapper', '.lds-ring',
    # Custom CloudFlare for EbookParadijs, Film-Paleis, MuziekFabriek and Puur-Hollands
    'td.info #js_info',
    # Fairlane / pararius.com
    'div.vc div.text-box h2'
]

TURNSTILE_SELECTORS = [
    "input[name='cf-turnstile-response']"
]

TURNSTILE_WAIT_TIMEOUT = 10
# the widget is not pressable for a while after the page loads; earlier presses are lost
FIRST_PRESS_DELAY = 10
# after an accepted press Cloudflare shows "Verifying..." for a few seconds; a second press then undoes it
PRESS_SETTLE_TIMEOUT = 20
# the checkbox sits this far in from the widget's left edge
CHECKBOX_INSET = 25
# a box this size is the widget, not the page around the hidden input
WIDGET_MIN_WIDTH, WIDGET_MIN_HEIGHT, WIDGET_MAX_HEIGHT = 40, 20, 120
# Turnstile's normal width, placed inside a wider row by the site's text-align
WIDGET_WIDTH = 300
# a job past its deadline is still inside a Playwright call; give it time to come back
CALL_GRACE = 30
SESSIONS_STORAGE = SessionsStorage()


class Deadline:
    def __init__(self, seconds: float):
        self.at = time.monotonic() + seconds

    def left(self) -> float:
        return self.at - time.monotonic()

    def check(self):
        if self.left() <= 0:
            raise TimeoutError()

    def ms(self) -> float:
        return max(self.left(), 0.001) * 1000


def test_browser_installation():
    logging.info("Testing web browser installation...")
    logging.info("Platform: " + platform.platform())

    if browser_engine.BROWSER_ENGINE == "invisible":
        logging.info("Browser engine: invisible-playwright " + importlib.metadata.version("invisible-playwright"))
    else:
        try:
            camoufox_path = utils.get_camoufox_path()
        except Exception as e:
            logging.error("Camoufox web browser not installed! Run 'python -m camoufox fetch'. " + str(e))
            sys.exit(1)
        logging.info("Camoufox path: " + camoufox_path)
        logging.info("Camoufox version: " + utils.get_camoufox_version())

    logging.info("Launching web browser...")
    user_agent = utils.get_user_agent()
    logging.info("FlareSolverr User-Agent: " + user_agent)
    logging.info("Test successful!")


def index_endpoint() -> IndexResponse:
    res = IndexResponse({})
    res.msg = "FlareSolverr is ready!"
    res.version = utils.get_flaresolverr_version()
    res.userAgent = utils.get_user_agent()
    return res


def health_endpoint() -> HealthResponse:
    res = HealthResponse({})
    res.status = STATUS_OK
    return res


def controller_v1_endpoint(req: V1RequestBase) -> V1ResponseBase:
    start_ts = int(time.time() * 1000)
    logging.info(f"Incoming request => POST /v1 body: {utils.object_to_dict(req)}")
    res: V1ResponseBase
    try:
        res = _controller_v1_handler(req)
    except Exception as e:
        res = V1ResponseBase({})
        res.__error_500__ = True
        res.status = STATUS_ERROR
        res.message = "Error: " + str(e)
        logging.error(res.message)

    res.startTimestamp = start_ts
    res.endTimestamp = int(time.time() * 1000)
    res.version = utils.get_flaresolverr_version()
    logging.debug(f"Response => POST /v1 body: {utils.object_to_dict(res)}")
    logging.info(f"Response in {(res.endTimestamp - res.startTimestamp) / 1000} s")
    return res


def _controller_v1_handler(req: V1RequestBase) -> V1ResponseBase:
    # do some validations
    if req.cmd is None:
        raise Exception("Request parameter 'cmd' is mandatory.")
    if req.headers is not None:
        logging.warning("Request parameter 'headers' was removed in FlareSolverr v2.")
    if req.userAgent is not None:
        logging.warning("Request parameter 'userAgent' was removed in FlareSolverr v2.")

    # set default values
    if req.maxTimeout is None or int(req.maxTimeout) < 1:
        req.maxTimeout = 60000

    # execute the command
    res: V1ResponseBase
    if req.cmd == 'sessions.create':
        res = _cmd_sessions_create(req)
    elif req.cmd == 'sessions.list':
        res = _cmd_sessions_list(req)
    elif req.cmd == 'sessions.destroy':
        res = _cmd_sessions_destroy(req)
    elif req.cmd == 'request.get':
        res = _cmd_request_get(req)
    elif req.cmd == 'request.post':
        res = _cmd_request_post(req)
    elif req.cmd == 'request.turnstile':
        res = _cmd_request_turnstile(req)
    else:
        raise Exception(f"Request parameter 'cmd' = '{req.cmd}' is invalid.")

    return res


def _cmd_request_get(req: V1RequestBase) -> V1ResponseBase:
    # do some validations
    if req.url is None:
        raise Exception("Request parameter 'url' is mandatory in 'request.get' command.")
    if req.postData is not None:
        raise Exception("Cannot use 'postBody' when sending a GET request.")
    if req.returnRawHtml is not None:
        logging.warning("Request parameter 'returnRawHtml' was removed in FlareSolverr v2.")
    if req.download is not None:
        logging.warning("Request parameter 'download' was removed in FlareSolverr v2.")

    challenge_res = _resolve_challenge(req, 'GET')
    res = V1ResponseBase({})
    res.status = challenge_res.status
    res.message = challenge_res.message
    res.solution = challenge_res.result
    return res


def _cmd_request_post(req: V1RequestBase) -> V1ResponseBase:
    # do some validations
    if req.postData is None:
        raise Exception("Request parameter 'postData' is mandatory in 'request.post' command.")
    if req.returnRawHtml is not None:
        logging.warning("Request parameter 'returnRawHtml' was removed in FlareSolverr v2.")
    if req.download is not None:
        logging.warning("Request parameter 'download' was removed in FlareSolverr v2.")

    challenge_res = _resolve_challenge(req, 'POST')
    res = V1ResponseBase({})
    res.status = challenge_res.status
    res.message = challenge_res.message
    res.solution = challenge_res.result
    return res


# A widget of its own per token, so one page gives any number of them (~6 s each instead of a
# page load and a solve). MAIN_WORLD runs it in the page's world, where window.turnstile lives: on
# Camoufox only a session created with "main_world" launches its browser with main_world_eval.
TURNSTILE_READY_JS = browser_engine.MAIN_WORLD + "() => Boolean(window.turnstile && window.turnstile.render)"
# The outcome is polled, not awaited, so the widget can be pressed while it waits. A widget that is
# pressed is drawn always and fixed in the window: with "interaction-only" it stays hidden until
# Turnstile decides it needs a person, and Montana's then timed out
TURNSTILE_RENDER_JS = browser_engine.MAIN_WORLD + """([siteKey, cData, action, press]) => {
    const state = window.__fsTurnstile = {token: null, error: null, widget: null};
    const holder = state.holder = document.createElement("div");
    if (press) holder.style.cssText = "position:fixed;left:40px;top:40px;z-index:2147483647";
    document.body.appendChild(holder);
    const options = {
        sitekey: siteKey,
        appearance: press ? "always" : "interaction-only",
        callback: (token) => { state.token = token; },
        "error-callback": (code) => { state.error = String(code); return true; },
    };
    // Montana's own widget never retries; a retry is another unanswered challenge on its IP
    if (press) options.retry = "never";
    if (cData) options.cData = cData;
    if (action) options.action = action;
    state.widget = window.turnstile.render(holder, options);
}"""
TURNSTILE_STATE_JS = browser_engine.MAIN_WORLD + """() => { const s = window.__fsTurnstile; if (!s) return null;
    const r = s.holder.getBoundingClientRect();
    return {token: s.token, error: s.error, box: {x: r.x, y: r.y, width: r.width, height: r.height}}; }"""
TURNSTILE_REMOVE_JS = browser_engine.MAIN_WORLD + """() => { const s = window.__fsTurnstile; if (!s) return;
    if (s.widget !== null) window.turnstile.remove(s.widget); s.holder.remove(); delete window.__fsTurnstile; }"""
TURNSTILE_LOAD_JS = """() => { const s = document.createElement("script");
    s.src = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit"; document.head.appendChild(s); }"""
TURNSTILE_LOAD_WAIT = 5
# a pressed widget is not ready to take the press at once, and a press can go unanswered
TURNSTILE_FIRST_PRESS, TURNSTILE_PRESS_EVERY = 5, 13


def _cmd_request_turnstile(req: V1RequestBase) -> V1ResponseBase:
    """A new Turnstile token from the session's page, opening `url` only when the page is elsewhere."""
    if not (req.session and req.url and req.sitekey):
        raise Exception("Request parameters 'session', 'url' and 'sitekey' are mandatory in 'request.turnstile'.")
    session, _ = SESSIONS_STORAGE.get(req.session)
    if not session.browser.main_world:
        raise Exception(f"The session {req.session} can't render Turnstile: create it with \"main_world\": true.")
    timeout = int(req.maxTimeout) / 1000
    deadline = Deadline(timeout)

    def token(browser: Browser) -> ChallengeResolutionResultT:
        page = browser.page_for_request()
        page.set_default_timeout(deadline.ms())
        if page.url != req.url:
            page.goto(req.url, wait_until="domcontentloaded")
        # wait_for_function takes no "mw:" script: polled instead
        ready = lambda: _transient(page, lambda: page.evaluate(TURNSTILE_READY_JS), False)
        if not _wait(deadline, ready, TURNSTILE_LOAD_WAIT):
            # Montana loads Turnstile only once its guard wants a token
            logging.debug("No Turnstile on the page, loading it")
            page.evaluate(TURNSTILE_LOAD_JS)
            if not _wait(deadline, ready, deadline.left()):
                raise Exception("Turnstile did not load on the page")
        sol = ChallengeResolutionResultT({})
        sol.turnstile_token = _render_turnstile(browser, page, req, deadline)
        sol.url = page.url
        sol.status = 200
        sol.userAgent = browser.user_agent
        sol.response = page.content()
        sol.cookies = [_to_selenium_cookie(c) for c in page.context.cookies(page.url)]
        return sol

    try:
        solution = session.browser.call(token, timeout + CALL_GRACE)
    except PlaywrightError as e:
        raise Exception(str(e).splitlines()[0])
    res = V1ResponseBase({})
    res.status = STATUS_OK
    res.message = "Turnstile token rendered"
    res.solution = solution
    return res


def _render_turnstile(browser: Browser, page, req: V1RequestBase, deadline: Deadline) -> str:
    page.evaluate(TURNSTILE_RENDER_JS, [req.sitekey, req.cdata, req.action, bool(req.press)])
    try:
        started = time.monotonic()
        next_press = started + TURNSTILE_FIRST_PRESS + uniform(0, 1.5)
        while True:
            state = page.evaluate(TURNSTILE_STATE_JS)
            if state is None:
                raise Exception("The page left while the Turnstile widget was out")
            if state["token"]:
                return state["token"]
            if state["error"]:
                raise Exception("turnstile error " + state["error"])
            if deadline.left() < 2:
                raise Exception("turnstile timeout")
            box = state["box"]
            if req.press and time.monotonic() >= next_press and box["height"] > WIDGET_MIN_HEIGHT:
                with browser.input_lock:
                    _real_click(browser, page, box["x"] + CHECKBOX_INSET + uniform(-3, 3),
                                box["y"] + box["height"] / 2 + uniform(-3, 3))
                logging.debug("Turnstile widget pressed after %.1f s", time.monotonic() - started)
                next_press = time.monotonic() + TURNSTILE_PRESS_EVERY + uniform(0, 2)
            time.sleep(0.5)
    finally:
        _transient(page, lambda: page.evaluate(TURNSTILE_REMOVE_JS))


def _page_requests(value) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise Exception("'page_requests' must be a whole number of requests, 0 for never.")
    return value


def _cmd_sessions_create(req: V1RequestBase) -> V1ResponseBase:
    logging.debug("Creating new session...")

    click_mode = utils.click_mode(req.clickMode, "clickMode") if req.clickMode is not None else None
    session, fresh = SESSIONS_STORAGE.create(session_id=req.session, proxy=req.proxy,
                                             tabs=bool(req.tabs), tab=req.tab, main_world=bool(req.main_world),
                                             page_requests=_page_requests(req.page_requests),
                                             click_mode=click_mode)
    session_id = session.session_id

    if not fresh:
        return V1ResponseBase({
            "status": STATUS_OK,
            "message": "Session already exists.",
            "session": session_id
        })

    return V1ResponseBase({
        "status": STATUS_OK,
        "message": "Session created successfully.",
        "session": session_id
    })


def _cmd_sessions_list(req: V1RequestBase) -> V1ResponseBase:
    session_ids = SESSIONS_STORAGE.session_ids()

    return V1ResponseBase({
        "status": STATUS_OK,
        "message": "",
        "sessions": session_ids
    })


def _cmd_sessions_destroy(req: V1RequestBase) -> V1ResponseBase:
    session_id = req.session
    existed = SESSIONS_STORAGE.destroy(session_id)

    if not existed:
        raise Exception("The session doesn't exist.")

    return V1ResponseBase({
        "status": STATUS_OK,
        "message": "The session has been removed."
    })


def _resolve_challenge(req: V1RequestBase, method: str) -> ChallengeResolutionT:
    timeout = int(req.maxTimeout) / 1000
    browser = None
    try:
        if req.session:
            session_id = req.session
            ttl = timedelta(minutes=req.session_ttl_minutes) if req.session_ttl_minutes else None
            session, fresh = SESSIONS_STORAGE.get(session_id, ttl)

            if fresh:
                logging.debug(f"new session created to perform the request (session_id={session_id})")
            else:
                logging.debug(f"existing session is used to perform the request (session_id={session_id}, "
                              f"lifetime={str(session.lifetime())}, ttl={str(ttl)})")

            browser = session.browser
        else:
            browser = TabBrowser(req.proxy, host=SESSIONS_STORAGE.host(req.tab)) if req.tab else Browser(req.proxy)
            logging.debug('New instance of the browser has been created to perform the request')
        deadline = Deadline(timeout)
        try:
            return browser.call(lambda b: _evil_logic(req, b, method, deadline), timeout + CALL_GRACE)
        except PlaywrightError:
            if deadline.left() <= 0:
                raise TimeoutError()
            raise
    except TimeoutError:
        raise Exception(f'Error solving the challenge. Timeout after {timeout} seconds.')
    except Exception as e:
        raise Exception('Error solving the challenge. ' + str(e).replace('\n', '\\n'))
    finally:
        if not req.session and browser is not None:
            browser.close()
            logging.debug('A used instance of the browser has been destroyed')


def _transient(page, fn: Callable, default=None):
    """fn's value, or default while the page is navigating: Cloudflare reloads the
    challenge page on its own, and every call into the old document then fails."""
    try:
        return fn()
    except PlaywrightError:
        if page.is_closed():
            raise
        return default


def _wait(deadline: Deadline, condition: Callable[[], bool], timeout: float) -> bool:
    end = min(time.monotonic() + timeout, deadline.at)
    while True:
        if condition():
            return True
        if time.monotonic() >= end:
            deadline.check()
            return False
        time.sleep(0.2)


def _sleep(deadline: Deadline, seconds: float):
    time.sleep(max(min(seconds, deadline.left()), 0))
    deadline.check()


def _title(page) -> Optional[str]:
    return _transient(page, page.title)


def _has(page, selector: str) -> Optional[bool]:
    """None while the page reloads: neither present nor gone."""
    return _transient(page, lambda: page.locator(selector).count() > 0)


def _challenge_gone(page) -> bool:
    title = _title(page)
    if title is None or title in CHALLENGE_TITLES:
        return False
    return all(_has(page, selector) is False for selector in CHALLENGE_SELECTORS)


def _widget_box(page, keys=None) -> Optional[dict]:
    """The Turnstile widget's box on screen, scrolled into view: a real click only lands inside
    the visible area. Its iframe sits in a closed shadow root, out of reach of page scripts, but
    Playwright still sees the frame; the divs around the hidden input are the fallback."""
    row = _input_row(page)
    cloudflare, unnamed = [], []
    for frame in page.frames:
        if not frame.parent_frame:
            continue
        if "challenges.cloudflare.com" in frame.url:
            cloudflare.append(frame)
        # Playwright can still report the frame's url as empty while the widget is already
        # drawn; such a frame counts only inside the hidden input's row, never an ad elsewhere
        elif frame.url in ("", "about:blank") and row:
            unnamed.append(frame)
    for frame in cloudflare + unnamed:
        element = _transient(page, frame.frame_element)
        box = _sized_box(page, element)
        if box and (frame in cloudflare or _inside(box, row[1])):
            return _scrolled_box(page, element, keys)
    if not row:
        return None
    box = _scrolled_box(page, row[0], keys)
    # Camoufox can give the frame neither url nor box (Montana, Pennsylvania); the row is then all
    # there is. The widget is drawn inline, so the site's text-align places it in the row:
    # Montana centres it, Pennsylvania leaves it on the left
    if box and box["width"] > WIDGET_WIDTH:
        align = _transient(page, lambda: row[0].evaluate("e => getComputedStyle(e).textAlign"))
        spare = box["width"] - WIDGET_WIDTH
        shift = spare / 2 if align == "center" else spare if align in ("right", "end") else 0
        box = dict(box, x=box["x"] + shift, width=WIDGET_WIDTH)
    return box


def _input_row(page):
    """The first div around the hidden input sized like a widget, with its box."""
    for depth in (1, 2, 3, 4):
        widget = page.locator(f"{TURNSTILE_SELECTORS[0]} >> xpath=ancestor::div[{depth}]")
        element = _transient(page, lambda: widget.count() and widget.first)
        box = _sized_box(page, element)
        if box:
            return element, box
    return None


def _read_box(page, element) -> Optional[dict]:
    if not element:
        return None
    # a locator waits for its element, an element handle (a frame's) takes no timeout
    if hasattr(element, "first"):
        return _transient(page, lambda: element.bounding_box(timeout=1000))
    return _transient(page, element.bounding_box)


def _sized_box(page, element) -> Optional[dict]:
    box = _read_box(page, element)
    if box and box["width"] > WIDGET_MIN_WIDTH and WIDGET_MIN_HEIGHT < box["height"] < WIDGET_MAX_HEIGHT:
        return box
    return None


def _scrolled_box(page, element, keys=None) -> Optional[dict]:
    if keys is not None and hasattr(keys, "scroll"):
        _wheel_into_view(page, element, keys)
    # no-op once the wheel has brought it in
    _transient(page, lambda: element.scroll_into_view_if_needed(timeout=2000))
    return _read_box(page, element)


def _wheel_into_view(page, element, keys):
    """Turns the real wheel until the widget is well inside the window, as a person scrolls to it;
    a notch's size is not known beforehand, so it is measured from the first turn."""
    view = _transient(page, lambda: page.evaluate(
        "() => [window.mozInnerScreenX, window.mozInnerScreenY, window.devicePixelRatio,"
        " window.innerWidth, window.innerHeight]"))
    if not view:
        return
    left, top, scale, width, height = view
    notch_px = 80.0
    keys.focus(page)
    for _ in range(4):
        box = _read_box(page, element)
        if not box or (box["y"] >= 0 and box["y"] + box["height"] <= height):
            return
        offset = box["y"] + box["height"] / 2 - height * uniform(0.45, 0.65)
        notches = max(1, round(abs(offset) / notch_px))
        px, py = width * uniform(0.3, 0.7), height * uniform(0.3, 0.6)
        keys.scroll(notches, offset > 0, round((left + px) * scale), round((top + py) * scale), notch_px)
        # Firefox animates each notch
        time.sleep(uniform(0.3, 0.5))
        after = _read_box(page, element)
        if after and abs(box["y"] - after["y"]) > 5:
            notch_px = abs(box["y"] - after["y"]) / notches
        logging.debug("Wheel %s notches %s, widget y %s -> %s", notches, "down" if offset > 0 else "up",
                      round(box["y"]), round(after["y"]) if after else None)


def _inside(box: dict, outer: dict, slack: float = 2) -> bool:
    return (box["x"] >= outer["x"] - slack and box["y"] >= outer["y"] - slack and
            box["x"] + box["width"] <= outer["x"] + outer["width"] + slack and
            box["y"] + box["height"] <= outer["y"] + outer["height"] + slack)


def _mouse_press(browser: Browser) -> bool:
    """A real X click on the checkbox: like Playwright's keys, its synthetic mouse never reaches it."""
    page = browser.page
    box = _widget_box(page, browser.keys)
    if box is None:
        return False
    logging.debug("Widget box %s", box)
    _real_click(browser, page, box["x"] + CHECKBOX_INSET + uniform(-3, 3), box["y"] + box["height"] / 2 + uniform(-3, 3))
    return True


def _real_click(browser: Browser, page, x: float, y: float):
    """A click at page point x, y with the real pointer where there is one."""
    if not hasattr(browser.keys, "click"):
        page.mouse.click(x, y)
        return
    # where the page's viewport sits on the screen
    left, top, scale = page.evaluate("() => [window.mozInnerScreenX, window.mozInnerScreenY, window.devicePixelRatio]")
    browser.keys.focus(page)
    browser.keys.click(round((left + x) * scale), round((top + y) * scale))


def _keys_press(browser: Browser, num_tabs: int) -> bool:
    page = browser.page
    if not _reset_focus(page):
        return False
    browser.keys.focus(page)
    for _ in range(num_tabs):
        browser.keys.key("Tab")
        time.sleep(0.1 + uniform(0.02, 0.1))
    time.sleep(0.35 + uniform(0.05, 0.2))
    browser.keys.key("space")
    return True


def _html_handle(page):
    return _transient(page, lambda: page.evaluate_handle("document.documentElement"))


def _is_stale(page, handle) -> bool:
    if handle is None:
        return True
    return _transient(page, lambda: not handle.evaluate("e => e.isConnected"), True)


def _reset_focus(page) -> bool:
    return _transient(page, lambda: page.evaluate("""() => {
        let old = document.getElementById('__focus_helper');
        if (old) old.remove();

        let el = document.createElement('button');
        el.id = '__focus_helper';
        el.style.position = 'fixed';
        el.style.top = '0';
        el.style.left = '0';
        el.style.opacity = '0.01';
        el.style.pointerEvents = 'none';
        document.body.prepend(el);
        el.focus();
        return document.activeElement === el;
    }"""), False)


def click_verify(browser: Browser, deadline: Deadline, num_tabs: int = 1, not_before: float = 0,
                 done: Optional[Callable[[], bool]] = None):
    page = browser.page
    logging.debug("Try to find the Cloudflare verify checkbox...")
    _sleep(deadline, max(5 + uniform(0.1, 0.5), not_before - time.monotonic()))
    mode = browser.click_mode or utils.get_config_click_mode()
    with browser.input_lock:
        if mode == "mouse":
            if _transient(page, lambda: _mouse_press(browser), False):
                logging.debug("Cloudflare verify checkbox clicked with the mouse!")
            else:
                logging.debug("No Turnstile widget box to click yet, the press waits for the next attempt.")
                return
        elif not _keys_press(browser, num_tabs):
            logging.debug("The page is reloading, the press waits for the next attempt.")
            return
        else:
            logging.debug(f"Cloudflare verify checkbox pressed after {num_tabs} tabs!")

    button = page.locator("xpath=//input[@type='button' and @value='Verify you are human']")
    if _transient(page, button.count, 0):
        if _transient(page, lambda: button.first.click(timeout=2000) or True, False):
            logging.debug("The Cloudflare 'Verify you are human' button found and clicked!")
    else:
        logging.debug("The Cloudflare 'Verify you are human' button not found on the page.")

    if _wait(deadline, done or (lambda: _challenge_gone(page)), PRESS_SETTLE_TIMEOUT):
        logging.debug("The press was accepted.")


def _turnstile_value(page) -> Optional[str]:
    token_input = page.locator(TURNSTILE_SELECTORS[0]).first
    return _transient(page, lambda: token_input.input_value(timeout=1000))


def _get_turnstile_token(browser: Browser, deadline: Deadline, tabs: int, not_before: float):
    page = browser.page
    current_value = _turnstile_value(page)
    # widget solved before we got here, it won't change again
    if current_value:
        logging.warning(f"Turnstile token already present before the first click, returning it: {current_value}")
        return current_value
    while True:
        click_verify(browser, deadline, num_tabs=tabs, not_before=not_before,
                     done=lambda: bool(_turnstile_value(page)))
        turnstile_token = _turnstile_value(page)
        if turnstile_token:
            if turnstile_token != current_value:
                logging.info(f"Turnstile token: {turnstile_token}")
                return turnstile_token
        logging.debug(f"Failed to extract token possibly click failed")
        _sleep(deadline, 1)


def _resolve_turnstile_captcha(req: V1RequestBase, browser: Browser, deadline: Deadline):
    page = browser.page
    turnstile_token = None
    if req.tabs_till_verify is not None:
        logging.debug(f'Navigating to... {req.url} in order to pass the turnstile challenge')
        # same "#/" url in a reused session doesn't reload, old token stays
        page.goto("about:blank")
        page.goto(req.url)
        loaded_at = time.monotonic()

        # single-page apps render the widget after load
        turnstile_challenge_found = _wait(
            deadline, lambda: any(_has(page, s) for s in TURNSTILE_SELECTORS), TURNSTILE_WAIT_TIMEOUT)
        if turnstile_challenge_found:
            logging.info("Turnstile challenge detected")
            turnstile_token = _get_turnstile_token(browser, deadline, req.tabs_till_verify,
                                                   loaded_at + FIRST_PRESS_DELAY)
        else:
            logging.debug(f'Turnstile challenge not found')
    return turnstile_token


def _to_playwright_cookie(cookie: dict, url: str) -> dict:
    res = {"name": cookie['name'], "value": cookie['value']}
    if cookie.get('domain'):
        res["domain"] = cookie['domain']
        res["path"] = cookie.get('path', '/')
    else:
        res["url"] = url
    for key in ("secure", "httpOnly"):
        if key in cookie:
            res[key] = cookie[key]
    if cookie.get('expiry'):
        res["expires"] = cookie['expiry']
    if cookie.get('sameSite') in ("Strict", "Lax", "None"):
        res["sameSite"] = cookie['sameSite']
    return res


def _to_selenium_cookie(cookie: dict) -> dict:
    # callers were written against Selenium's get_cookies(): keep its keys
    res = {"name": cookie['name'], "value": cookie['value'], "domain": cookie['domain'],
           "path": cookie['path'], "secure": cookie['secure'], "httpOnly": cookie['httpOnly'],
           "sameSite": cookie['sameSite']}
    if cookie['expires'] > 0:
        res["expiry"] = int(cookie['expires'])
    return res


def _evil_logic(req: V1RequestBase, browser: Browser, method: str, deadline: Deadline) -> ChallengeResolutionT:
    page = browser.page_for_request()
    page.set_default_timeout(deadline.ms())
    res = ChallengeResolutionT({})
    res.status = STATUS_OK
    res.message = ""

    # optionally block resources like images/css/fonts
    disable_media = utils.get_config_disable_media()
    if req.disableMedia is not None:
        disable_media = req.disableMedia
    block_urls = list(req.blockUrls or [])
    if disable_media:
        block_urls += [
            # Images
            "*.png", "*.jpg", "*.jpeg", "*.gif", "*.webp", "*.bmp", "*.svg", "*.ico",
            "*.PNG", "*.JPG", "*.JPEG", "*.GIF", "*.WEBP", "*.BMP", "*.SVG", "*.ICO",
            "*.tiff", "*.tif", "*.jpe", "*.apng", "*.avif", "*.heic", "*.heif",
            "*.TIFF", "*.TIF", "*.JPE", "*.APNG", "*.AVIF", "*.HEIC", "*.HEIF",
            # Stylesheets
            "*.css",
            "*.CSS",
            # Fonts
            "*.woff", "*.woff2", "*.ttf", "*.otf", "*.eot",
            "*.WOFF", "*.WOFF2", "*.TTF", "*.OTF", "*.EOT"
        ]
    # set even when empty: a reused session keeps the previous request's list otherwise
    logging.debug("Blocked URL patterns: %s", block_urls)
    browser.block(block_urls)

    # navigate to the page
    logging.debug(f"Navigating to... {req.url}")
    turnstile_token = None

    if method == "POST":
        _post_request(req, page)
    else:
        if req.tabs_till_verify is None:
            page.goto(req.url)
        else:
            turnstile_token = _resolve_turnstile_captcha(req, browser, deadline)

    # set cookies if required
    if req.cookies is not None and len(req.cookies) > 0:
        logging.debug(f'Setting cookies...')
        # The cookies of those names go first; invisible's engine refuses clear_cookies(name=...)
        names = {cookie['name'] for cookie in req.cookies}
        kept = [c for c in page.context.cookies() if c['name'] not in names]
        page.context.clear_cookies()
        page.context.add_cookies(kept + [_to_playwright_cookie(cookie, page.url) for cookie in req.cookies])
        # reload the page
        if method == 'POST':
            _post_request(req, page)
        else:
            page.goto(req.url)
    loaded_at = time.monotonic()

    # wait for the page
    if utils.get_config_log_html():
        logging.debug(f"Response HTML:\n{_transient(page, page.content)}")
    html_element = _html_handle(page)
    page_title = _title(page)
    while page_title is None:
        _sleep(deadline, 0.25)
        page_title = _title(page)

    # find access denied titles
    for title in ACCESS_DENIED_TITLES:
        if page_title.startswith(title):
            raise Exception('Cloudflare has blocked this request. '
                            'Probably your IP is banned for this site, check in your web browser.')
    # find access denied selectors
    for selector in ACCESS_DENIED_SELECTORS:
        if _has(page, selector):
            raise Exception('Cloudflare has blocked this request. '
                            'Probably your IP is banned for this site, check in your web browser.')

    # find challenge by title
    challenge_found = False
    for title in CHALLENGE_TITLES:
        if title.lower() == page_title.lower():
            challenge_found = True
            logging.info("Challenge detected. Title found: " + page_title)
            break
    if not challenge_found:
        # find challenge by selectors
        for selector in CHALLENGE_SELECTORS:
            if _has(page, selector):
                challenge_found = True
                logging.info("Challenge detected. Selector found: " + selector)
                break

    browser_wait_timeout = utils.get_config_browser_wait_timeout()
    attempt = 0
    while challenge_found:
        while True:
            attempt = attempt + 1
            # wait until the title changes
            gone = True
            for title in CHALLENGE_TITLES:
                logging.debug("Waiting for title (attempt " + str(attempt) + "): " + title)
                if not _wait(deadline, lambda: _title(page) not in (title, None), browser_wait_timeout):
                    gone = False
                    break

            # then wait until all the selectors disappear
            if gone:
                for selector in CHALLENGE_SELECTORS:
                    logging.debug("Waiting for selector (attempt " + str(attempt) + "): " + selector)
                    if not _wait(deadline, lambda: _has(page, selector) is False, browser_wait_timeout):
                        gone = False
                        break

            # all elements not found
            if gone:
                break

            logging.debug("Timeout waiting for selector")

            click_verify(browser, deadline, not_before=loaded_at + FIRST_PRESS_DELAY)

            # update the html (cloudflare reloads the page every 5 s)
            html_element = _html_handle(page)

        # waits until cloudflare redirection ends
        logging.debug("Waiting for redirect")
        if not _wait(deadline, lambda: _is_stale(page, html_element), browser_wait_timeout):
            logging.debug("Timeout waiting for redirect")
        # the page behind the challenge is still parsing: its content would stop mid-<head>
        while _transient(page, lambda: page.wait_for_load_state("load", timeout=deadline.ms()) or True) is None:
            deadline.check()
        # Cloudflare can take the answer and still challenge the next load (it keeps refusing the IP):
        # that page is no solution
        if _title(page) in CHALLENGE_TITLES:
            logging.info("Challenge came back after the redirect")
            html_element = _html_handle(page)
            continue
        break

    if challenge_found:
        logging.info("Challenge solved!")
        res.message = "Challenge solved!"
    else:
        logging.info("Challenge not detected!")
        res.message = "Challenge not detected!"

    challenge_res = ChallengeResolutionResultT({})
    challenge_res.url = page.url
    challenge_res.status = 200  # todo: fix, the solve may span several navigations
    challenge_res.userAgent = browser.user_agent
    challenge_res.turnstile_token = turnstile_token

    if not req.returnOnlyCookies:
        challenge_res.headers = {}  # todo: fix, the solve may span several navigations

        if req.waitInSeconds and req.waitInSeconds > 0:
            logging.info("Waiting " + str(req.waitInSeconds) + " seconds before returning the response...")
            time.sleep(req.waitInSeconds)

        content = _transient(page, page.content)
        while content is None:
            _sleep(deadline, 0.25)
            content = _transient(page, page.content)
        challenge_res.response = content

    if req.returnScreenshot:
        challenge_res.screenshot = base64.b64encode(page.screenshot()).decode()

    # Get cookies after all waits to capture cookies set during JavaScript execution
    challenge_res.cookies = [_to_selenium_cookie(c) for c in page.context.cookies(page.url)]

    res.result = challenge_res
    return res


def _post_request(req: V1RequestBase, page):
    post_form = f'<form id="hackForm" action="{req.url}" method="POST">'
    query_string = req.postData if req.postData and req.postData[0] != '?' else req.postData[1:] if req.postData else ''
    pairs = query_string.split('&')
    for pair in pairs:
        parts = pair.split('=', 1)
        # noinspection PyBroadException
        try:
            name = unquote_plus(parts[0])
        except Exception:
            name = parts[0]
        if name == 'submit':
            continue
        # noinspection PyBroadException
        try:
            value = unquote_plus(parts[1]) if len(parts) > 1 else ''
        except Exception:
            value = parts[1] if len(parts) > 1 else ''
        # the browser form-encodes names and values on submit: quoting them here sent ctl00%2524...
        post_form += f'<input type="text" name="{escape(name)}" value="{escape(value)}"><br>'
    post_form += '</form>'
    html_content = f"""
        <!DOCTYPE html>
        <html>
        <body>
            {post_form}
            <script>document.getElementById('hackForm').submit();</script>
        </body>
        </html>"""
    # the data: page submits itself at once; wait for the form's navigation, not the data: page
    with page.expect_navigation(url=lambda u: not u.startswith("data:")):
        page.goto("data:text/html;charset=utf-8," + quote(html_content))
