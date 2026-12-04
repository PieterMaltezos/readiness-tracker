"""Open-Meteo: weather forecast, recent weather, air quality and place lookup.

Endpoints (checked against open-meteo.com/en/docs on 2026-12-04):

- GET https://api.open-meteo.com/v1/forecast?latitude&longitude&hourly=...
      &timeformat=unixtime&past_days (0-92)&forecast_days (0-16)
      -> {"hourly": {"time": [unix s], "<variable>": [...]}, "utc_offset_seconds", ...}
      Variables: temperature_2m, apparent_temperature, relative_humidity_2m (instant),
      precipitation (mm, preceding hour sum), precipitation_probability (%, preceding
      hour), weather_code (WMO), wind_speed_10m, wind_gusts_10m (km/h, gusts: max of
      the preceding hour), wind_direction_10m (degrees).
- GET https://air-quality-api.open-meteo.com/v1/air-quality, same shape;
      forecast_days 0-7, past_days 0-92; european_aqi, pm2_5.
- GET https://geocoding-api.open-meteo.com/v1/search?name&count&language&format=json
      -> {"results": [{name, latitude, longitude, country, ...}]}; no match: no
      "results" key.
- Errors: HTTP 400 with {"error": true, "reason": "..."}. 429 when a limit is hit
  (the reason says which, e.g. "Daily API request limit exceeded").

Terms: the free API is for non-commercial use only (under 10,000 calls a day),
data under CC BY 4.0, so the dashboard credits Open-Meteo. With a commercial plan
the key goes in READINESS_OPEN_METEO_API_KEY and the customer- servers are used.

Privacy: only rounded coordinates (0.1 degree, about 10 km) and the place names
written in athletes.yaml are sent; never names, ids or anything else.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

import httpx

from readiness.storage.db import Database

log = logging.getLogger(__name__)

FORECAST = "https://{p}api.open-meteo.com/v1/forecast"
AIR = "https://{p}air-quality-api.open-meteo.com/v1/air-quality"
GEOCODE = "https://{p}geocoding-api.open-meteo.com/v1/search"

HOURLY = {  # Open-Meteo variable: our column
    "temperature_2m": "temp_c",
    "apparent_temperature": "feels_c",
    "relative_humidity_2m": "humidity",
    "precipitation": "precip_mm",
    "precipitation_probability": "precip_pct",
    "weather_code": "code",
    "wind_speed_10m": "wind_kmh",
    "wind_gusts_10m": "gust_kmh",
    "wind_direction_10m": "wind_dir",
}
AIR_HOURLY = {"european_aqi": "aqi", "pm2_5": "pm2_5"}
FORECAST_DAYS = 16
AIR_FORECAST_DAYS = 7
PAST_DAYS_FIRST = 92  # the first fetch for a place reaches back this far
PAST_DAYS = 2
ROUND = 1  # decimals of a degree sent: 0.1 degree, about 10 km
GEOCODE_RETRY_DAYS = 7  # a place name that was not found is looked up again after this


class OpenMeteoError(RuntimeError):
    pass


def place_key(lat: float, lon: float) -> str:
    return f"{round(lat, ROUND):.{ROUND}f},{round(lon, ROUND):.{ROUND}f}"


def key_coords(key: str) -> tuple[float, float]:
    lat, lon = key.split(",")
    return float(lat), float(lon)


class OpenMeteoApi:
    def __init__(
        self,
        http: httpx.Client,
        api_key: str | None = None,
        sleep: Callable[[float], None] = time.sleep,
        retries: int = 3,
    ) -> None:
        self.http, self.api_key, self.sleep, self.retries = http, api_key, sleep, retries

    def _url(self, template: str) -> str:
        return template.format(p="customer-" if self.api_key else "")

    def get(self, template: str, what: str, **params) -> dict:
        if self.api_key:
            params["apikey"] = self.api_key
        last = ""
        for i in range(self.retries):
            try:
                r = self.http.get(self._url(template), params=params, timeout=30)
            except httpx.HTTPError as exc:
                last = type(exc).__name__
                self.sleep(2.0 * (i + 1))
                continue
            if r.status_code == 200:
                body = r.json()
                if not isinstance(body, dict):
                    raise OpenMeteoError(f"{what}: unexpected answer")
                return body
            reason = _reason(r)
            if r.status_code == 429 and not any(w in reason for w in ("Daily", "Hourly")):
                last = f"HTTP 429 {reason}".strip()
                self.sleep(60.0)  # the per-minute limit
                continue
            if r.status_code >= 500:
                last = f"HTTP {r.status_code}"
                self.sleep(2.0 * (i + 1))
                continue
            raise OpenMeteoError(f"{what}: HTTP {r.status_code} {reason}".strip())
        raise OpenMeteoError(f"{what}: {last}")

    def hourly(self, lat: float, lon: float, past_days: int) -> dict:
        return self.get(
            FORECAST,
            "read weather",
            latitude=round(lat, ROUND),
            longitude=round(lon, ROUND),
            hourly=",".join(HOURLY),
            timeformat="unixtime",
            past_days=past_days,
            forecast_days=FORECAST_DAYS,
        )

    def air(self, lat: float, lon: float, past_days: int) -> dict:
        return self.get(
            AIR,
            "read air quality",
            latitude=round(lat, ROUND),
            longitude=round(lon, ROUND),
            hourly=",".join(AIR_HOURLY),
            timeformat="unixtime",
            past_days=past_days,
            forecast_days=AIR_FORECAST_DAYS,
        )

    def geocode(self, name: str) -> dict | None:
        """The best match for a place name, or None."""
        body = self.get(GEOCODE, "find place", name=name, count=1, language="en", format="json")
        results = body.get("results") or []
        return results[0] if results else None


def _reason(r: httpx.Response) -> str:
    try:
        body = r.json()
    except ValueError:
        return ""
    return str(body.get("reason") or "")[:200] if isinstance(body, dict) else ""


# --- parsing ----------------------------------------------------------------------------


def parse_hours(body: dict, columns: dict[str, str]) -> dict[datetime, dict]:
    """{UTC hour: {column: value}} from an hourly answer (timeformat=unixtime)."""
    h = body.get("hourly") or {}
    times = h.get("time") or []
    out: dict[datetime, dict] = {}
    for i, t in enumerate(times):
        if not isinstance(t, int | float):
            continue
        row = {}
        for var, col in columns.items():
            vals = h.get(var) or []
            v = vals[i] if i < len(vals) else None
            row[col] = None if not isinstance(v, int | float) else float(v)
        out[datetime.fromtimestamp(t, UTC)] = row
    return out


# --- sync -------------------------------------------------------------------------------


def find_place(
    db: Database, api: OpenMeteoApi, place: str | tuple[float, float], now: datetime
) -> tuple[str, str] | None:
    """(place_key, label) for a place from athletes.yaml; names are looked up once."""
    if isinstance(place, tuple | list):
        lat, lon = place
        return place_key(lat, lon), f"{lat:.2f}, {lon:.2f}"
    rows = db.query("SELECT * FROM weather_place WHERE query = ?", [place])
    fresh = rows and (rows[0]["name"] or now - rows[0]["found_at"] < timedelta(GEOCODE_RETRY_DAYS))
    if not fresh:
        hit = api.geocode(place)
        db.upsert(
            "weather_place",
            [
                {
                    "query": place,
                    "name": hit and hit.get("name"),
                    "country": hit and hit.get("country"),
                    "lat": hit and hit.get("latitude"),
                    "lon": hit and hit.get("longitude"),
                    "found_at": now,
                }
            ],
        )
        rows = db.query("SELECT * FROM weather_place WHERE query = ?", [place])
    r = rows[0]
    if r["name"] is None or r["lat"] is None:
        return None
    label = r["name"] + (f", {r['country']}" if r["country"] else "")
    return place_key(r["lat"], r["lon"]), label


def sync_place(db: Database, api: OpenMeteoApi, key: str, now: datetime) -> int:
    """Weather and air quality for one place. Returns the hours stored. Air quality
    that fails is logged; the weather is still stored, keeping earlier AQI."""
    lat, lon = key_coords(key)
    has = db.query("SELECT 1 FROM weather_hour WHERE place_key = ? LIMIT 1", [key])
    past = PAST_DAYS if has else PAST_DAYS_FIRST
    hours = parse_hours(api.hourly(lat, lon, past), HOURLY)
    try:
        air = parse_hours(api.air(lat, lon, past), AIR_HOURLY)
    except OpenMeteoError as exc:
        log.warning("air quality for %s: %s", key, exc)
        air = {
            r["time"]: {"aqi": r["aqi"], "pm2_5": r["pm2_5"]}
            for r in db.query(
                "SELECT time, aqi, pm2_5 FROM weather_hour WHERE place_key = ?", [key]
            )
        }
    rows = [
        {
            "place_key": key,
            "time": t,
            **v,
            "aqi": air.get(t, {}).get("aqi"),
            "pm2_5": air.get(t, {}).get("pm2_5"),
            "fetched_at": now,
        }
        for t, v in hours.items()
    ]
    db.upsert("weather_hour", rows)
    return len(rows)


def race_place(name: str | None, places: dict) -> str | tuple[float, float] | None:
    """The place for a race: the first race_places entry whose key is in its name."""
    low = (name or "").lower()
    for part, place in places.items():
        if part.lower() in low:
            return place
    return None


def races_in_reach(db: Database, athlete_id: str, today: date) -> list[dict]:
    """Races with weather to get: from PAST_DAYS_FIRST back to FORECAST_DAYS ahead."""
    return db.query(
        "SELECT event_id, name, date FROM intervals_race WHERE athlete_id = ? "
        "AND date BETWEEN ? AND ? ORDER BY date",
        [
            athlete_id,
            today - timedelta(days=PAST_DAYS_FIRST),
            today + timedelta(days=FORECAST_DAYS - 1),
        ],
    )
