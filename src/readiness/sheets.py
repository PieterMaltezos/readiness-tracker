"""Write one tab of a Google Sheet through the Sheets API v4.

Auth is a Google Cloud service account: a JWT signed with its private key (RS256)
is exchanged for an access token at oauth2.googleapis.com (checked against
developers.google.com/identity/protocols/oauth2/service-account, 2026-12-04).
The spreadsheet must be shared with the account's email address as Editor.

Calls (Sheets API discovery document, revision 20261126):
  GET  v4/spreadsheets/{id}?fields=...            find the tab, its sheetId and size
  GET  v4/spreadsheets/{id}/values/{range}        read the header row, or a tab the
                                                  team keeps (UNFORMATTED_VALUE)
  POST v4/spreadsheets/{id}:batchUpdate           size, frozen header, formats
  PUT  v4/spreadsheets/{id}/values/{range}        write, valueInputOption=RAW
  POST v4/spreadsheets/{id}/values/{range}:clear  rows left over from a longer run

Safety: the tool only writes the tabs it is configured for, never creates or
deletes tabs, and refuses a tab that holds anything but its own table.
RAW input means a comment starting with "=" stays text, never a formula.
"""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from urllib.parse import quote

import httpx

TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://sheets.googleapis.com/v4/spreadsheets/"
SCOPE = "https://www.googleapis.com/auth/spreadsheets"
GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"
EPOCH = date(1899, 12, 30)  # day 0 of spreadsheet date serials


class SheetsError(RuntimeError):
    pass


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


@dataclass
class ServiceAccount:
    email: str
    private_key_pem: str

    @classmethod
    def from_file(cls, path: Path) -> ServiceAccount:
        try:
            info = json.loads(path.read_text())
        except FileNotFoundError:
            raise SheetsError(f"no service account key at {path}") from None
        except (OSError, ValueError):
            raise SheetsError(f"cannot read the service account key at {path}") from None
        if info.get("type") != "service_account" or not info.get("private_key"):
            raise SheetsError(f"{path} is not a service account key file")
        return cls(info["client_email"], info["private_key"])

    def assertion(self, now: float) -> str:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        header = {"alg": "RS256", "typ": "JWT"}
        claims = {"iss": self.email, "scope": SCOPE, "aud": TOKEN_URL}
        claims |= {"iat": int(now), "exp": int(now) + 3600}  # at most one hour
        signing_input = f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(claims).encode())}"
        key = serialization.load_pem_private_key(self.private_key_pem.encode(), password=None)
        sig = key.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{signing_input}.{_b64(sig)}"


def a1(tab: str, cells: str = "") -> str:
    """'Tab'!A1:B2. Quoted always; config refuses names with ' or !."""
    return f"'{tab}'" + (f"!{cells}" if cells else "")


def col(n: int) -> str:
    """1 -> A, 27 -> AA."""
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def serial(d: date) -> int:
    return (d - EPOCH).days


class Sheets:
    """Small client: one token per run, retries on 429/5xx, no secrets in errors."""

    def __init__(
        self,
        account: ServiceAccount,
        spreadsheet_id: str,
        http: httpx.Client,
        attempts: int = 4,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.account, self.id, self.http = account, spreadsheet_id, http
        self.attempts, self.sleep, self.clock = attempts, sleep, clock
        self._token: str | None = None

    def token(self) -> str:
        if self._token is None:
            r = self._send(
                "POST",
                TOKEN_URL,
                "sign in to Google",
                auth=False,
                data={"grant_type": GRANT, "assertion": self.account.assertion(self.clock())},
            )
            self._token = r["access_token"]
        return self._token

    def _send(self, method: str, url: str, what: str, auth: bool = True, **kw) -> dict:
        last = ""
        for i in range(1, self.attempts + 1):
            headers = {"Authorization": f"Bearer {self.token()}"} if auth else {}
            try:
                r = self.http.request(method, url, headers=headers, timeout=30, **kw)
            except httpx.TransportError as exc:
                last = type(exc).__name__
            else:
                if r.status_code == 429 or r.status_code >= 500:
                    last = f"HTTP {r.status_code}"
                elif r.status_code in (401, 403):
                    hint = (
                        "the service account key was refused"
                        if not auth
                        else f"no access: share the sheet with {self.account.email} as Editor"
                    )
                    raise SheetsError(f"{what}: {hint} ({r.status_code})")
                elif r.status_code == 404:
                    raise SheetsError(f"{what}: spreadsheet not found; check the sheet id")
                elif r.status_code >= 400:
                    raise SheetsError(f"{what}: HTTP {r.status_code}: {_message(r)}")
                else:
                    return r.json()
            if i < self.attempts:
                self.sleep(2.0**i)
        raise SheetsError(f"{what} failed ({last})")

    def tabs(self) -> dict[str, dict]:
        meta = self._send(
            "GET",
            API + self.id,
            "read the spreadsheet",
            params={"fields": "sheets.properties(sheetId,title,gridProperties)"},
        )
        return {s["properties"]["title"]: s["properties"] for s in meta.get("sheets", [])}

    def values(self, rng: str, raw: bool = False) -> list[list]:
        """raw: numbers as numbers and dates as serials, whatever the sheet's locale."""
        params = (
            {"valueRenderOption": "UNFORMATTED_VALUE", "dateTimeRenderOption": "SERIAL_NUMBER"}
            if raw
            else None
        )
        r = self._send(
            "GET", f"{API}{self.id}/values/{quote(rng, safe='')}", "read the tab", params=params
        )
        return r.get("values", [])

    def batch_update(self, requests: list[dict]) -> None:
        self._send(
            "POST", f"{API}{self.id}:batchUpdate", "format the tab", json={"requests": requests}
        )

    def update(self, rng: str, rows: list[list]) -> dict:
        return self._send(
            "PUT",
            f"{API}{self.id}/values/{quote(rng, safe='')}",
            "write the tab",
            params={"valueInputOption": "RAW"},
            json={"range": rng, "majorDimension": "ROWS", "values": rows},
        )

    def clear(self, rng: str) -> None:
        self._send(
            "POST", f"{API}{self.id}/values/{quote(rng, safe='')}:clear", "clear old rows", json={}
        )


def _message(r: httpx.Response) -> str:
    try:
        return str(r.json()["error"]["message"])[:200]
    except (ValueError, KeyError, TypeError):
        return "no details"


@dataclass
class Column:
    title: str
    pattern: str | None = None  # number format, e.g. "0.0"; dates get "yyyy-mm-dd"
    is_date: bool = False


def _cell(v):
    """RAW input: None must be "" (the API skips nulls, which would keep old values)."""
    if v is None:
        return ""
    if isinstance(v, date):
        return serial(v)
    return v


def write_table(
    sheets: Sheets, tab: str, columns: Sequence[Column], rows: Sequence[Sequence], note: str = ""
) -> int:
    """Replace the tab's table with this one. Returns the number of rows written.
    `note` goes in the cell right of the header (e.g. when it was updated)."""
    found = sheets.tabs()
    if tab not in found:
        raise SheetsError(f"no tab named {tab!r} in the spreadsheet; add it first")
    props = found[tab]
    header = [c.title for c in columns]
    width = len(columns) + (1 if note else 0)
    first = sheets.values(a1(tab, f"A1:{col(width + 5)}3"))
    if any(any(str(v).strip() for v in row) for row in first) and (
        not first or first[0][: len(header)][:2] != header[:2]
    ):
        raise SheetsError(
            f"tab {tab!r} already holds other data; the tool only fills an empty tab "
            "or its own table. Empty it, or set another tab."
        )
    n = len(rows) + 1
    grid = props.get("gridProperties", {})
    sid = props["sheetId"]
    requests: list[dict] = [
        {
            "updateSheetProperties": {
                "properties": {
                    "sheetId": sid,
                    "gridProperties": {
                        "frozenRowCount": 1,
                        "rowCount": max(grid.get("rowCount", 0), n + 1),
                        "columnCount": max(grid.get("columnCount", 0), width),
                    },
                },
                "fields": "gridProperties.frozenRowCount,gridProperties.rowCount,"
                "gridProperties.columnCount",
            }
        },
        {
            "repeatCell": {
                "range": {"sheetId": sid, "startRowIndex": 0, "endRowIndex": 1},
                "cell": {"userEnteredFormat": {"textFormat": {"bold": True}}},
                "fields": "userEnteredFormat.textFormat.bold",
            }
        },
    ]
    for i, c in enumerate(columns):
        if c.is_date or c.pattern:
            fmt = (
                {"type": "DATE", "pattern": "yyyy-mm-dd"}
                if c.is_date
                else {
                    "type": "NUMBER",
                    "pattern": c.pattern,
                }
            )
            requests.append(
                {
                    "repeatCell": {
                        "range": {
                            "sheetId": sid,
                            "startRowIndex": 1,
                            "startColumnIndex": i,
                            "endColumnIndex": i + 1,
                        },
                        "cell": {"userEnteredFormat": {"numberFormat": fmt}},
                        "fields": "userEnteredFormat.numberFormat",
                    }
                }
            )
    sheets.batch_update(requests)
    values = [header + ([note] if note else [])]
    values += [[_cell(v) for v in r] + ([""] if note else []) for r in rows]
    sheets.update(a1(tab, f"A1:{col(width)}{n}"), values)
    sheets.clear(a1(tab, f"A{n + 1}:{col(width)}"))
    return len(rows)


def read_tab(sheets: Sheets, tab: str) -> list[list]:
    """All values of a tab, read only."""
    if tab not in sheets.tabs():
        raise SheetsError(f"no tab named {tab!r} in the spreadsheet")
    return sheets.values(a1(tab), raw=True)
