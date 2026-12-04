"""Weather refresh: each athlete's home and their races' places (athletes.yaml) to
places, then hourly weather and air quality per place from Open-Meteo, into the
local database for the dashboard. Each place is fetched once per run.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from readiness.sources.openmeteo import (
    FORECAST_DAYS,
    PAST_DAYS_FIRST,
    OpenMeteoApi,
    find_place,
    race_place,
    sync_place,
)
from readiness.storage.db import Database

if TYPE_CHECKING:
    import httpx

    from readiness.config import AthletesConfig, Settings

log = logging.getLogger(__name__)


@dataclass
class WeatherRefresh:
    places: int = 0
    hours: int = 0
    not_found: list[str] = field(default_factory=list)  # place names Open-Meteo did not know
    no_home: list[str] = field(default_factory=list)  # athletes without a home place
    errors: list[str] = field(default_factory=list)


def refresh(
    settings: Settings,
    db: Database,
    config: AthletesConfig,
    http: httpx.Client,
    now: datetime,
    sleep: Callable[[float], None] = time.sleep,
) -> WeatherRefresh:
    key = settings.open_meteo_api_key
    api = OpenMeteoApi(http, key.get_secret_value() if key else None, sleep=sleep)
    out = WeatherRefresh()
    fetch: set[str] = set()

    def link(athlete_id: str, kind: str, ref: str, place) -> str | None:
        found = find_place(db, api, place, now)
        if found is None:
            out.not_found.append(str(place))
            return None
        db.upsert(
            "weather_link",
            [
                {
                    "athlete_id": athlete_id,
                    "kind": kind,
                    "ref": ref,
                    "place_key": found[0],
                    "label": found[1],
                }
            ],
        )
        return found[0]

    for a in config.athletes:
        today = now.astimezone(a.tz).date()
        db.con.execute("DELETE FROM weather_link WHERE athlete_id = ?", [a.id])
        try:
            if a.home is None:
                out.no_home.append(a.display_name)
            elif (k := link(a.id, "home", "", a.home)) is not None:
                fetch.add(k)
            if not config.race_places:
                continue
            races = db.query(
                "SELECT event_id, name, date FROM intervals_race WHERE athlete_id = ? "
                "AND date >= ? ORDER BY date",
                [a.id, today - timedelta(days=PAST_DAYS_FIRST)],
            )
            for r in races:
                place = race_place(r["name"], config.race_places)
                if place is None:
                    continue
                k = link(a.id, "race", str(r["event_id"]), place)
                if k is not None and r["date"] <= today + timedelta(days=FORECAST_DAYS - 1):
                    fetch.add(k)
        except Exception as exc:
            log.exception("weather places for %s failed", a.id)
            out.errors.append(f"{a.display_name}: {exc}")

    for k in sorted(fetch):
        try:
            out.hours += sync_place(db, api, k, now)
            out.places += 1
        except Exception as exc:
            log.exception("weather for %s failed", k)
            out.errors.append(f"weather for a place: {exc}")
    out.not_found = sorted(set(out.not_found))
    return out
