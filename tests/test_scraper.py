import pytest

import scraper
from scraper import BlockedError, MarineTrafficClient, ScrapeError


class FakeResponse:
    def __init__(self, status, body=None, content_type="application/json", headers=None):
        self.status_code = status
        self._body = body
        self.headers = {"content-type": content_type, **(headers or {})}

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class FakeSession:
    """Returns queued responses for API paths; HTML warm-up requests always succeed."""

    instances = []
    urls = []

    def __init__(self, routes):
        self.routes = routes
        self.closed = False
        FakeSession.instances.append(self)

    def get(self, url, headers=None, timeout=None):
        FakeSession.urls.append(url)
        if "/ais/details/" in url:
            return FakeResponse(200, content_type="text/html")
        path = url.replace(scraper.BASE, "")
        queue = self.routes[path]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def close(self):
        self.closed = True


@pytest.fixture
def make_client(monkeypatch):
    def factory(routes):
        FakeSession.instances = []
        FakeSession.urls = []
        monkeypatch.setattr(scraper.requests, "Session", lambda **kw: FakeSession(routes))
        return MarineTrafficClient(retries=2, backoff=0, sleep=lambda s: None)
    return factory


def vessel_routes(ship_id, voyage=None):
    base = f"/en/vessels/{ship_id}"
    return {
        f"{base}/general": [FakeResponse(200, {"name": "ALPHA"})],
        f"{base}/summary": [FakeResponse(200, {})],
        f"{base}/position": [FakeResponse(200, {"lat": 1})],
        f"{base}/voyage": [FakeResponse(200, voyage or {})],
    }


def test_fetch_vessel_with_ports(make_client):
    routes = vessel_routes(7, {"departurePortId": 10, "arrivalPortId": 11})
    routes["/en/ports/10/general"] = [FakeResponse(200, {"name": "A"})]
    routes["/en/ports/11/general"] = [FakeResponse(404)]
    data = make_client(routes).fetch_vessel(7)
    assert data["general"]["name"] == "ALPHA"
    assert data["ports"] == {10: {"name": "A"}, 11: None}


def test_known_ports_and_particulars_are_not_requested(make_client):
    routes = vessel_routes(7, {"departurePortId": 10, "arrivalPortId": 11})
    routes["/en/ports/11/general"] = [FakeResponse(200, {"name": "B"})]
    client = make_client(routes)
    data = client.fetch_vessel(7, static=False, known_ports={10})
    assert data["general"] is None and data["summary"] is None
    assert data["ports"] == {11: {"name": "B"}}
    # vessel page + position + voyage + one port
    assert client.requests_made == 4
    assert not any("/general" in u and "/vessels/" in u or "/summary" in u for u in FakeSession.urls)


def test_page_is_loaded_once_per_session_not_per_ship(make_client):
    routes = {**vessel_routes(7), **vessel_routes(8)}
    client = make_client(routes)
    client.fetch_vessel(7)
    client.fetch_vessel(8)
    pages = [u for u in FakeSession.urls if "/ais/details/" in u]
    assert len(pages) == 1
    client.new_session()
    client.fetch_vessel(8)
    assert len([u for u in FakeSession.urls if "/ais/details/" in u]) == 2


def test_proxy_session_placeholder_changes_per_session_and_stays_fixed_within_one(monkeypatch):
    seen = []
    monkeypatch.setattr(scraper.requests, "Session", lambda **kw: seen.append(kw["proxies"]) or FakeSession({}))
    client = MarineTrafficClient(proxy="http://u-session-{session}:p@host:8080")
    client.new_session()
    urls = [p["https"] for p in seen]
    assert all("{session}" not in u for u in urls)
    assert urls[0] != urls[1]
    assert seen[0]["http"] == seen[0]["https"]


def test_proxy_without_placeholder_is_used_unchanged(monkeypatch):
    seen = []
    monkeypatch.setattr(scraper.requests, "Session", lambda **kw: seen.append(kw["proxies"]) or FakeSession({}))
    MarineTrafficClient(proxy="http://u:p@host:8080")
    assert seen == [{"http": "http://u:p@host:8080", "https": "http://u:p@host:8080"}]


def test_failed_port_is_not_requested_again(make_client):
    routes = vessel_routes(7, {"departurePortId": 10})
    routes["/en/ports/10/general"] = [FakeResponse(404)]
    client = make_client(routes)
    client.fetch_vessel(7)
    before = client.requests_made
    client.fetch_vessel(7, static=False)
    assert client.requests_made - before == 2  # position + voyage, no port retry


def test_404_is_not_retried_and_reports_status(make_client):
    routes = vessel_routes(7)
    routes["/en/vessels/7/general"] = [FakeResponse(404)]
    with pytest.raises(ScrapeError, match="HTTP 404 Not Found") as exc:
        make_client(routes).fetch_vessel(7)
    assert (exc.value.status, exc.value.kind) == (404, "not_found")
    assert len([u for u in FakeSession.urls if u.endswith("/general")]) == 1


def test_transient_error_then_success(make_client):
    routes = vessel_routes(7)
    routes["/en/vessels/7/general"] = [FakeResponse(500), FakeResponse(200, {"name": "ALPHA"})]
    assert make_client(routes).fetch_vessel(7)["general"]["name"] == "ALPHA"


def test_persistent_server_error_reports_status_and_attempts(make_client):
    routes = vessel_routes(7)
    routes["/en/vessels/7/general"] = [FakeResponse(502)]
    with pytest.raises(ScrapeError, match=r"HTTP 502 Bad Gateway.*after 2 attempts") as exc:
        make_client(routes).fetch_vessel(7)
    assert (exc.value.status, exc.value.kind) == (502, "server_error")
    assert not isinstance(exc.value, BlockedError)


def test_block_is_never_retried(make_client):
    routes = vessel_routes(7)
    routes["/en/vessels/7/general"] = [FakeResponse(403)]
    client = make_client(routes)
    with pytest.raises(BlockedError, match="HTTP 403 Forbidden") as exc:
        client.fetch_vessel(7)
    assert (exc.value.status, exc.value.kind) == (403, "blocked")
    assert client.requests_made == 2  # vessel page + one API call, no retry


def test_rate_limit_reports_retry_after(make_client):
    routes = vessel_routes(7)
    routes["/en/vessels/7/general"] = [FakeResponse(429, headers={"retry-after": "90"})]
    with pytest.raises(BlockedError) as exc:
        make_client(routes).fetch_vessel(7)
    assert (exc.value.status, exc.value.kind, exc.value.retry_after) == (429, "rate_limited", 90)


def test_html_with_status_200_is_a_challenge_block(make_client):
    routes = vessel_routes(7)
    routes["/en/vessels/7/general"] = [FakeResponse(200, content_type="text/html; charset=UTF-8")]
    client = make_client(routes)
    with pytest.raises(BlockedError, match="HTTP 200 but text/html") as exc:
        client.fetch_vessel(7)
    assert (exc.value.status, exc.value.kind) == (200, "challenge")
    assert client.requests_made == 2


def test_invalid_json_is_retried(make_client):
    routes = vessel_routes(7)
    routes["/en/vessels/7/general"] = [FakeResponse(200, ValueError("bad")), FakeResponse(200, {"name": "ALPHA"})]
    assert make_client(routes).fetch_vessel(7)["general"]["name"] == "ALPHA"


def test_empty_general_is_an_error(make_client):
    routes = vessel_routes(7)
    routes["/en/vessels/7/general"] = [FakeResponse(200, {})]
    with pytest.raises(ScrapeError, match="empty"):
        make_client(routes).fetch_vessel(7)
