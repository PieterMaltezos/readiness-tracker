"""Weather: Open-Meteo client, places, storage, conditions per window and the dashboard."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import ValidationError

from readiness.config import Athlete, AthletesConfig, Settings, WeatherRules
from readiness.model.weather import Conditions, compass, race_weather, session_weather
from readiness.sources.openmeteo import (
    HOURLY,
    OpenMeteoApi,
    OpenMeteoError,
    find_place,
    parse_hours,
    place_key,
    race_place,
    sync_place,
)
from readiness.storage.db import Database
from readiness.weather import refresh

NOW = datetime(2026, 12, 4, 6, tzinfo=UTC)
BXL = ZoneInfo("Europe/Brussels")
RULES = WeatherRules()


class FakeMeteo:
    """Answers like Open-Meteo: hourly data from 00:00 UTC past_days ago, for 2 days
    ahead; places from a small gazetteer."""

    PLACES = {"gent": ("Ghent", "Belgium", 51.05, 3.71667)}

    def __init__(self):
        self.calls: list[httpx.Request] = []
        self.fail: dict[str, httpx.Response] = {}  # host part: response
        self.temp = 10.0

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        for part, resp in self.fail.items():
            if part in request.url.host:
                return resp
        p = request.url.params
        if request.url.path == "/v1/search":
            hit = self.PLACES.get(p["name"].split(",")[0].strip().lower())
            if hit is None:
                return httpx.Response(200, json={"generationtime_ms": 0.1})
            name, country, lat, lon = hit
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"name": name, "country": country, "latitude": lat, "longitude": lon}
                    ]
                },
            )
        if p.get("hourly") is None or "tempeture" in p["hourly"]:
            return httpx.Response(400, json={"error": True, "reason": "bad variable"})
        start = datetime(2026, 12, 4, tzinfo=UTC) - timedelta(days=int(p.get("past_days", 0)))
        days = int(p.get("past_days", 0)) + 2
        times = [int((start + timedelta(hours=i)).timestamp()) for i in range(24 * days)]
        hourly = {"time": times}
        for var in p["hourly"].split(","):
            hourly[var] = [self._value(var, t) for t in times]
        return httpx.Response(200, json={"utc_offset_seconds": 0, "hourly": hourly})

    def _value(self, var, t):
        hour = datetime.fromtimestamp(t, UTC).hour
        return {
            "temperature_2m": self.temp + (hour >= 12),
            "apparent_temperature": self.temp - 3,
            "relative_humidity_2m": 80,
            "precipitation": 0.3 if 9 <= hour < 11 else 0.0,
            "precipitation_probability": 70 if 9 <= hour < 11 else 5,
            "weather_code": 61 if 9 <= hour < 11 else 3,
            "wind_speed_10m": 20,
            "wind_gusts_10m": 40,
            "wind_direction_10m": 225,
            "european_aqi": 30,
            "pm2_5": 7.5,
        }.get(var)


@pytest.fixture
def meteo():
    return FakeMeteo()


def _api(meteo, key=None, slept=None):
    return OpenMeteoApi(
        httpx.Client(transport=httpx.MockTransport(meteo.handler)),
        key,
        sleep=(slept.append if slept is not None else lambda s: None),
    )


# --- client and parsing -----------------------------------------------------------------


def test_place_key_rounds_to_a_tenth_of_a_degree():
    assert place_key(51.0543, 3.7174) == "51.1,3.7"
    assert place_key(-0.04, -0.06) == "-0.0,-0.1"


def test_parse_hours_reads_unix_times_as_utc():
    body = {"hourly": {"time": [1796338800, "x"], "temperature_2m": [4.5, 5]}}
    out = parse_hours(body, HOURLY)
    [(t, row)] = out.items()
    assert t == datetime(2026, 12, 3, 23, tzinfo=UTC)
    assert row["temp_c"] == 4.5 and row["code"] is None


def test_only_rounded_coordinates_are_sent(meteo):
    _api(meteo).hourly(51.05432, 3.71744, 2)
    p = meteo.calls[0].url.params
    assert (p["latitude"], p["longitude"]) == ("51.1", "3.7")
    assert p["timeformat"] == "unixtime" and p["forecast_days"] == "16"


def test_errors_and_retries(meteo):
    meteo.fail["api."] = httpx.Response(
        429, json={"error": True, "reason": "Daily API request limit exceeded."}
    )
    slept = []
    with pytest.raises(OpenMeteoError, match="Daily API request limit"):
        _api(meteo, slept=slept).hourly(51, 3.7, 2)
    assert slept == []  # a daily limit is not retried
    meteo.fail["api."] = httpx.Response(429, json={"error": True, "reason": "Minutely limit"})
    with pytest.raises(OpenMeteoError, match="429"):
        _api(meteo, slept=slept).hourly(51, 3.7, 2)
    assert slept == [60.0] * 3
    meteo.fail.clear()
    with pytest.raises(OpenMeteoError, match="400 bad variable"):
        _api(meteo).get("https://{p}api.open-meteo.com/v1/forecast", "x", hourly="tempeture")


def test_api_key_uses_the_customer_servers(meteo):
    _api(meteo, key="k123").geocode("Gent")
    url = meteo.calls[0].url
    assert url.host == "customer-geocoding-api.open-meteo.com"
    assert url.params["apikey"] == "k123"


# --- places -----------------------------------------------------------------------------


def test_place_names_are_looked_up_once(meteo):
    db, api = Database(), _api(meteo)
    assert find_place(db, api, "Gent, Belgium", NOW) == ("51.0,3.7", "Ghent, Belgium")
    find_place(db, api, "Gent, Belgium", NOW)
    assert len(meteo.calls) == 1
    assert find_place(db, api, (50.85, 3.28), NOW) == ("50.9,3.3", "50.85, 3.28")
    assert len(meteo.calls) == 1  # coordinates need no lookup


def test_unknown_place_is_tried_again_after_a_week(meteo):
    db, api = Database(), _api(meteo)
    assert find_place(db, api, "Nowhere", NOW) is None
    assert find_place(db, api, "Nowhere", NOW + timedelta(days=1)) is None
    assert len(meteo.calls) == 1
    find_place(db, api, "Nowhere", NOW + timedelta(days=8))
    assert len(meteo.calls) == 2


def test_race_place_matches_part_of_the_name():
    places = {"omloop": "Ninove", "Kuurne": (50.85, 3.28)}
    assert race_place("Omloop Het Nieuwsblad", places) == "Ninove"
    assert race_place("Kuurne-Brussel-Kuurne", places) == (50.85, 3.28)
    assert race_place("GP Denain", places) is None and race_place(None, places) is None


def test_config_places():
    assert Athlete(id="a", display_name="A", home=[51, 3.7]).home == (51, 3.7)
    for bad in ([91, 0], " "):
        with pytest.raises(ValidationError):
            Athlete(id="a", display_name="A", home=bad)
    with pytest.raises(ValidationError):
        AthletesConfig(athletes=[], race_places={"": "Gent"})


# --- storage ----------------------------------------------------------------------------


def test_first_fetch_reaches_back_then_two_days(meteo):
    db, api = Database(), _api(meteo)
    assert sync_place(db, api, "51.0,3.7", NOW) == 24 * (92 + 2)
    assert {c.url.params["past_days"] for c in meteo.calls} == {"92"}
    meteo.calls.clear()
    meteo.temp = 12.0
    sync_place(db, api, "51.0,3.7", NOW)
    assert {c.url.params["past_days"] for c in meteo.calls} == {"2"}
    row = db.query(
        "SELECT * FROM weather_hour WHERE time = ?", [datetime(2026, 12, 4, 9, tzinfo=UTC)]
    )
    assert row[0]["temp_c"] == 12.0 and row[0]["aqi"] == 30.0  # newest fetch wins


def test_air_quality_failure_keeps_the_weather_and_earlier_aqi(meteo):
    db, api = Database(), _api(meteo)
    sync_place(db, api, "51.0,3.7", NOW)
    meteo.fail["air-quality"] = httpx.Response(400, json={"error": True, "reason": "x"})
    meteo.temp = 3.0
    sync_place(db, api, "51.0,3.7", NOW)
    row = db.query(
        "SELECT * FROM weather_hour WHERE time = ?", [datetime(2026, 12, 4, 9, tzinfo=UTC)]
    )
    assert row[0]["temp_c"] == 3.0 and row[0]["aqi"] == 30.0


# --- refresh ----------------------------------------------------------------------------


def _race(db, athlete_id, event_id, name, day):
    db.upsert(
        "intervals_race",
        [
            {
                "athlete_id": athlete_id,
                "event_id": event_id,
                "priority": "B",
                "date": day,
                "name": name,
            }
        ],
    )


def test_refresh_links_homes_and_races(meteo):
    db = Database()
    _race(db, "a", 1, "Kermis Kuurne", date(2026, 12, 5))
    _race(db, "a", 2, "Spring classic Ninove", date(2027, 3, 1))  # beyond the forecast
    _race(db, "a", 3, "Unknown race", date(2026, 12, 6))
    cfg = AthletesConfig(
        athletes=[
            Athlete(id="a", display_name="A", home="Gent"),
            Athlete(id="b", display_name="B"),
        ],
        race_places={"kuurne": (50.85, 3.28), "ninove": (50.83, 4.02), "x": "Atlantis"},
    )
    http = httpx.Client(transport=httpx.MockTransport(meteo.handler))
    out = refresh(Settings(_env_file=None), db, cfg, http, NOW, sleep=lambda s: None)
    assert (out.places, out.errors, out.no_home) == (2, [], ["B"])
    links = {(r["kind"], r["ref"]): r["place_key"] for r in db.query("SELECT * FROM weather_link")}
    assert links == {("home", ""): "51.0,3.7", ("race", "1"): "50.9,3.3", ("race", "2"): "50.8,4.0"}
    fetched = {
        (c.url.params["latitude"], c.url.params["longitude"])
        for c in meteo.calls
        if "hourly" in c.url.params
    }
    assert fetched == {("51.0", "3.7"), ("50.9", "3.3")}  # the March race is not fetched yet


def test_refresh_reports_a_place_that_is_not_found(meteo):
    cfg = AthletesConfig(athletes=[Athlete(id="a", display_name="A", home="Atlantis")])
    http = httpx.Client(transport=httpx.MockTransport(meteo.handler))
    out = refresh(Settings(_env_file=None), Database(), cfg, http, NOW, sleep=lambda s: None)
    assert out.not_found == ["Atlantis"] and out.places == 0


# --- conditions -------------------------------------------------------------------------


def _hours(**kw):
    base = {
        "temp_c": 10.0,
        "feels_c": 9.0,
        "precip_mm": 0.0,
        "precip_pct": 10.0,
        "code": 3,
        "wind_kmh": 15.0,
        "gust_kmh": 25.0,
        "wind_dir": 270.0,
        "aqi": 30.0,
    }
    return [{**base, **kw}]


def test_flags_by_rules():
    c = Conditions("x", NOW, NOW, _hours(feels_c=31, gust_kmh=55, aqi=65, precip_mm=0.6))
    assert c.flags(RULES) == ["very hot", "wet", "windy", "poor air"]
    assert Conditions("x", NOW, NOW, _hours(feels_c=4)).flags(RULES) == ["cold"]
    assert Conditions("x", NOW, NOW, _hours(precip_pct=60)).wet(RULES)
    assert Conditions("x", NOW, NOW, _hours()).flags(RULES) == []


def test_text_and_wind_direction():
    hours = _hours(wind_dir=350.0) + _hours(wind_dir=10.0, temp_c=13.0, feels_c=8.0, precip_mm=1.2)
    c = Conditions("x", NOW, NOW, hours)
    assert compass(c.wind_dir) == "N"
    assert (
        c.text == "☁️ 10–13 °C, feels 8 °C · rain 10%, 1.2 mm · wind 15 km/h N, gusts 25 · air fair"
    )
    cold = Conditions("x", NOW, NOW, _hours(feels_c=5.0))
    assert cold.text.startswith("☁️ 10 °C, feels 5 °C")
    assert cold.short == "☁️ 10° 10%"


def test_session_window_is_local_time_from_the_rules(meteo):
    db = Database()
    sync_place(db, _api(meteo), "51.0,3.7", NOW)
    db.upsert(
        "weather_link",
        [{"athlete_id": "a", "kind": "home", "ref": "", "place_key": "51.0,3.7", "label": "Ghent"}],
    )
    w = session_weather(db, "a", date(2026, 12, 4), None, BXL, RULES)
    # 10:00-12:00 Brussels is 09-11 UTC: the 10:00 and 11:00 UTC rows (preceding hour)
    assert (w.start.hour, [h["time"].hour for h in w.hours]) == (10, [10, 11])
    assert w.rain_mm == pytest.approx(0.3) and "wet" in w.flags(RULES)
    early = WeatherRules(session_start=time(7, 0))
    w = session_weather(db, "a", date(2026, 12, 4), 240, BXL, early)
    assert [h["time"].hour for h in w.hours] == [7, 8, 9, 10] and w.rain_mm == pytest.approx(0.6)
    assert session_weather(db, "b", date(2026, 12, 4), None, BXL, RULES) is None
    assert race_weather(db, "a", 1, date(2026, 12, 4), BXL, RULES) == (None, None)


# --- dashboard --------------------------------------------------------------------------


def test_weather_on_dashboard(monkeypatch, repo):
    from test_dashboard import _app

    at = _app(monkeypatch, repo).run()
    assert not at.exception, at.exception
    table = at.dataframe[0].value
    names = [a.split(" 🩹")[0].split(" 🤒")[0] for a in table["Athlete"]]
    weather = dict(zip(names, table["Weather"], strict=True))
    assert weather["Rider B"].startswith("🌧️") and weather["Me"] == "–"
    at.selectbox[0].set_value("Rider B").run()
    assert not at.exception, at.exception
    line = next(m.value for m in at.markdown if m.value.startswith("**Weather**"))
    assert "Gent, Belgium" in line and "rain 85%" in line
    assert any("`cold` `wet`" in m.value for m in at.markdown)
    races = next(df.value for df in at.dataframe if "Readiness" in df.value.columns)
    cells = " ".join(races["Weather"])
    assert "Kortrijk, Belgium" in cells and "Antwerpen, Belgium: forecast from 4 Dec" in cells
    upcoming = next(df.value for df in at.dataframe if "Intensity" in df.value.columns)
    assert "Weather" in upcoming.columns
    at.selectbox[0].set_value("Me").run()
    assert any("set `home:`" in c.value for c in at.caption)
