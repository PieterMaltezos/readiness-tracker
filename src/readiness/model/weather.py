"""Weather for a training session or race, from the stored Open-Meteo hours.

A window (start to end, the athlete's local time) is summed up: temperature
range, feels-like, rain, wind and gusts, air quality, and flags (hot, cold, wet,
windy, poor air) by the thresholds in rules.yaml. Context only: it never changes
the daily status.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from readiness.config import WeatherRules
from readiness.storage.db import Database

WMO = {  # code: (icon, text), from the Open-Meteo docs
    0: ("☀️", "clear"),
    1: ("🌤️", "mainly clear"),
    2: ("⛅", "partly cloudy"),
    3: ("☁️", "overcast"),
    45: ("🌫️", "fog"),
    48: ("🌫️", "rime fog"),
    51: ("🌦️", "light drizzle"),
    53: ("🌦️", "drizzle"),
    55: ("🌧️", "dense drizzle"),
    56: ("🌧️", "freezing drizzle"),
    57: ("🌧️", "freezing drizzle"),
    61: ("🌧️", "light rain"),
    63: ("🌧️", "rain"),
    65: ("🌧️", "heavy rain"),
    66: ("🌧️", "freezing rain"),
    67: ("🌧️", "freezing rain"),
    71: ("🌨️", "light snow"),
    73: ("🌨️", "snow"),
    75: ("🌨️", "heavy snow"),
    77: ("🌨️", "snow grains"),
    80: ("🌦️", "showers"),
    81: ("🌧️", "showers"),
    82: ("⛈️", "violent showers"),
    85: ("🌨️", "snow showers"),
    86: ("🌨️", "snow showers"),
    95: ("⛈️", "thunderstorm"),
    96: ("⛈️", "thunderstorm, hail"),
    99: ("⛈️", "thunderstorm, hail"),
}
COMPASS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]


def compass(deg: float | None) -> str:
    return "" if deg is None else COMPASS[round(deg / 45) % 8]


def aqi_text(aqi: float | None) -> str | None:
    if aqi is None:
        return None
    for top, text in (
        (20, "good"),
        (40, "fair"),
        (60, "moderate"),
        (80, "poor"),
        (100, "very poor"),
    ):
        if aqi < top:
            return text
    return "extremely poor"


@dataclass
class Conditions:
    label: str  # the place
    start: datetime
    end: datetime
    hours: list[dict] = field(default_factory=list)  # weather_hour rows in the window

    def _vals(self, col: str) -> list[float]:
        return [h[col] for h in self.hours if h.get(col) is not None]

    def _max(self, col: str) -> float | None:
        v = self._vals(col)
        return max(v) if v else None

    def _min(self, col: str) -> float | None:
        v = self._vals(col)
        return min(v) if v else None

    @property
    def temp(self) -> tuple[float, float] | None:
        lo, hi = self._min("temp_c"), self._max("temp_c")
        return None if lo is None else (lo, hi)

    @property
    def feels(self) -> tuple[float, float] | None:
        lo, hi = self._min("feels_c"), self._max("feels_c")
        return None if lo is None else (lo, hi)

    @property
    def rain_mm(self) -> float:
        return sum(self._vals("precip_mm"))

    @property
    def rain_pct(self) -> float | None:
        return self._max("precip_pct")

    @property
    def wind_kmh(self) -> float | None:
        v = self._vals("wind_kmh")
        return sum(v) / len(v) if v else None

    @property
    def gust_kmh(self) -> float | None:
        return self._max("gust_kmh")

    @property
    def wind_dir(self) -> float | None:
        """Mean wind direction (degrees), weighted by wind speed."""
        x = y = 0.0
        for h in self.hours:
            if h.get("wind_dir") is None or not h.get("wind_kmh"):
                continue
            r = math.radians(h["wind_dir"])
            x += h["wind_kmh"] * math.sin(r)
            y += h["wind_kmh"] * math.cos(r)
        return None if x == y == 0 else math.degrees(math.atan2(x, y)) % 360

    @property
    def aqi(self) -> float | None:
        return self._max("aqi")

    @property
    def code(self) -> int | None:
        """The most severe WMO code in the window (codes rise with severity)."""
        v = self._vals("code")
        return int(max(v)) if v else None

    @property
    def icon(self) -> str:
        return WMO.get(self.code, ("🌡️", ""))[0]

    @property
    def sky(self) -> str:
        return WMO.get(self.code, ("", "unknown"))[1]

    def wet(self, rules: WeatherRules) -> bool:
        return self.rain_mm >= rules.wet_mm or (self.rain_pct or 0) >= rules.wet_chance_pct

    def flags(self, rules: WeatherRules) -> list[str]:
        out = []
        feels = self.feels
        if feels and feels[1] >= rules.very_hot_c:
            out.append("very hot")
        elif feels and feels[1] >= rules.hot_c:
            out.append("hot")
        if feels and feels[0] <= rules.cold_c:
            out.append("cold")
        if self.wet(rules):
            out.append("wet")
        if (self.gust_kmh or 0) >= rules.windy_gust_kmh:
            out.append("windy")
        if (self.aqi or 0) >= rules.poor_air_aqi:
            out.append("poor air")
        return out

    @property
    def text(self) -> str:
        """'☁️ 8–11 °C, feels 5 °C · rain 70%, 2.1 mm · wind 25 km/h SW, gusts 45 · air fair'"""
        parts = []
        t, f = self.temp, self.feels
        if t is not None:
            temp = f"{t[0]:.0f} °C" if round(t[0]) == round(t[1]) else f"{t[0]:.0f}–{t[1]:.0f} °C"
            if f is not None and f[0] <= t[0] - 2:
                temp += f", feels {f[0]:.0f} °C"
            elif f is not None and f[1] >= t[1] + 2:
                temp += f", feels {f[1]:.0f} °C"
            parts.append(f"{self.icon} {temp}")
        rain = []
        if self.rain_pct is not None:
            rain.append(f"{self.rain_pct:.0f}%")
        if self.rain_mm >= 0.1:
            rain.append(f"{self.rain_mm:.1f} mm")
        if rain:
            parts.append("rain " + ", ".join(rain))
        if self.wind_kmh is not None:
            wind = f"wind {self.wind_kmh:.0f} km/h {compass(self.wind_dir)}".rstrip()
            if self.gust_kmh is not None:
                wind += f", gusts {self.gust_kmh:.0f}"
            parts.append(wind)
        if (a := aqi_text(self.aqi)) is not None:
            parts.append(f"air {a}")
        return " · ".join(parts) or "no weather data"

    @property
    def short(self) -> str:
        """For tables: '🌧️ 11° 70%'."""
        t = self.temp
        if t is None:
            return "–"
        rain = "" if self.rain_pct is None else f" {self.rain_pct:.0f}%"
        return f"{self.icon} {t[1]:.0f}°{rain}"


# --- database ---------------------------------------------------------------------------


def place_of(db: Database, athlete_id: str, kind: str, ref: str = "") -> tuple[str, str] | None:
    rows = db.query(
        "SELECT place_key, label FROM weather_link WHERE athlete_id = ? AND kind = ? AND ref = ?",
        [athlete_id, kind, ref],
    )
    return (rows[0]["place_key"], rows[0]["label"]) if rows else None


def conditions(
    db: Database, place: tuple[str, str], start: datetime, end: datetime
) -> Conditions | None:
    """The hours stamped after start up to and including end: rain and gusts are for
    the preceding hour, so 10:00-12:00 is the 11:00 and 12:00 rows. None when none
    are stored."""
    rows = db.query(
        "SELECT * FROM weather_hour WHERE place_key = ? AND time > ? AND time <= ? ORDER BY time",
        [place[0], start.astimezone(UTC), end.astimezone(UTC)],
    )
    return Conditions(place[1], start, end, rows) if rows else None


def window(day: date, start, minutes: float, tz: ZoneInfo) -> tuple[datetime, datetime]:
    s = datetime.combine(day, start, tz)
    return s, s + timedelta(minutes=max(minutes, 60))


def session_weather(
    db: Database,
    athlete_id: str,
    day: date,
    minutes: float | None,
    tz: ZoneInfo,
    rules: WeatherRules,
) -> Conditions | None:
    """Weather at the athlete's home for a day's training: from session_start, for
    the planned minutes (or session_minutes when none are planned)."""
    place = place_of(db, athlete_id, "home")
    if place is None:
        return None
    return conditions(
        db, place, *window(day, rules.session_start, minutes or rules.session_minutes, tz)
    )


def race_weather(
    db: Database, athlete_id: str, event_id: int, day: date, tz: ZoneInfo, rules: WeatherRules
) -> tuple[str | None, Conditions | None]:
    """(place label, conditions) for a race. A label without conditions: the place is
    known but the race is beyond the forecast or too long ago."""
    place = place_of(db, athlete_id, "race", str(event_id))
    if place is None:
        return None, None
    return place[1], conditions(db, place, *window(day, rules.race_start, rules.race_minutes, tz))


def has_weather(db: Database) -> bool:
    return bool(db.query("SELECT 1 FROM weather_link LIMIT 1"))
