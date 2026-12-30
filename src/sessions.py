import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional, Tuple
from uuid import uuid1

from browser import BROWSER_ENGINE, Browser
from tabs import TabBrowser


@dataclass
class Session:
    session_id: str
    browser: Browser
    created_at: datetime
    proxy: Optional[dict] = None
    tabs: bool = False
    tab_of: Optional[str] = None
    main_world: bool = False
    click_mode: Optional[str] = None

    def lifetime(self) -> timedelta:
        return datetime.now() - self.created_at


class SessionsStorage:
    """SessionsStorage creates, stores and process all the sessions"""

    def __init__(self):
        self.sessions = {}

    def create(self, session_id: Optional[str] = None, proxy: Optional[dict] = None,
               force_new: Optional[bool] = False, tabs: bool = False,
               tab: Optional[str] = None, main_world: bool = False,
               page_requests: Optional[int] = None, click_mode: Optional[str] = None) -> Tuple[Session, bool]:
        """create creates new instance of the browser if necessary,
        assign defined (or newly generated) session_id to the instance
        and returns the session object. If a new session has been created
        second argument is set to True.

        Note: The function is idempotent, so in case if session_id
        already exists in the storage a new browser won't be created
        and existing session will be returned. Second argument defines if
        new session has been created (True) or an existing one was used (False).
        """
        session_id = session_id or str(uuid1())

        if force_new:
            self.destroy(session_id)

        if self.exists(session_id):
            return self.sessions[session_id], False

        if (tab or tabs) and BROWSER_ENGINE != "camoufox":
            raise Exception("Tab sessions need BROWSER_ENGINE=camoufox.")
        if tab:
            browser = TabBrowser(proxy, host=self.host(tab))
        elif tabs:
            browser = TabBrowser(proxy, main_world=main_world)
        else:
            browser = Browser(proxy, main_world=main_world)
        if page_requests is not None:
            browser.page_requests = page_requests
        browser.click_mode = click_mode
        created_at = datetime.now()
        session = Session(session_id, browser, created_at, proxy, bool(tabs), tab, browser.main_world, click_mode)

        self.sessions[session_id] = session

        return session, True

    def host(self, session_id: str) -> TabBrowser:
        """The browser a tab opens in: the given session's, which must be a tabs session or a tab."""
        if not self.exists(session_id):
            raise Exception(f"The session to open the tab in doesn't exist: {session_id}")
        browser = self.sessions[session_id].browser
        if not isinstance(browser, TabBrowser):
            raise Exception(f"The session {session_id} can't hold tabs: create it with \"tabs\": true.")
        return browser

    def exists(self, session_id: str) -> bool:
        return session_id in self.sessions

    def destroy(self, session_id: str) -> bool:
        """destroy closes the browser and removes session from the storage.
        The function is noop if session_id doesn't exist.
        The function returns True if session was found and destroyed,
        and False if session_id wasn't found.
        """
        if not self.exists(session_id):
            return False

        session = self.sessions.pop(session_id)
        session.browser.close()
        return True

    def get(self, session_id: str, ttl: Optional[timedelta] = None) -> Tuple[Session, bool]:
        # Never create a missing session here: request.get carries no proxy, so a session lost
        # to a restart would come back as a proxy-less browser and the caller would not know.
        if not self.exists(session_id):
            raise Exception("The session doesn't exist.")
        session = self.sessions[session_id]

        if ttl is not None and session.lifetime() > ttl:
            logging.debug(f'session\'s lifetime has expired, so the session is recreated (session_id={session_id})')
            tab = session.tab_of if session.tab_of and self.exists(session.tab_of) else None
            return self.create(session_id, proxy=session.proxy, force_new=True, tabs=session.tabs, tab=tab,
                               main_world=session.main_world, page_requests=session.browser.page_requests,
                               click_mode=session.click_mode)

        return session, False

    def session_ids(self) -> list[str]:
        return list(self.sessions.keys())
