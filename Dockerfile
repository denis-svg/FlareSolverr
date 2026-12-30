FROM python:3.11-slim-bookworm

WORKDIR /app

# xdotool sends the real key presses that Cloudflare's checkbox accepts; each browser
# gets its own Xvfb screen. The GTK/X libraries are what Camoufox (Firefox) loads.
RUN apt-get update \
    && apt-get install -y --no-install-recommends xvfb xdotool dumb-init procps curl ca-certificates \
        libgtk-3-0 libdbus-glib-1-2 libxt6 libx11-xcb1 libasound2 libpci3 libegl1 fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --home-dir /app --shell /bin/sh flaresolverr \
    && chown -R flaresolverr:flaresolverr . \
    && mkdir /config \
    && chown flaresolverr:flaresolverr /config

VOLUME /config

COPY requirements.txt .
RUN pip install -r requirements.txt \
    && rm -rf /root/.cache \
    && chown -R flaresolverr:flaresolverr "$(python -c 'import camoufox, os; print(os.path.dirname(camoufox.__file__))')"

USER flaresolverr
# The browser claims Linux or Windows (CAMOUFOX_OS in browser.py), never macOS, so the Mac-only
# fonts are never shown. Removed in the same layer as the fetch, or the image would keep them.
RUN python -m camoufox fetch \
    && rm -rf /app/.cache/camoufox/fonts/M
# BROWSER_ENGINE=invisible: its Firefox and GeoIP database (~1 GB)
RUN python -m invisible_playwright fetch

COPY src .
COPY package.json ../

EXPOSE 8191
EXPOSE 8192

ENTRYPOINT ["/usr/bin/dumb-init", "--"]
CMD ["/usr/local/bin/python", "-u", "/app/flaresolverr.py"]
