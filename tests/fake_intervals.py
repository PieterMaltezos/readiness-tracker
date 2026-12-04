"""In-process fake of the parts of the intervals.icu API this tool uses."""

from __future__ import annotations

import base64
import json
import re

import httpx

OWN_ID = "i999"
_PATH = re.compile(r"^/api/v1/athlete/(i\d+)(?:/([a-z-]+(?:\.json)?)(?:/(\d+))?)?$")
_MESSAGES = re.compile(r"^/api/v1/activity/([^/]+)/messages$")
_ACTIVITY = re.compile(r"^/api/v1/activity/([^/]+)/(intervals|streams\.json)$")


class FakeIntervals:
    def __init__(self, key: str = "icu-test-key") -> None:
        self.key = key
        self.calendars: dict[str, dict[int, dict]] = {OWN_ID: {}}
        self.events = self.calendars[OWN_ID]  # the key owner's own calendar
        self.wellness: dict[str, list[dict]] = {}
        self.activities: dict[str, list[dict]] = {}
        self.messages: dict[str, list[dict]] = {}  # by activity id
        self.power: dict[str, list[dict]] = {}  # by athlete: curves, each with its "id"
        self.intervals: dict[str, list[dict]] = {}  # by activity id: icu_intervals
        self.streams: dict[str, list[dict]] = {}  # by activity id: [{type, data}]
        self.gear: dict[str, list[dict]] = {}  # by athlete: gear.json
        self.profiles: dict[str, dict] = {OWN_ID: {"id": OWN_ID, "name": "Coach"}}
        self.next_id = 1000
        self.calls: list[tuple[str, str]] = []
        self.fail_next: list[int] = []

    def add(self, athlete: str = OWN_ID, **ev) -> int:
        eid = self.next_id
        self.next_id += 1
        self.calendars.setdefault(athlete, {})[eid] = {"id": eid, **ev}
        return eid

    def add_athlete(self, aid: str, name: str, tz: str = "Europe/Brussels") -> None:
        self.profiles[aid] = {"id": aid, "name": name, "timezone": tz}
        self.calendars.setdefault(aid, {})

    @staticmethod
    def _in_range(day: str, params) -> bool:
        lo = params.get("oldest", "0000")[:10]
        hi = params.get("newest", "9999")[:10]
        return lo <= day[:10] <= hi

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        if self.fail_next:
            return httpx.Response(self.fail_next.pop(0))
        auth = request.headers.get("authorization", "")
        if auth != "Basic " + base64.b64encode(f"API_KEY:{self.key}".encode()).decode():
            return httpx.Response(401)
        mm = _MESSAGES.match(request.url.path)
        if mm and request.method == "GET":
            # like the real API: comments do not carry their activity id
            msgs = [{**m, "activity_id": None} for m in self.messages.get(mm[1], [])]
            return httpx.Response(200, json=msgs)
        ma = _ACTIVITY.match(request.url.path)
        if ma and request.method == "GET":
            known = any(
                str(a.get("id")) == ma[1] for acts in self.activities.values() for a in acts
            )
            if ma[1] not in self.intervals and ma[1] not in self.streams and not known:
                return httpx.Response(404)
            if ma[2] == "intervals":
                body = {"id": ma[1], "icu_intervals": self.intervals.get(ma[1], [])}
                return httpx.Response(200, json=body)
            wanted = set(request.url.params.get("types", "").split(","))
            return httpx.Response(
                200, json=[x for x in self.streams.get(ma[1], []) if x["type"] in wanted]
            )
        m = _PATH.match(request.url.path)
        if not m:
            return httpx.Response(404)
        aid, what, eid = m[1], m[2], m[3]
        if aid not in self.profiles:
            return httpx.Response(403)
        params = request.url.params
        get = request.method == "GET"
        if what is None and get:
            return httpx.Response(200, json=self.profiles[aid])
        if what == "athlete-summary" and get:
            return httpx.Response(200, json=[{"athlete_id": a} for a in self.profiles])
        if what == "wellness" and get:
            rows = [w for w in self.wellness.get(aid, []) if self._in_range(w["id"], params)]
            return httpx.Response(200, json=rows)
        if what == "activities" and get:
            rows = [
                a
                for a in self.activities.get(aid, [])
                if self._in_range(a["start_date_local"], params)
            ]
            return httpx.Response(200, json=rows)
        if what == "gear.json" and get:
            return httpx.Response(200, json=self.gear.get(aid, []))
        if what == "power-curves.json" and get:
            wanted = params.get("curves", "1y").split(",")
            rows = [c for c in self.power.get(aid, []) if c["id"] in wanted]
            return httpx.Response(200, json={"list": rows, "activities": {}})
        if what != "events":
            return httpx.Response(404)
        cal = self.calendars.setdefault(aid, {})
        if eid is None and get:
            cats = params.get("category", "").split(",")
            out = [
                e
                for e in cal.values()
                if self._in_range(e["start_date_local"], params)
                and (cats == [""] or e.get("category") in cats)
            ]
            return httpx.Response(200, json=out)
        if eid is None and request.method == "POST":
            new = self.add(aid, **json.loads(request.content))
            return httpx.Response(200, json=cal[new])
        eid = int(eid)
        if eid not in cal:
            return httpx.Response(404)
        if get:
            return httpx.Response(200, json=cal[eid])
        if request.method == "PUT":
            cal[eid].update(json.loads(request.content))
            return httpx.Response(200, json=cal[eid])
        return httpx.Response(405)
