"""Fetches vessel data from MarineTraffic's JSON endpoints (the same ones the vessel page calls).

Every request is deliberate: the HTML page is loaded once per session (not per ship),
particulars that never change are fetched only when due, port lookups are skipped for
ports we already store, and a block or rate limit is never retried on the spot.
"""
import random
import secrets
import time
from http import HTTPStatus

from curl_cffi import requests

BASE = "https://www.marinetraffic.com"
VESSEL_ENDPOINTS = ("general", "summary", "position", "voyage")
# Particulars that rarely change; fetched only when the stored copy is due for a refresh.
STATIC_ENDPOINTS = ("general", "summary")
BLOCK_STATUSES = (403, 429, 503)
MAX_RETRY_AFTER = 600


def status_text(status):
    try:
        return f"HTTP {status} {HTTPStatus(status).phrase}"
    except ValueError:
        return f"HTTP {status}"


class ScrapeError(Exception):
    """A failed scrape. `status` is the HTTP status when there was one; `kind` says what went wrong."""

    def __init__(self, message, status=None, kind="error"):
        super().__init__(message)
        self.status = status
        self.kind = kind


class BlockedError(ScrapeError):
    """MarineTraffic refused us (403/429/503) or answered with a challenge page instead of JSON."""

    def __init__(self, message, status=None, kind="blocked", retry_after=None):
        super().__init__(message, status, kind)
        self.retry_after = retry_after


def _retry_after(headers):
    try:
        seconds = float(headers.get("retry-after"))
    except (TypeError, ValueError):
        return None
    return min(max(seconds, 0), MAX_RETRY_AFTER)


class MarineTrafficClient:
    def __init__(self, retries=2, backoff=5.0, timeout=30, proxy=None, sleep=time.sleep):
        self.retries = retries
        self.backoff = backoff
        self.timeout = timeout
        self.proxy = proxy
        self._sleep = sleep
        self.requests_made = 0
        self._failed_ports = set()
        self.session = None
        self.new_session()

    def new_session(self):
        """Starts a fresh browser-like session; the next request loads the HTML page again."""
        if self.session is not None:
            self.session.close()
        # Chrome TLS fingerprint impersonation is what gets us past Cloudflare.
        proxies = None
        if self.proxy:
            # "{session}" becomes a fresh id per session: sticky-session proxies keep one exit IP
            # per id, so the cookies from the page load stay valid for the whole batch.
            url = self.proxy.replace("{session}", secrets.token_hex(6))
            proxies = {"http": url, "https": url}
        self.session = requests.Session(impersonate="chrome", proxies=proxies)
        self._warmed = False

    def close(self):
        if self.session is not None:
            self.session.close()
            self.session = None

    def _get(self, url, **kwargs):
        self.requests_made += 1
        return self.session.get(url, timeout=self.timeout, **kwargs)

    def _warm_up(self, ship_id):
        """Loads one vessel page per session so it carries Cloudflare cookies, like a real visit."""
        if self._warmed:
            return
        r = self._get(self._page_url(ship_id))
        if r.status_code in BLOCK_STATUSES:
            raise BlockedError(
                f"vessel page: {status_text(r.status_code)}", r.status_code,
                retry_after=_retry_after(r.headers),
            )
        self._warmed = True

    @staticmethod
    def _page_url(ship_id):
        return f"{BASE}/en/ais/details/ships/shipid:{ship_id}"

    def _get_json(self, path, ship_id):
        headers = {
            "Accept": "application/json, text/plain, */*",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": self._page_url(ship_id),
        }
        last = None
        for attempt in range(1, self.retries + 1):
            try:
                self._warm_up(ship_id)
                r = self._get(BASE + path, headers=headers)
            except BlockedError:
                raise
            except Exception as e:  # network errors
                last = ScrapeError(f"{path}: network error {e!r}", kind="network")
            else:
                status = r.status_code
                content_type = r.headers.get("content-type", "")
                if status == 200 and "json" in content_type:
                    try:
                        return r.json()
                    except ValueError:
                        last = ScrapeError(f"{path}: HTTP 200 with invalid JSON", 200, "invalid_json")
                elif status == 200:
                    # A Cloudflare challenge page comes back as 200 HTML, not as an error status.
                    raise BlockedError(
                        f"{path}: HTTP 200 but {content_type or 'no content type'} instead of JSON "
                        "(challenge page)", 200, "challenge",
                    )
                elif status == 404:
                    raise ScrapeError(f"{path}: {status_text(404)} (wrong ship id?)", 404, "not_found")
                elif status in BLOCK_STATUSES:
                    # Never retried here: the caller cools down and starts a new session.
                    kind = "rate_limited" if status == 429 else "blocked"
                    raise BlockedError(
                        f"{path}: {status_text(status)} ({kind.replace('_', ' ')})", status, kind,
                        retry_after=_retry_after(r.headers),
                    )
                elif 400 <= status < 500 and status != 408:
                    raise ScrapeError(f"{path}: {status_text(status)}", status, "client_error")
                else:
                    last = ScrapeError(f"{path}: {status_text(status)}", status, "server_error")
            if attempt < self.retries:
                self._sleep(self.backoff * attempt + random.uniform(0, 2))
        raise ScrapeError(f"{last} (after {self.retries} attempts)", last.status, last.kind)

    def get_port(self, port_id, ship_id):
        return self._get_json(f"/en/ports/{port_id}/general", ship_id)

    def fetch_vessel(self, ship_id, static=True, known_ports=()):
        """Returns {'general':..., 'summary':..., 'position':..., 'voyage':..., 'ports': {...}}.

        With `static=False` only the position and voyage are requested ('general' and
        'summary' come back as None). Ports in `known_ports` are not looked up again.
        """
        data = {"general": None, "summary": None}
        for ep in VESSEL_ENDPOINTS:
            if not static and ep in STATIC_ENDPOINTS:
                continue
            data[ep] = self._get_json(f"/en/vessels/{ship_id}/{ep}", ship_id)
            self._sleep(random.uniform(0.5, 1.5))
        if static and (not isinstance(data["general"], dict) or not data["general"]):
            raise ScrapeError(f"/en/vessels/{ship_id}/general: empty response", 200, "empty")
        voyage = data["voyage"] if isinstance(data["voyage"], dict) else {}
        ports = {}
        for key in ("departurePortId", "arrivalPortId", "previousDeparturePortId"):
            pid = voyage.get(key)
            if pid is None or pid in known_ports or pid in ports or pid in self._failed_ports:
                continue
            try:
                ports[pid] = self.get_port(pid, ship_id)
            except BlockedError:
                raise
            except ScrapeError:
                self._failed_ports.add(pid)
                ports[pid] = None
            self._sleep(random.uniform(0.5, 1.5))
        data["ports"] = ports
        return data
