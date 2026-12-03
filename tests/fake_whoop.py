"""In-process fake of the WHOOP API, serving the synthetic fixtures."""

from __future__ import annotations

import json
from collections import Counter, deque
from pathlib import Path
from urllib.parse import parse_qs

import httpx

PATHS = {
    "/developer/v2/cycle": "cycle",
    "/developer/v2/activity/sleep": "sleep",
    "/developer/v2/recovery": "recovery",
    "/developer/v2/activity/workout": "workout",
}


class FakeWhoop:
    def __init__(self, fixtures: Path) -> None:
        self.dir = fixtures / "whoop"
        self.calls: list[httpx.Request] = []
        self.hits: Counter[str] = Counter()
        self.scripted: deque[httpx.Response] = deque()  # injected before normal handling
        self.valid_access = {"access-1"}
        self.refresh_tokens = {"refresh-1": 2}  # refresh token -> next generation
        self.token_posts: list[dict] = []
        self.overrides: dict[str, dict] = {}  # e.g. rescored records by resource

    def page(self, resource: str, idx: int) -> dict:
        body = json.loads((self.dir / f"{resource}_page_{idx}.json").read_text())
        for rec in body["records"]:
            key = rec.get("id", rec.get("cycle_id"))
            if (resource, key) in self.overrides:
                rec.clear()
                rec.update(self.overrides[(resource, key)])
        return body

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path
        if path == "/oauth/oauth2/token":
            return self._token(request)
        if self.scripted:
            return self.scripted.popleft()
        auth = request.headers.get("authorization", "")
        if auth.removeprefix("Bearer ") not in self.valid_access:
            return httpx.Response(401, json={"error": "unauthorized"})
        resource = PATHS.get(path)
        if resource is None:
            return httpx.Response(404)
        self.hits[resource] += 1
        token = request.url.params.get("nextToken")
        idx = int(token.rsplit("-", 1)[1]) if token else 0
        return httpx.Response(
            200,
            json=self.page(resource, idx),
            headers={
                "X-RateLimit-Limit": "100, 100;window=60, 10000;window=86400",
                "X-RateLimit-Remaining": "99",
                "X-RateLimit-Reset": "60",
            },
        )

    def _token(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.token_posts.append(form)
        if form.get("client_secret") != "test-secret":
            return httpx.Response(401, json={"error": "invalid_client"})
        if form["grant_type"] == "authorization_code":
            if form.get("code") != "good-code":
                return httpx.Response(400, json={"error": "invalid_grant"})
            gen = 1
        elif form["grant_type"] == "refresh_token":
            gen = self.refresh_tokens.pop(form.get("refresh_token"), None)
            if gen is None:
                return httpx.Response(400, json={"error": "invalid_grant"})
            self.refresh_tokens[f"refresh-{gen}"] = gen + 1
            self.valid_access = {f"access-{gen}"}  # old access token invalidated
        else:
            return httpx.Response(400, json={"error": "unsupported_grant_type"})
        return httpx.Response(
            200,
            json={
                "access_token": f"access-{gen}",
                "refresh_token": f"refresh-{gen}" if gen > 1 else "refresh-1",
                "expires_in": 3600,
                "scope": "offline read:recovery read:cycles read:sleep read:workout",
                "token_type": "bearer",
            },
        )

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))
