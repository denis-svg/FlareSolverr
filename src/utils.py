import json
import os

FLARESOLVERR_VERSION = None
PLATFORM_VERSION = None
USER_AGENT = None


def get_config_log_html() -> bool:
    return os.environ.get('LOG_HTML', 'false').lower() == 'true'


def get_config_headless() -> bool:
    return os.environ.get('HEADLESS', 'true').lower() == 'true'


def get_config_disable_media() -> bool:
    return os.environ.get('DISABLE_MEDIA', 'false').lower() == 'true'


def get_config_browser_wait_timeout() -> int:
    return int(os.environ.get('BROWSER_WAIT_TIMEOUT', 1))


CLICK_MODES = ('keys', 'mouse')


def click_mode(value: str, name: str) -> str:
    """keys: Tab+Space; mouse: a click on the widget's box."""
    mode = value.lower()
    if mode not in CLICK_MODES:
        raise Exception("%s must be keys or mouse, not %r" % (name, value))
    return mode


def get_config_click_mode() -> str:
    """The sidecar's default, for sessions created without clickMode and requests without a session."""
    return click_mode(os.environ.get('CLICK_MODE', 'keys'), 'CLICK_MODE')


def get_config_geoip() -> bool:
    return os.environ.get('GEOIP', 'true').lower() == 'true'


def get_flaresolverr_version() -> str:
    global FLARESOLVERR_VERSION
    if FLARESOLVERR_VERSION is not None:
        return FLARESOLVERR_VERSION

    package_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, 'package.json')
    if not os.path.isfile(package_path):
        package_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'package.json')
    with open(package_path) as f:
        FLARESOLVERR_VERSION = json.loads(f.read())['version']
        return FLARESOLVERR_VERSION


def get_current_platform() -> str:
    global PLATFORM_VERSION
    if PLATFORM_VERSION is not None:
        return PLATFORM_VERSION
    PLATFORM_VERSION = os.name
    return PLATFORM_VERSION


def get_camoufox_path() -> str:
    from camoufox.pkgman import launch_path
    return launch_path()


def get_camoufox_version() -> str:
    from camoufox.pkgman import installed_verstr
    return installed_verstr()


def get_user_agent() -> str:
    """The User-Agent of a probe browser. Camoufox picks a fingerprint per browser, so a
    solution carries the User-Agent of the browser that solved it, not this one."""
    global USER_AGENT
    if USER_AGENT is not None:
        return USER_AGENT
    from browser import Browser
    browser = Browser()
    try:
        USER_AGENT = browser.user_agent
        return USER_AGENT
    finally:
        browser.close()


def object_to_dict(_object):
    json_dict = json.loads(json.dumps(_object, default=lambda o: o.__dict__))
    # remove hidden fields
    return {k: v for k, v in json_dict.items() if not k.startswith('__')}
