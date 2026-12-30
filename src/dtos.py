
STATUS_OK = "ok"
STATUS_ERROR = "error"


class ChallengeResolutionResultT:
    url: str = None
    status: int = None
    headers: list = None
    response: str = None
    cookies: list = None
    userAgent: str = None
    screenshot: str | None = None
    turnstile_token: str = None

    def __init__(self, _dict):
        self.__dict__.update(_dict)


class ChallengeResolutionT:
    status: str = None
    message: str = None
    result: ChallengeResolutionResultT = None

    def __init__(self, _dict):
        self.__dict__.update(_dict)
        if self.result is not None:
            self.result = ChallengeResolutionResultT(self.result)


class V1RequestBase(object):
    # V1RequestBase
    cmd: str = None
    cookies: list = None
    maxTimeout: int = None
    proxy: dict = None
    session: str = None
    session_ttl_minutes: int = None
    # Experimental: a session whose browser can hold tabs (tabs.py)
    tabs: bool = None
    # Experimental: a tabs session to open this one in, as a tab of its browser
    tab: str = None
    # Experimental: run "mw:" scripts in the page's own world (request.turnstile needs it)
    main_world: bool = None
    page_requests: int = None
    # sessions.create: how this session presses the Turnstile checkbox (keys or mouse)
    clickMode: str = None
    headers: list = None  # deprecated v2.0.0, not used
    userAgent: str = None  # deprecated v2.0.0, not used

    # V1Request
    url: str = None
    postData: str = None
    returnOnlyCookies: bool = None
    returnScreenshot: bool = None
    download: bool = None   # deprecated v2.0.0, not used
    returnRawHtml: bool = None  # deprecated v2.0.0, not used
    waitInSeconds: int = None
    # Optional resource blocking flag (blocks images, CSS, and fonts)
    disableMedia: bool = None
    # Optional URL patterns blocked through CDP, e.g. a site's in-page bot-detection script
    blockUrls: list = None
    # Optional when you've got a turnstile captcha that needs to be clicked after X number of Tab presses
    tabs_till_verify : int = None
    # request.turnstile: the site's Turnstile key, rendered again in the session's open page
    sitekey: str = None
    # request.turnstile: the site's own cData and action, which its server can check in the token
    cdata: str = None
    action: str = None
    # request.turnstile: press the widget with the session's real click when it waits for a person
    press: bool = None

    def __init__(self, _dict):
        self.__dict__.update(_dict)


class V1ResponseBase(object):
    # V1ResponseBase
    status: str = None
    message: str = None
    session: str = None
    sessions: list[str] = None
    startTimestamp: int = None
    endTimestamp: int = None
    version: str = None

    # V1ResponseSolution
    solution: ChallengeResolutionResultT = None

    # hidden vars
    __error_500__: bool = False

    def __init__(self, _dict):
        self.__dict__.update(_dict)
        if self.solution is not None:
            self.solution = ChallengeResolutionResultT(self.solution)


class IndexResponse(object):
    msg: str = None
    version: str = None
    userAgent: str = None

    def __init__(self, _dict):
        self.__dict__.update(_dict)


class HealthResponse(object):
    status: str = None

    def __init__(self, _dict):
        self.__dict__.update(_dict)
