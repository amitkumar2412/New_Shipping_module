import threading
from dataclasses import replace

import pytest

import runner as runner_module
from conftest import FakeClient, vessel_payload
from runner import Runner
from scraper import BlockedError, ScrapeError


@pytest.fixture(autouse=True)
def no_pauses(monkeypatch):
    monkeypatch.setattr(runner_module, "BETWEEN_SHIPS", (0, 0))


def make_runner(store, settings, client):
    return Runner(store, settings, stop=threading.Event(), client_factory=lambda _s: client)


def test_run_syncs_and_scrapes_my_ships_first(store, settings, shipwithid):
    store.upsert_mainshipdata({"vessel_ship_id": 10, "vessel_name": "FROM INVENTORY"})
    shipwithid(20, "MINE")
    client = FakeClient()
    result = make_runner(store, settings, client).run()
    assert client.calls == [20, 10]
    assert (result.total, result.ok, result.failed, result.success) == (2, 2, 0, True)
    assert store.latest(20)["vessel"]["name"] == "TEST VESSEL"
    assert client.closed


def test_second_run_soon_after_skips_scraped_ships(store, settings):
    store.add_ship(1)
    make_runner(store, settings, FakeClient()).run()
    client = FakeClient()
    assert make_runner(store, settings, client).run().total == 0
    assert client.calls == []


def test_failures_are_logged_and_run_continues(store, settings):
    for sid in (1, 2, 3):
        store.add_ship(sid)
    client = FakeClient({2: ScrapeError("404")})
    result = make_runner(store, settings, client).run()
    assert client.calls == [1, 2, 3]
    assert (result.ok, result.failed, result.failed_ships) == (2, 1, [2])
    assert result.stopped_early is None
    assert store.scrape_status(2)["last_attempt"]["ok"] == 0


def test_run_stops_after_consecutive_blocks(store, settings):
    for sid in (1, 2, 3, 4, 5):
        store.add_ship(sid)
    client = FakeClient({sid: BlockedError("403") for sid in (1, 2, 3, 4, 5)})
    result = make_runner(store, replace(settings, max_consecutive_blocks=3), client).run()
    assert client.calls == [1, 2, 3]
    assert "blocked" in result.stopped_early


def test_run_stops_at_max_duration(store, settings, monkeypatch):
    for sid in (1, 2, 3):
        store.add_ship(sid)
    clock = iter([0, 0, 11 * 60, 11 * 60, 11 * 60])
    monkeypatch.setattr(runner_module.time, "monotonic", lambda: next(clock, 11 * 60))
    client = FakeClient()
    result = make_runner(store, replace(settings, max_run_minutes=10), client).run()
    assert client.calls == [1]
    assert "MAX_RUN_MINUTES" in result.stopped_early


def test_run_refuses_while_another_run_holds_lock(store, settings):
    store.add_ship(1)
    held = store.try_run_lock()
    try:
        client = FakeClient()
        assert make_runner(store, settings, client).run() is None
        assert client.calls == []
    finally:
        held.close()


def test_shutdown_finishes_current_ship_then_stops(store, settings):
    for sid in (1, 2, 3):
        store.add_ship(sid)
    r = None

    class StopAfterFirst(FakeClient):
        def fetch_vessel(self, ship_id, **kwargs):
            data = super().fetch_vessel(ship_id, **kwargs)
            r.stop.set()
            return data

    client = StopAfterFirst()
    r = make_runner(store, settings, client)
    result = r.run()
    assert client.calls == [1]
    assert result.ok == 1 and result.stopped_early == "shutdown requested"


def test_manual_run_for_specific_ships(store, settings, shipwithid):
    shipwithid(20, "MINE")
    client = FakeClient()
    result = make_runner(store, settings, client).run(ship_ids=[99])
    assert client.calls == [99]
    assert result.ok == 1
    assert store.active_ships() == []  # manual run doesn't sync the watch list


def test_ships_are_scraped_in_batches_with_a_fresh_session_each(store, settings):
    for sid in (1, 2, 3, 4, 5):
        store.add_ship(sid)
    client = FakeClient()
    result = make_runner(store, replace(settings, batch_size=2), client).run()
    assert client.calls == [1, 2, 3, 4, 5]
    assert result.ok == 5 and result.requests == 10
    assert client.sessions == 3  # initial session + one per batch boundary (after ship 2 and 4)


def test_batch_gap_is_waited_between_batches(store, settings, monkeypatch):
    for sid in (1, 2, 3):
        store.add_ship(sid)
    waits = []
    r = make_runner(store, replace(settings, batch_size=2, batch_gap_seconds=240), FakeClient())
    monkeypatch.setattr(r.stop, "wait", lambda t=None: waits.append(t) or False)
    r.run()
    assert waits[0] == 0  # between ships 1 and 2 (BETWEEN_SHIPS patched to 0)
    assert 180 <= waits[1] <= 300  # the batch gap, jittered +-25%
    assert len(waits) == 2


def test_block_cools_down_and_continues_with_a_fresh_session(store, settings, monkeypatch):
    for sid in (1, 2):
        store.add_ship(sid)
    waits = []
    client = FakeClient({1: BlockedError("HTTP 429", 429, "rate_limited", retry_after=90)})
    r = make_runner(store, replace(settings, block_cooldown_seconds=30), client)
    monkeypatch.setattr(r.stop, "wait", lambda t=None: waits.append(t) or False)
    result = r.run()
    assert waits == [90]  # Retry-After wins over the 30s default
    assert client.sessions == 2
    assert (result.ok, result.failed) == (1, 1)
    assert store.run_summary(24)["failure_kinds"] == [{"kind": "rate_limited", "http_status": 429, "n": 1}]


def test_run_stops_at_request_budget(store, settings):
    for sid in (1, 2, 3, 4):
        store.add_ship(sid)
    client = FakeClient()
    result = make_runner(store, replace(settings, max_requests_per_run=4), client).run()
    assert client.calls == [1, 2]
    assert "MAX_REQUESTS_PER_RUN" in result.stopped_early


def test_particulars_and_known_ports_are_only_fetched_when_needed(store, settings):
    first, second = FakeClient(), FakeClient()
    make_runner(store, settings, first).run(ship_ids=[99])
    make_runner(store, settings, second).run(ship_ids=[99])
    assert first.static_calls == {99: True} and first.known_ports_seen == [set()]
    assert second.static_calls == {99: False} and second.known_ports_seen == [{1, 2}]
    # port names still land on the voyage although the ports weren't fetched again
    voyage = store.latest(99)["voyage"]
    assert (voyage["departure_port_name"], voyage["arrival_port_name"]) == ("MUMBAI", "SINGAPORE")
    assert store.latest(99)["vessel"]["name"] == "TEST VESSEL"


def test_particulars_are_refreshed_when_stale(store, settings):
    make_runner(store, settings, FakeClient()).run(ship_ids=[99])
    with store.db.transaction() as cur:
        cur.execute("UPDATE vessels SET updated_at = '2020-01-01T00:00:00+00:00' WHERE ship_id = 99")
    client = FakeClient()
    make_runner(store, settings, client).run(ship_ids=[99])
    assert client.static_calls == {99: True}


def test_stationary_ships_are_scraped_less_often_but_my_ships_always(store, settings, shipwithid):
    shipwithid(3, "MINE")
    store.add_ship(1)
    store.add_ship(2)
    parked = {sid: vessel_payload(sid) for sid in (2, 3)}
    for payload in parked.values():
        payload["position"] = {**payload["position"], "speed": 0.1}
    make_runner(store, settings, FakeClient(parked)).run()

    again = FakeClient()
    result = make_runner(store, replace(settings, skip_recent_hours=0), again).run()
    assert again.calls == [3, 1]  # parked ship 2 skipped; moving ship 1 and my-ship 3 scraped
    assert result.total == 2
    off = FakeClient()
    make_runner(store, replace(settings, skip_recent_hours=0, stationary_skip_hours=0), off).run()
    assert sorted(off.calls) == [1, 2, 3]
