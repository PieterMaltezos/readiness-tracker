"""A fake Google token endpoint and Sheets API v4, for httpx.MockTransport."""

from __future__ import annotations

import base64
import json
import re
from urllib.parse import parse_qs, unquote

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

_VALUES = re.compile(r"^/v4/spreadsheets/([^/]+)/values/(.+?)(:clear)?$")
_SHEET = re.compile(r"^/v4/spreadsheets/([^/:]+)(:batchUpdate)?$")
_CELL = re.compile(r"^'(.+)'!([A-Z]+)(\d+)(?::([A-Z]+)(\d*))?$")


def _col(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class FakeGoogle:
    def __init__(self, sheet_id: str = "S" * 44, email: str = "bot@proj.iam.gserviceaccount.com"):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.email, self.sheet_id = email, sheet_id
        self.shared = True  # the sheet is shared with the service account
        self.tabs: dict[str, dict] = {}  # title -> {"id", "cells": {(row, col): value}}
        self.calls: list[tuple[str, str]] = []
        self.requests: list[dict] = []  # batchUpdate requests
        self.tokens_issued = 0
        self.fail_next: list[int] = []

    def key_file(self, path) -> None:
        pem = self.key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
        path.write_text(
            json.dumps({"type": "service_account", "client_email": self.email, "private_key": pem})
        )

    def add_tab(self, title: str, sheet_id: int = 7) -> None:
        self.tabs[title] = {"id": sheet_id, "cells": {}}

    def grid(self, title: str) -> list[list]:
        cells = self.tabs[title]["cells"]
        if not cells:
            return []
        rows = max(r for r, _ in cells)
        cols = max(c for _, c in cells)
        return [[cells.get((r, c), "") for c in range(1, cols + 1)] for r in range(1, rows + 1)]

    def _check_jwt(self, assertion: str) -> bool:
        head, claims, sig = assertion.split(".")
        try:
            self.key.public_key().verify(
                _unb64(sig), f"{head}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256()
            )
        except Exception:
            return False
        c = json.loads(_unb64(claims))
        return (
            json.loads(_unb64(head)) == {"alg": "RS256", "typ": "JWT"}
            and c["iss"] == self.email
            and c["aud"] == "https://oauth2.googleapis.com/token"
            and c["scope"] == "https://www.googleapis.com/auth/spreadsheets"
            and 0 < c["exp"] - c["iat"] <= 3600
        )

    def _range(self, rng: str):
        if "!" not in rng:  # the whole tab
            return rng.strip("'"), 1, 1, 10**6, 200
        m = _CELL.match(rng)
        assert m, rng
        tab, c1, r1, c2, r2 = m[1], _col(m[2]), int(m[3]), m[4], m[5]
        return tab, r1, c1, (int(r2) if r2 else 10**6), (_col(c2) if c2 else c1)

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        if self.fail_next:
            return httpx.Response(self.fail_next.pop(0), json={"error": {"message": "busy"}})
        if request.url.host == "oauth2.googleapis.com":
            form = parse_qs(request.content.decode())
            ok = form.get("grant_type") == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
            if not ok or not self._check_jwt(form["assertion"][0]):
                return httpx.Response(400, json={"error": "invalid_grant"})
            self.tokens_issued += 1
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3599})
        if request.headers.get("authorization") != "Bearer tok":
            return httpx.Response(401)
        if not self.shared:
            return httpx.Response(403, json={"error": {"message": "no permission"}})
        if (m := _VALUES.match(path)) and m[1] == self.sheet_id:
            tab, r1, c1, r2, c2 = self._range(unquote(m[2]))
            if tab not in self.tabs:
                return httpx.Response(400, json={"error": {"message": "Unable to parse range"}})
            cells = self.tabs[tab]["cells"]
            if m[3]:  # clear
                for k in [k for k in cells if r1 <= k[0] <= r2 and c1 <= k[1] <= c2]:
                    del cells[k]
                return httpx.Response(200, json={})
            if request.method == "GET":
                if request.url.params.get("valueRenderOption") == "UNFORMATTED_VALUE":
                    assert request.url.params["dateTimeRenderOption"] == "SERIAL_NUMBER"
                c2 = min(c2, max([k[1] for k in cells] or [0]))
                rows = [
                    [cells.get((r, c), "") for c in range(c1, c2 + 1)]
                    for r in range(r1, min(r2, max([k[0] for k in cells] or [0])) + 1)
                ]
                return httpx.Response(200, json={"values": rows} if rows else {})
            assert request.url.params["valueInputOption"] == "RAW"
            body = json.loads(request.content)
            for i, row in enumerate(body["values"]):
                for j, v in enumerate(row):
                    assert v is not None  # the real API would skip it
                    if v == "":
                        cells.pop((r1 + i, c1 + j), None)
                    else:
                        cells[(r1 + i, c1 + j)] = v
            return httpx.Response(200, json={"updatedRows": len(body["values"])})
        if (m := _SHEET.match(path)) and m[1] == self.sheet_id:
            if m[2]:
                self.requests += json.loads(request.content)["requests"]
                return httpx.Response(200, json={"replies": []})
            sheets = [
                {
                    "properties": {
                        "sheetId": t["id"],
                        "title": title,
                        "gridProperties": {"rowCount": 1000, "columnCount": 26},
                    }
                }
                for title, t in self.tabs.items()
            ]
            return httpx.Response(200, json={"sheets": sheets})
        return httpx.Response(404, json={"error": {"message": "Requested entity was not found."}})
