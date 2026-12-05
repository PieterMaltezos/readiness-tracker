"""Phone: the ntfy morning push, `readiness phone` (tailscale serve) and the phone layout."""

import json
import subprocess

import httpx
import pytest
from pydantic import ValidationError

from readiness import cli, phone
from readiness.config import Settings
from readiness.notify import ntfy

TOPIC = "readiness-Xk29fhq0Zt"


def settings(**kw) -> Settings:
    return Settings(_env_file=None, ntfy_topic=TOPIC, **kw)


def recorder(status: int = 200):
    sent: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(status, json={"id": "x"})

    return sent, httpx.Client(transport=httpx.MockTransport(handle))


# --- messages ---------------------------------------------------------------------------

RESULTS = [
    ("Me", "go"),
    ("Janne Vranken", "talk to coach"),
    ("Kurt", "caution"),
    ("Élise", "go"),
]


def test_summary_has_counts_only():
    m = ntfy.morning_message(RESULTS, 0)
    assert m.title == "Readiness: 1 talk to coach, 1 caution, 2 go"
    assert m.body == "🔴 1 talk to coach · 🟠 1 caution · 🟢 2 go"
    assert not any(name in m.title + m.body for name, _ in RESULTS)
    assert (m.priority, m.tags) == (4, ["red_circle"])  # someone to talk to: louder


def test_names_lists_the_ones_to_look_at_first():
    m = ntfy.morning_message([*RESULTS, ("Rider X", None)], 2, "names")
    assert m.body.splitlines() == [
        "✕ Rider X: no status",
        "🔴 Janne Vranken: talk to coach",
        "🟠 Kurt: caution",
        "🟢 Élise: go",
        "🟢 Me: go",
        "2 step(s) had problems; see data/logs on the job computer.",
    ]


def test_quiet_day_and_failures():
    m = ntfy.morning_message([("Me", "go")], 0)
    assert (m.priority, m.tags) == (3, ["sunrise"])
    m = ntfy.morning_message([("Me", "go"), ("B", None)], 1)
    assert "1 athlete(s) without a status." in m.body and m.tags == ["warning"]
    f = ntfy.failure_message(3)
    assert f.title == "Readiness job failed" and "3 problem(s)" in f.body


# --- publish ----------------------------------------------------------------------------


def test_publish_posts_to_the_topic_with_headers():
    sent, http = recorder()
    s = settings(ntfy_token="tk_secret", dashboard_url="https://mac.tail1234.ts.net/?view=phone")
    ntfy.publish(http, s, ntfy.morning_message(RESULTS, 0))
    [r] = sent
    assert r.method == "POST" and str(r.url) == f"https://ntfy.sh/{TOPIC}"
    assert r.headers["Priority"] == "4" and r.headers["Tags"] == "red_circle"
    assert r.headers["Click"] == "https://mac.tail1234.ts.net/?view=phone"
    assert r.headers["Authorization"] == "Bearer tk_secret"
    assert r.content.decode().startswith("🔴 1 talk to coach")


def test_non_ascii_title_is_rfc2047_encoded():
    sent, http = recorder()
    ntfy.publish(http, settings(ntfy_server="https://push.example.org/"), ntfy.Message("Ré", "x"))
    assert sent[0].headers["Title"] == "=?UTF-8?B?UsOp?="
    assert str(sent[0].url) == f"https://push.example.org/{TOPIC}"
    assert "Authorization" not in sent[0].headers and "Click" not in sent[0].headers


def test_long_body_is_cut_to_the_message_limit():
    sent, http = recorder()
    ntfy.publish(http, settings(), ntfy.Message("t", "é" * 5000))
    assert len(sent[0].content) <= ntfy.MAX_BYTES


def test_errors_never_show_the_topic_or_token():
    _, http = recorder(403)
    with pytest.raises(ntfy.NtfyError) as e:
        ntfy.publish(http, settings(ntfy_token="tk_secret"), ntfy.Message("t", "b"))
    assert str(e.value) == "ntfy: HTTP 403"

    def boom(request):
        raise httpx.ConnectError(f"failed {request.url}")

    with pytest.raises(ntfy.NtfyError) as e:
        ntfy.publish(
            httpx.Client(transport=httpx.MockTransport(boom)), settings(), ntfy.Message("t", "b")
        )
    assert TOPIC not in str(e.value)


def test_settings_check_the_topic_and_urls():
    with pytest.raises(ValidationError, match="ntfy topic"):
        Settings(_env_file=None, ntfy_topic="has space")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, ntfy_topic="x" * 65)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, ntfy_detail="everything")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, dashboard_url="mac.ts.net")
    assert Settings(_env_file=None).ntfy_topic is None


# --- morning job ------------------------------------------------------------------------


@pytest.fixture
def mock_push(monkeypatch):
    sent: list[httpx.Request] = []
    real = httpx.Client

    def client(*a, **kw):
        def handle(request):
            sent.append(request)
            return httpx.Response(200)

        return real(transport=httpx.MockTransport(handle))

    monkeypatch.setattr(cli.httpx, "Client", client)
    return sent


def test_morning_push_and_failure_line(mock_push):
    assert cli._push_morning(settings(), [("Me", "go")], 0) == []
    assert mock_push[0].headers["Title"] == "Readiness: 1 go"
    cli._push_morning(settings(), None, 1)
    assert mock_push[1].headers["Title"] == "Readiness job failed"
    assert cli._push_morning(Settings(_env_file=None), [("Me", "go")], 0) == []  # not set up
    assert len(mock_push) == 2


def test_a_crashed_morning_job_still_pings(mock_push, monkeypatch, tmp_path):
    monkeypatch.setattr("readiness.notify.local.desktop_notification", lambda t, m: True)
    for k, v in {
        "READINESS_NTFY_TOPIC": TOPIC,
        "READINESS_DATA_DIR": str(tmp_path),
        "READINESS_ATHLETES_FILE": str(tmp_path / "missing.yaml"),
    }.items():
        monkeypatch.setenv(k, v)
    assert cli.main(["morning", "--no-wait"]) == 1
    [r] = mock_push
    assert r.headers["Title"] == "Readiness job failed"
    assert "missing" not in r.content.decode()  # no error details on the phone


# --- tailscale serve --------------------------------------------------------------------


def fake_run(status=None, code=0):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        out = json.dumps(status) if status is not None else ""
        return subprocess.CompletedProcess(cmd, code, out, "")

    return calls, run


def test_tailnet_name_from_status():
    _, run = fake_run({"Self": {"DNSName": "coach-mac.tail1234.ts.net."}})
    assert phone.tailnet_name("tailscale", run) == "coach-mac.tail1234.ts.net"
    assert phone.phone_url("coach-mac.tail1234.ts.net") == (
        "https://coach-mac.tail1234.ts.net/?view=phone"
    )
    with pytest.raises(phone.PhoneError, match="not running"):
        phone.tailnet_name("tailscale", fake_run({}, code=1)[1])
    with pytest.raises(phone.PhoneError, match="MagicDNS"):
        phone.tailnet_name("tailscale", fake_run({"Self": {}})[1])


def test_serve_is_private_and_local_only():
    calls, run = fake_run()
    phone.serve("tailscale", 8501, run)
    phone.stop("tailscale", run)
    assert calls == [
        ["tailscale", "serve", "--bg", "--https=443", "http://127.0.0.1:8501"],
        ["tailscale", "serve", "--https=443", "off"],
    ]
    assert not any("funnel" in c for cmd in calls for c in cmd)
    with pytest.raises(phone.PhoneError):
        phone.serve("tailscale", 8501, fake_run(code=1)[1])


def test_find_cli(monkeypatch, tmp_path):
    assert phone.find_cli(lambda n: "/usr/bin/tailscale") == "/usr/bin/tailscale"
    monkeypatch.setattr(phone, "MAC_APP_CLI", tmp_path / "Tailscale")
    with pytest.raises(phone.PhoneError, match="not installed"):
        phone.find_cli(lambda n: None)
    (tmp_path / "Tailscale").touch()
    assert phone.find_cli(lambda n: None) == str(tmp_path / "Tailscale")


def test_phone_command(monkeypatch, capsys):
    calls, run = fake_run({"Self": {"DNSName": "coach-mac.tail1234.ts.net."}})
    monkeypatch.setattr(phone, "find_cli", lambda: "tailscale")
    monkeypatch.setattr(phone.subprocess, "run", run)
    monkeypatch.setattr(phone, "dashboard_listening", lambda port: False)
    assert cli.main(["phone"]) == 0
    out = capsys.readouterr().out
    assert "https://coach-mac.tail1234.ts.net/?view=phone" in out
    assert "start `readiness dashboard`" in out
    assert calls[-1][1:3] == ["serve", "--bg"]


# --- phone layout -----------------------------------------------------------------------


def test_phone_layout(monkeypatch, repo):
    from test_dashboard import _app

    at = _app(monkeypatch, repo)
    at.query_params["view"] = "phone"
    at.run()
    assert not at.exception, at.exception
    assert at.subheader[0].value.startswith("Team")
    assert not at.dataframe or "Fitness" not in at.dataframe[0].value.columns  # no wide table
    dots = tuple("🟢🟠🔴⚪")
    cards = [m.value for m in at.markdown if m.value.startswith(dots) and " · " in m.value]
    assert len(cards) == 4
    assert "Me" in cards[0] and "Talk to coach" in cards[0]  # the one to look at first on top
    next(b for b in at.button if b.key == "open_rider_b").click().run()
    assert not at.exception, at.exception
    assert at.selectbox[0].value == "Rider B"
    assert any("Planned today" in h.value for h in at.subheader)
    assert any("Next 7 days" in h.value for h in at.subheader)
    assert not any("Training load" in h.value for h in at.subheader)  # charts stay on desktop
    # turning the layout off brings the full page back
    at.toggle(key="phone_layout").set_value(False).run()
    assert not at.exception, at.exception
    assert "view" not in at.query_params
    assert any("Training load" in h.value for h in at.subheader)


def test_full_layout_offers_the_phone_toggle(monkeypatch, repo):
    from test_dashboard import _app

    at = _app(monkeypatch, repo).run()
    assert at.toggle(key="phone_layout").value is False
    at.toggle(key="phone_layout").set_value(True).run()
    assert not at.exception, at.exception
    assert at.query_params["view"] in ("phone", ["phone"])
    assert at.subheader[0].value.startswith("Team")
