"""The morning job: sync, wait for today's recovery, compute the status, publish
the note. Safe to run more than once a day: everything is idempotent.

    uv run readiness morning                 # all athletes in athletes.yaml
    uv run readiness morning --athlete me
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx

from readiness.config import (
    Athlete,
    NotifierKind,
    PlanSourceKind,
    RecoverySourceKind,
    Rules,
    Settings,
)
from readiness.model.rules import Readiness, Status, evaluate
from readiness.notify.base import DailyNote
from readiness.notify.intervals_note import IntervalsNoteNotifier
from readiness.sources import registry
from readiness.sources import trainingpeaks as tp
from readiness.sources.intervals import IntervalsApi, IntervalsIngest
from readiness.sources.whoop import TokenStore, WhoopAuth, WhoopClient, WhoopIngest
from readiness.storage.db import Database

log = logging.getLogger(__name__)


class JobError(RuntimeError):
    pass


@dataclass
class AthleteRun:
    athlete_id: str
    status: str | None = None
    note_event_id: int | None = None
    waited_min: float = 0.0
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


@contextlib.contextmanager
def single_instance(lock_path: Path) -> Iterator[None]:
    """Refuse to start while another morning job runs (e.g. a manual run at 7:00)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise JobError("another morning job is already running") from exc
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _today_pending(r: Readiness) -> bool:
    """Insufficient only because today's recovery is missing or not scored yet."""
    return r.status is Status.INSUFFICIENT and any(x.check == "today" for x in r.reasons)


class MorningJob:
    def __init__(
        self,
        settings: Settings,
        rules: Rules,
        db: Database,
        http: httpx.Client,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self.rules = rules
        self.db = db
        self.http = http
        self.now = now
        self.sleep = sleep

    # --- pieces -------------------------------------------------------------------

    def _whoop(self, athlete: Athlete) -> WhoopIngest:
        s = self.settings
        if not (s.whoop_client_id and s.whoop_client_secret):
            raise JobError("WHOOP client id and secret are not set")
        auth = WhoopAuth(
            s.whoop_client_id.get_secret_value(),
            s.whoop_client_secret.get_secret_value(),
            s.whoop_redirect_uri,
            TokenStore.for_athlete(s.data_dir, athlete.id),
            self.http,
        )
        return WhoopIngest(
            self.db,
            WhoopClient(auth, self.http, sleep=self.sleep),
            athlete.id,
            athlete.tz,
            now=self.now,
        )

    def _intervals(self, athlete: Athlete) -> IntervalsIngest:
        key = self.settings.intervals_api_key
        icu_id = athlete.intervals_id()
        if key is None or icu_id is None:
            raise JobError("intervals.icu API key or athlete id is not set")
        api = IntervalsApi(key.get_secret_value(), self.http, sleep=self.sleep)
        return IntervalsIngest(self.db, api, athlete.id, icu_id, athlete.tz, now=self.now)

    def _evaluate(self, athlete: Athlete, today: date) -> Readiness:
        h = self.rules.history
        lookback = timedelta(days=h.baseline_days + h.recent_days + 3)
        days = registry.recovery_days(self.db, athlete, today - lookback, today)
        has = registry.has_recovery(athlete)
        return evaluate(athlete.id, today, days, self.rules, athlete.sleep_need_hours, has)

    def _notifier(self, athlete: Athlete) -> IntervalsNoteNotifier | None:
        if athlete.notifier is not NotifierKind.INTERVALS_NOTE:
            return None
        key = self.settings.intervals_api_key
        icu_id = athlete.intervals_id()
        if key is None or icu_id is None:
            raise JobError("intervals.icu API key or athlete id is not set")
        return IntervalsNoteNotifier(
            self.db, key.get_secret_value(), icu_id, self.http, sleep=self.sleep
        )

    # --- run ------------------------------------------------------------------------

    def run_athlete(self, athlete: Athlete) -> AthleteRun:
        run = AthleteRun(athlete.id)
        today = self.now().astimezone(athlete.tz).date()
        # resync(): fetch recovery again while waiting for today's to arrive
        resync: Callable[[], object] | None = None
        if athlete.recovery_source is RecoverySourceKind.WHOOP:
            try:
                whoop = self._whoop(athlete)
                whoop.sync()
                resync = lambda: whoop.sync(overlap_days=1)  # noqa: E731
            except Exception as exc:  # report and carry on: the plan may still sync
                run.errors.append(f"WHOOP sync: {exc}")
        elif athlete.recovery_source is RecoverySourceKind.INTERVALS:
            try:
                icu = self._intervals(athlete)
                icu.sync_wellness()
                resync = lambda: icu.sync_wellness(overlap_days=1)  # noqa: E731
            except Exception as exc:
                run.errors.append(f"intervals.icu wellness sync: {exc}")

        # Training load (fitness, fatigue, hours) for anyone with an intervals.icu id.
        if athlete.intervals_id() and self.settings.intervals_api_key:
            try:
                icu_load = self._intervals(athlete)
                if athlete.recovery_source is not RecoverySourceKind.INTERVALS:
                    icu_load.sync_wellness()
                icu_load.sync_activities()
                icu_load.sync_messages()
                icu_load.sync_health()
            except Exception as exc:
                run.errors.append(f"intervals.icu load sync: {exc}")
            try:
                self._intervals(athlete).sync_power()
            except Exception as exc:
                run.errors.append(f"intervals.icu power sync: {exc}")
            try:
                done, left = self._intervals(athlete).sync_fatigue(self.rules.fatigue.after_kj)
                if left:
                    log.info("%s: fatigued power for %d rides, %d next run", athlete.id, done, left)
            except Exception as exc:
                run.errors.append(f"intervals.icu fatigued power sync: {exc}")
            try:
                self._intervals(athlete).sync_season()
            except Exception as exc:
                run.errors.append(f"intervals.icu season sync: {exc}")

        if athlete.plan_source is PlanSourceKind.TRAININGPEAKS_ICS:
            try:
                url = athlete.secret("tp_ics_url")
                if url is None:
                    raise JobError("TrainingPeaks feed URL is not set")
                tp.store_feed(
                    self.db,
                    athlete.id,
                    tp.fetch_feed(url.get_secret_value(), self.http, sleep=self.sleep),
                    athlete.tz,
                    now=self.now(),
                )
            except Exception as exc:
                run.errors.append(f"TrainingPeaks sync: {exc}")
        elif athlete.plan_source is PlanSourceKind.INTERVALS:
            try:
                self._intervals(athlete).sync_plan()
            except Exception as exc:
                run.errors.append(f"intervals.icu plan sync: {exc}")

        # Wait for today's recovery to be scored, re-syncing each round.
        r = self._evaluate(athlete, today)
        poll = self.settings.morning_poll_minutes
        deadline = self.settings.morning_wait_minutes
        while resync is not None and _today_pending(r) and run.waited_min + poll <= deadline:
            log.info("%s: recovery not scored yet, checking again in %d min", athlete.id, poll)
            self.sleep(poll * 60)
            run.waited_min += poll
            try:
                resync()
            except Exception as exc:
                run.errors.append(f"recovery sync while waiting: {exc}")
                break
            r = self._evaluate(athlete, today)

        run.status = r.status.value
        self.db.upsert("daily_readiness", [{**r.to_row(), "computed_at": self.now()}])

        try:
            notifier = self._notifier(athlete)
            if notifier is not None:
                note = DailyNote(
                    athlete_id=athlete.id,
                    date=today,
                    status=r.status.value,
                    reasons=r.reason_texts(include_ok=False) or r.reason_texts(),
                    rule_version=r.rule_version,
                )
                run.note_event_id = notifier.publish(note)
        except Exception as exc:
            run.errors.append(f"intervals.icu note: {exc}")
        return run
