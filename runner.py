"""One scheduled scrape run: sync the watch list, scrape every ship once, exit.

Started by the systemd timer twice a day (~09:00 and ~17:00 IST). A run:
  1. takes the run lock, so a manual run and a timer run never overlap,
  2. syncs the watch list: ships chem-os flags `my_ship` (in shipwithid) and
     every ship in mainshipdata,
  3. scrapes the ships that are due — my-ships first — in batches of BATCH_SIZE,
     with a 3-8s pause between ships and BATCH_GAP_SECONDS between batches. Each
     batch starts a fresh MarineTraffic session. Ships scraped in the last
     SKIP_RECENT_HOURS, and stationary ships scraped in the last
     STATIONARY_SKIP_HOURS, are left out,
  4. stops early if MarineTraffic blocks MAX_CONSECUTIVE_BLOCKS ships in a row
     (cooling down BLOCK_COOLDOWN_SECONDS after each block), if MAX_RUN_MINUTES or
     MAX_REQUESTS_PER_RUN is reached, or on SIGTERM (after the current ship).

Every attempt is recorded in scrape_log; `python main.py status` summarises them.
"""
import logging
import random
import threading
import time
from dataclasses import dataclass, field

import psycopg2

from scraper import BlockedError, MarineTrafficClient, ScrapeError

log = logging.getLogger("tracker.run")

BETWEEN_SHIPS = (3, 8)
BATCH_GAP_JITTER = (0.75, 1.25)


def make_client(settings):
    return MarineTrafficClient(timeout=settings.scraper_timeout, proxy=settings.scraper_proxy)


@dataclass
class RunResult:
    total: int = 0
    ok: int = 0
    failed: int = 0
    requests: int = 0
    stopped_early: str | None = None
    failed_ships: list = field(default_factory=list)

    @property
    def success(self):
        return self.stopped_early is None and self.failed == 0


class Runner:
    def __init__(self, store, settings, stop=None, client_factory=make_client):
        self.store = store
        self.settings = settings
        self.stop = stop or threading.Event()
        self._client_factory = client_factory
        self._client = None
        self._consecutive_blocks = 0
        self._cooldown = None
        self._static_due = set()
        self._known_ports = set()

    def _requests_made(self):
        return getattr(self._client, "requests_made", 0)

    def run(self, ship_ids=None):
        """Runs once. Returns a RunResult, or None if another run holds the lock.

        `ship_ids` limits the run to those ships (for manual runs); otherwise the
        watch list is synced and every ship due in this run is scraped.
        """
        lock = self.store.try_run_lock()
        if lock is None:
            return None
        s = self.settings
        started = time.monotonic()
        result = RunResult()
        try:
            if ship_ids is None:
                if s.sync_my_ships:
                    self._sync()
                ship_ids = self.store.ships_to_scrape(
                    s.skip_recent_hours, s.stationary_skip_hours, s.stationary_speed_knots
                )
            result.total = len(ship_ids)
            self._static_due = self.store.static_due(ship_ids, s.static_refresh_hours)
            self._known_ports = self.store.known_port_ids()
            batches = -(-len(ship_ids) // s.batch_size)
            log.info(
                "Run starting: %d ship(s) to scrape in %d batch(es) of up to %d; "
                "particulars needed for %d, %d port(s) already known",
                result.total, batches, s.batch_size, len(self._static_due), len(self._known_ports),
            )

            deadline = started + s.max_run_minutes * 60
            for i, ship_id in enumerate(ship_ids):
                if self.stop.is_set():
                    result.stopped_early = "shutdown requested"
                    break
                if time.monotonic() > deadline:
                    result.stopped_early = f"reached MAX_RUN_MINUTES ({s.max_run_minutes})"
                    break
                if self._requests_made() >= s.max_requests_per_run:
                    result.stopped_early = f"reached MAX_REQUESTS_PER_RUN ({s.max_requests_per_run})"
                    break
                if self.scrape_one(ship_id):
                    result.ok += 1
                else:
                    result.failed += 1
                    result.failed_ships.append(ship_id)
                if self._consecutive_blocks >= s.max_consecutive_blocks:
                    result.stopped_early = (
                        f"blocked by MarineTraffic on {self._consecutive_blocks} ships in a row"
                    )
                    break
                if i == len(ship_ids) - 1:
                    break
                if self._cooldown is not None:
                    log.warning("Cooling down for %ds, then continuing with a fresh session", self._cooldown)
                    self.stop.wait(self._cooldown)
                    self._client.new_session()
                elif (i + 1) % s.batch_size == 0:
                    gap = s.batch_gap_seconds * random.uniform(*BATCH_GAP_JITTER)
                    log.info(
                        "Batch %d/%d done (%d requests so far); next batch in %.0fs",
                        (i + 1) // s.batch_size, batches, self._requests_made(), gap,
                    )
                    self.stop.wait(gap)
                    self._client.new_session()
                else:
                    self.stop.wait(random.uniform(*BETWEEN_SHIPS))
        finally:
            result.requests = self._requests_made()
            if self._client is not None:
                self._client.close()
                self._client = None
            lock.close()

        minutes = (time.monotonic() - started) / 60
        skipped = result.total - result.ok - result.failed
        if result.stopped_early:
            log.error(
                "Run stopped early (%s): %d ok, %d failed, %d not attempted, %d requests, %.1f min",
                result.stopped_early, result.ok, result.failed, skipped, result.requests, minutes,
            )
        else:
            log.info("Run finished: %d/%d ok, %d requests, %.1f min", result.ok, result.total, result.requests, minutes)
        if result.failed_ships:
            log.warning("Failed ships: %s", result.failed_ships)
        return result

    def scrape_one(self, ship_id):
        """Scrapes and stores one ship. Returns True on success; failures go to scrape_log."""
        if self._client is None:
            self._client = self._client_factory(self.settings)
        started = time.monotonic()
        self._cooldown = None
        try:
            data = self._client.fetch_vessel(
                ship_id, static=ship_id in self._static_due, known_ports=self._known_ports
            )
            new_pos = self.store.save(ship_id, data)
        except BlockedError as e:
            self._consecutive_blocks += 1
            self._cooldown = max(e.retry_after or 0, self.settings.block_cooldown_seconds)
            log.warning("%s blocked (%d in a row): %s", ship_id, self._consecutive_blocks, e)
            self.store.log_error(ship_id, e)
            return False
        except ScrapeError as e:
            self._consecutive_blocks = 0
            log.error("%s failed: %s", ship_id, e)
            self.store.log_error(ship_id, e)
            return False
        except psycopg2.Error:
            raise
        except Exception as e:
            log.exception("%s failed unexpectedly", ship_id)
            self.store.log_error(ship_id, e)
            return False
        self._consecutive_blocks = 0
        self._static_due.discard(ship_id)
        self._known_ports.update(pid for pid, port in data["ports"].items() if port)
        p = data["position"] or {}
        log.info(
            "%s %s | %s | lat=%s lon=%s spd=%s | %s | %.1fs",
            ship_id, (data["general"] or {}).get("name") or "-",
            p.get("navigationalStatus"), p.get("lat"), p.get("lon"), p.get("speed"),
            "NEW position" if new_pos else "position unchanged", time.monotonic() - started,
        )
        return True

    def _sync(self):
        r = self.store.sync_ships(self.settings.my_ships_table)
        table = self.settings.my_ships_table
        if r["added"] is None:
            log.warning("Table %s not found; only mainshipdata ships are tracked", table)
        if r["added"]:
            log.info("Added %d new my-ship(s) from %s: %s", len(r["added"]), table, r["added"])
        if r["promoted"]:
            log.info("%d tracked ship(s) became my-ships: %s", len(r["promoted"]), r["promoted"])
        if r["demoted"]:
            log.info("%d ship(s) are no longer my-ships", r["demoted"])
        if r["backfilled"]:
            log.info("Added %d ship(s) from mainshipdata to the watch list", len(r["backfilled"]))
