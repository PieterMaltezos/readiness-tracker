"""In-process fake of the intervals.icu events API (only what the note needs)."""

from __future__ import annotations

import base64
import json

import httpx

PREFIX = "/api/v1/athlete/i999"


class FakeIntervals:
    def __init__(self, key: str = "icu-test-key") -> None:
        self.key = key
        self.events: dict[int, dict] = {}
        self.next_id = 1000
        self.calls: list[tuple[str, str]] = []
        self.fail_next: list[int] = []

    def add(self, **ev) -> int:
        eid = self.next_id
        self.next_id += 1
        self.events[eid] = {"id": eid, **ev}
        return eid

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        if self.fail_next:
            return httpx.Response(self.fail_next.pop(0))
        auth = request.headers.get("authorization", "")
        if auth != "Basic " + base64.b64encode(f"API_KEY:{self.key}".encode()).decode():
            return httpx.Response(401)
        path = request.url.path
        if not path.startswith(PREFIX + "/events"):
            return httpx.Response(404)
        rest = path.removeprefix(PREFIX + "/events").strip("/")
        if request.method == "GET" and not rest:
            lo, hi = request.url.params["oldest"], request.url.params["newest"]
            cats = request.url.params.get("category", "").split(",")
            out = [
                e
                for e in self.events.values()
                if lo <= e["start_date_local"][:10] <= hi
                and (cats == [""] or e.get("category") in cats)
            ]
            return httpx.Response(200, json=out)
        if request.method == "POST" and not rest:
            body = json.loads(request.content)
            eid = self.add(**body)
            return httpx.Response(200, json=self.events[eid])
        eid = int(rest)
        if eid not in self.events:
            return httpx.Response(404)
        if request.method == "GET":
            return httpx.Response(200, json=self.events[eid])
        if request.method == "PUT":
            self.events[eid].update(json.loads(request.content))
            return httpx.Response(200, json=self.events[eid])
        return httpx.Response(405)
