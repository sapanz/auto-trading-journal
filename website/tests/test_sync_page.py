import json
from pathlib import Path

import pytest

from app import github_sync as gs

TOKEN = "github_pat_SECRET_TOKEN_VALUE"
CRON = "cron-secret-value-123"
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def clean_state(app, monkeypatch):
    from app import settings
    from app.database import SessionLocal
    for name in ("GITHUB_DISPATCH_TOKEN", "CRON_SECRET", "JOURNAL_SYNC_COOLDOWN_SECONDS", "JOURNAL_GITHUB_REPO"):
        monkeypatch.delenv(name, raising=False)
    db = SessionLocal()
    settings.set_setting(db, gs.LAST_DISPATCH_KEY, "")
    db.close()


@pytest.fixture()
def configured(monkeypatch):
    monkeypatch.setenv("GITHUB_DISPATCH_TOKEN", TOKEN)


@pytest.fixture()
def dispatched(monkeypatch):
    """Replace the real GitHub call; collects how many times a start was requested."""
    calls = []
    monkeypatch.setattr(gs, "dispatch", lambda: calls.append(1))
    return calls


RUNS = [
    {"id": 12, "number": 74, "event": "schedule", "status": "completed", "conclusion": "success", "createdAt": "2026-12-02T10:05:00Z", "updatedAt": "x", "url": "https://github.com/x/y/actions/runs/12"},
    {"id": 11, "number": 73, "event": "schedule", "status": "completed", "conclusion": "success", "createdAt": "2026-12-01T10:05:00Z", "updatedAt": "x", "url": "https://github.com/x/y/actions/runs/11"},
]


# ---------- the page ----------

def test_sync_page_needs_the_pin(anon):
    r = anon.get("/sync")
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_without_a_token_the_page_shows_setup_steps_and_the_github_fallback(client):
    r = client.get("/sync")
    assert r.status_code == 200
    assert "GITHUB_DISPATCH_TOKEN" in r.text and "Run it on GitHub" in r.text and 'id="sync-btn"' not in r.text
    assert "https://github.com/sapanz/auto-trading-journal/actions/workflows/fetch-trades.yml" in r.text


def test_with_a_token_the_page_shows_the_button_and_never_the_token(client, configured):
    r = client.get("/sync")
    assert r.status_code == 200 and 'id="sync-btn"' in r.text and "Recent runs" in r.text
    assert TOKEN not in r.text
    assert 'href="/sync"' in client.get("/").text                                       # sidebar link


# ---------- start / status (behind the PIN) ----------

def test_run_and_status_need_the_pin(anon):
    for r in (anon.post("/api/sync/run"), anon.get("/api/sync/status")):
        assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_run_without_a_token_explains_what_to_set(client):
    r = client.post("/api/sync/run")
    assert r.status_code == 400 and "GITHUB_DISPATCH_TOKEN" in r.json()["error"]


def test_run_starts_the_workflow_then_a_second_click_is_told_to_wait(client, configured, dispatched):
    assert client.post("/api/sync/run").json() == {"ok": True}
    assert len(dispatched) == 1
    r = client.post("/api/sync/run")
    assert r.status_code == 429 and r.json()["retryAfter"] >= 1 and "Try again in" in r.json()["error"]
    assert len(dispatched) == 1                                                         # GitHub was not asked twice


def test_cooldown_can_be_turned_off(client, configured, dispatched, monkeypatch):
    monkeypatch.setenv("JOURNAL_SYNC_COOLDOWN_SECONDS", "0")
    client.post("/api/sync/run"); client.post("/api/sync/run")
    assert len(dispatched) == 2


def test_a_github_failure_is_a_502_with_a_plain_reason_and_can_be_retried(client, configured, monkeypatch):
    def refuse():
        raise gs.SyncError("The token isn't allowed to do that.")
    monkeypatch.setattr(gs, "dispatch", refuse)
    r = client.post("/api/sync/run")
    assert r.status_code == 502 and r.json() == {"ok": False, "error": "The token isn't allowed to do that."}
    monkeypatch.setattr(gs, "dispatch", lambda: None)
    assert client.post("/api/sync/run").json() == {"ok": True}                         # not locked out by the failure


def test_status_when_not_configured(client):
    body = client.get("/api/sync/status").json()
    assert body["configured"] is False and body["runs"] == [] and body["actionsUrl"].startswith("https://github.com/")


def test_status_lists_runs_and_reads_only_the_newest_finished_runs_log(client, configured, monkeypatch):
    log_reads = []
    monkeypatch.setattr(gs, "recent_runs", lambda limit=6: [dict(r) for r in RUNS])
    monkeypatch.setattr(gs, "run_result", lambda run_id: (log_reads.append(run_id), {"fetched": 9, "imported": 9, "skipped": 0})[1])
    body = client.get("/api/sync/status").json()
    assert body["configured"] is True and [r["id"] for r in body["runs"]] == [12, 11]
    assert body["runs"][0]["result"] == {"fetched": 9, "imported": 9, "skipped": 0} and "result" not in body["runs"][1]
    assert log_reads == [12] and body["cooldown"] == 0
    assert TOKEN not in json.dumps(body)


def test_status_reports_a_github_problem_without_failing(client, configured, monkeypatch):
    def broken(limit=6):
        raise gs.SyncError("GitHub rejected the token (it may have expired or be mistyped).")
    monkeypatch.setattr(gs, "recent_runs", broken)
    r = client.get("/api/sync/status")
    assert r.status_code == 200 and "rejected the token" in r.json()["error"] and r.json()["runs"] == []


def test_status_includes_the_cooldown_after_a_start(client, configured, dispatched):
    client.post("/api/sync/run")
    from unittest import mock
    with mock.patch.object(gs, "recent_runs", lambda limit=6: []):
        assert 1 <= client.get("/api/sync/status").json()["cooldown"] <= 60


# ---------- the automatic trigger (no PIN, but a secret) ----------

def cron(client, secret=None):
    return client.get("/api/cron/sync", headers={"Authorization": f"Bearer {secret}"} if secret is not None else {})


def test_cron_is_switched_off_without_a_secret(anon, configured, dispatched):
    r = cron(anon, "anything")
    assert r.status_code == 503 and "CRON_SECRET" in r.json()["error"] and dispatched == []


def test_cron_rejects_a_missing_or_wrong_secret(anon, configured, dispatched, monkeypatch):
    monkeypatch.setenv("CRON_SECRET", CRON)
    assert cron(anon).status_code == 401
    assert cron(anon, "wrong").status_code == 401
    assert cron(anon, CRON + "x").status_code == 401
    assert anon.get("/api/cron/sync", headers={"Authorization": b"Bearer \xe9\xe9"}).status_code == 401       # raw non-ASCII bytes must not crash
    assert dispatched == []


def test_cron_with_the_secret_starts_a_sync_without_a_pin_session(anon, configured, dispatched, monkeypatch):
    monkeypatch.setenv("CRON_SECRET", CRON)
    assert cron(anon, CRON).json() == {"ok": True}
    assert len(dispatched) == 1


def test_cron_is_idempotent_within_the_cooldown(anon, configured, dispatched, monkeypatch):
    monkeypatch.setenv("CRON_SECRET", CRON)
    cron(anon, CRON)
    r = cron(anon, CRON)
    assert r.status_code == 200 and r.json()["skipped"] and len(dispatched) == 1


def test_cron_reports_a_missing_token_or_github_failure(anon, monkeypatch):
    monkeypatch.setenv("CRON_SECRET", CRON)
    assert cron(anon, CRON).status_code == 503                                          # no GITHUB_DISPATCH_TOKEN
    monkeypatch.setenv("GITHUB_DISPATCH_TOKEN", TOKEN)
    monkeypatch.setattr(gs, "dispatch", lambda: (_ for _ in ()).throw(gs.SyncError("GitHub says no.")))
    r = cron(anon, CRON)
    assert r.status_code == 502 and r.json()["error"] == "GitHub says no."


def test_cron_only_answers_get(anon, monkeypatch):
    monkeypatch.setenv("CRON_SECRET", CRON)
    assert anon.post("/api/cron/sync", headers={"Authorization": f"Bearer {CRON}"}).status_code in (303, 405)


# ---------- deployment wiring ----------

def test_vercel_cron_points_at_the_route_on_weekdays_after_the_close():
    crons = json.loads((ROOT / "vercel.json").read_text())["crons"]
    assert len(crons) == 1 and crons[0]["path"] == "/api/cron/sync"
    minute, hour, dom, month, dow = crons[0]["schedule"].split()
    assert (dom, month, dow) == ("*", "*", "1-5")                                       # weekdays only
    assert int(hour) * 60 + int(minute) >= 10 * 60 + 5                                  # after 15:35 IST (10:05 UTC)


def test_env_example_documents_the_new_variables():
    text = (ROOT / "website" / ".env.example").read_text()
    assert "GITHUB_DISPATCH_TOKEN" in text and "CRON_SECRET" in text


def test_existing_pages_still_work(client):
    for path in ("/", "/import", "/positions", "/insights", "/risk-management"):
        assert client.get(path).status_code == 200, path
