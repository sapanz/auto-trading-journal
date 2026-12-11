import datetime as dt
import types

import pytest
import requests as real_requests

from app import github_sync as gs

TOKEN = "github_pat_SECRET_TOKEN_VALUE"


class Resp:
    def __init__(self, status=200, data=None, text=""):
        self.status_code, self._data, self.text = status, data, text

    def json(self):
        return self._data


def fake(monkeypatch, post=None, get=None):
    """Swap the module's HTTP layer for fakes (so nothing leaves the machine)."""
    ns = types.SimpleNamespace(
        RequestException=real_requests.RequestException,
        post=post or (lambda *a, **k: Resp(204)),
        get=get or (lambda *a, **k: Resp(200, {})),
    )
    monkeypatch.setattr(gs, "requests", ns)
    return ns


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    for name in ("JOURNAL_GITHUB_REPO", "JOURNAL_SYNC_WORKFLOW", "JOURNAL_SYNC_REF", "JOURNAL_GITHUB_API_URL", "JOURNAL_SYNC_COOLDOWN_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_DISPATCH_TOKEN", TOKEN)


@pytest.fixture()
def db(app):
    from app import settings
    from app.database import SessionLocal
    session = SessionLocal()
    settings.set_setting(session, gs.LAST_DISPATCH_KEY, "")
    yield session
    session.close()


# ---------- configuration ----------

def test_defaults_and_overrides(monkeypatch):
    assert gs.is_configured() and gs.repo() == "sapanz/auto-trading-journal" and gs.workflow() == "fetch-trades.yml"
    assert gs.ref() == "main" and gs.cooldown_seconds() == 60 and gs.api_root() == "https://api.github.com"
    assert gs.actions_url() == "https://github.com/sapanz/auto-trading-journal/actions/workflows/fetch-trades.yml"
    monkeypatch.setenv("JOURNAL_GITHUB_REPO", "me/other")
    monkeypatch.setenv("JOURNAL_SYNC_COOLDOWN_SECONDS", "5")
    monkeypatch.setenv("JOURNAL_GITHUB_API_URL", "http://127.0.0.1:9/")
    assert gs.repo() == "me/other" and gs.cooldown_seconds() == 5 and gs.api_root() == "http://127.0.0.1:9"
    monkeypatch.setenv("JOURNAL_SYNC_COOLDOWN_SECONDS", "not-a-number")
    assert gs.cooldown_seconds() == 60
    monkeypatch.setenv("GITHUB_DISPATCH_TOKEN", "   ")
    assert not gs.is_configured()


@pytest.mark.parametrize("call", [lambda: gs.dispatch(), lambda: gs.recent_runs(), lambda: gs.start(None)])
def test_nothing_runs_without_a_token(monkeypatch, call):
    monkeypatch.delenv("GITHUB_DISPATCH_TOKEN")
    ns = fake(monkeypatch, post=lambda *a, **k: pytest.fail("no request may be made"), get=lambda *a, **k: pytest.fail("no request may be made"))
    with pytest.raises(gs.NotConfigured):
        call()
    assert ns is not None


# ---------- dispatch ----------

def test_dispatch_sends_the_documented_github_request(monkeypatch):
    seen = {}

    def post(url, headers=None, json=None, timeout=None):
        seen.update(url=url, headers=headers, json=json, timeout=timeout)
        return Resp(204)

    fake(monkeypatch, post=post)
    assert gs.dispatch() is None
    assert seen["url"] == "https://api.github.com/repos/sapanz/auto-trading-journal/actions/workflows/fetch-trades.yml/dispatches"
    assert seen["json"] == {"ref": "main"}
    assert seen["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert seen["headers"]["Accept"] == "application/vnd.github+json" and seen["headers"]["X-GitHub-Api-Version"] == "2022-11-28"
    assert seen["timeout"] and seen["timeout"] <= 15


@pytest.mark.parametrize("status,expect", [
    (401, "rejected the token"), (403, "Actions: Read and write"), (404, "can't find"),
    (422, "workflow_dispatch"), (500, "unexpected status (500)"), (200, "unexpected status (200)"),
])
def test_github_errors_are_explained_without_leaking_anything(monkeypatch, status, expect):
    fake(monkeypatch, post=lambda *a, **k: Resp(status, {"message": f"detail with {TOKEN}"}, text=TOKEN))
    with pytest.raises(gs.SyncError) as e:
        gs.dispatch()
    assert expect in str(e.value) and TOKEN not in str(e.value)


def test_a_network_failure_is_a_friendly_error(monkeypatch):
    def boom(*a, **k):
        raise real_requests.ConnectionError(f"connection failed while sending {TOKEN}")
    fake(monkeypatch, post=boom, get=boom)
    for call in (gs.dispatch, gs.recent_runs):
        with pytest.raises(gs.SyncError) as e:
            call()
        assert "Couldn't reach GitHub" in str(e.value) and TOKEN not in str(e.value)


# ---------- reading runs ----------

RUNS = {"workflow_runs": [
    {"id": 3, "run_number": 73, "event": "workflow_dispatch", "status": "in_progress", "conclusion": None,
     "created_at": "2026-12-02T10:00:00Z", "updated_at": "2026-12-02T10:00:05Z", "html_url": "https://github.com/x/y/actions/runs/3", "extra": "ignored"},
    {"id": 2, "run_number": 72, "event": "schedule", "status": "completed", "conclusion": "success",
     "created_at": "2026-12-02T07:48:36Z", "updated_at": "2026-12-02T07:48:51Z", "html_url": "https://github.com/x/y/actions/runs/2"},
]}


def test_recent_runs_are_trimmed_to_what_the_page_needs(monkeypatch):
    urls = []
    fake(monkeypatch, get=lambda url, **k: (urls.append(url), Resp(200, RUNS))[1])
    runs = gs.recent_runs(limit=2)
    assert urls == ["https://api.github.com/repos/sapanz/auto-trading-journal/actions/workflows/fetch-trades.yml/runs?per_page=2"]
    assert [r["id"] for r in runs] == [3, 2]
    assert runs[0] == {"id": 3, "number": 73, "event": "workflow_dispatch", "status": "in_progress", "conclusion": None,
                       "createdAt": "2026-12-02T10:00:00Z", "updatedAt": "2026-12-02T10:00:05Z", "url": "https://github.com/x/y/actions/runs/3"}


def test_reading_runs_surfaces_github_errors(monkeypatch):
    fake(monkeypatch, get=lambda *a, **k: Resp(403, {}))
    with pytest.raises(gs.SyncError, match="Actions: Read and write"):
        gs.recent_runs()


@pytest.mark.parametrize("log,expect", [
    ("Fetched 9 trade(s) from Kite Connect.\nJournal response: {'received': 9, 'imported': 9, 'skipped': 0}",
     {"fetched": 9, "imported": 9, "skipped": 0}),
    ("Fetched 3 trade(s) from Kite Connect.\nJournal response: {'received': 3, 'imported': 1, 'skipped': 2}",
     {"fetched": 3, "imported": 1, "skipped": 2}),
    ("Fetched 0 trade(s) from Kite Connect.\nNothing to sync.", {"fetched": 0, "imported": 0, "skipped": 0}),
    ("Logging into Kite Connect ...\nTraceback (most recent call last):\nValueError", None),
    ("", None),
])
def test_what_a_run_did_is_read_from_its_log(log, expect):
    assert gs.parse_run_log(log) == expect


def test_run_result_follows_jobs_then_logs(monkeypatch):
    seen = []

    def get(url, **k):
        seen.append(url)
        if url.endswith("/runs/2/jobs"):
            return Resp(200, {"jobs": [{"id": 77}]})
        return Resp(200, text="Fetched 4 trade(s) from Kite Connect.\n{'received': 4, 'imported': 4, 'skipped': 0}")

    fake(monkeypatch, get=get)
    assert gs.run_result(2) == {"fetched": 4, "imported": 4, "skipped": 0}
    assert seen[0].endswith("/actions/runs/2/jobs") and seen[1].endswith("/actions/jobs/77/logs")


@pytest.mark.parametrize("get", [
    lambda url, **k: Resp(404, {}),                                                    # jobs not found
    lambda url, **k: Resp(200, {"jobs": []}),                                          # no jobs yet
    lambda url, **k: Resp(200, {"jobs": [{"nope": 1}]}),                               # malformed
    lambda url, **k: Resp(200, {"jobs": [{"id": 1}]}) if "jobs" in url.rsplit("/", 1)[-1] else Resp(410, {}),   # logs expired
])
def test_run_result_is_best_effort_never_raising(monkeypatch, get):
    fake(monkeypatch, get=get)
    assert gs.run_result(2) is None


# ---------- cooldown ----------

def test_cooldown_logic(db, monkeypatch):
    from app import settings
    assert gs.seconds_until_allowed(db) == 0
    now = dt.datetime.now(dt.timezone.utc)
    settings.set_setting(db, gs.LAST_DISPATCH_KEY, (now - dt.timedelta(seconds=20)).isoformat())
    assert 38 <= gs.seconds_until_allowed(db) <= 41                                    # 60s window, 20s used
    settings.set_setting(db, gs.LAST_DISPATCH_KEY, (now - dt.timedelta(seconds=61)).isoformat())
    assert gs.seconds_until_allowed(db) == 0
    settings.set_setting(db, gs.LAST_DISPATCH_KEY, "garbage")
    assert gs.seconds_until_allowed(db) == 0
    settings.set_setting(db, gs.LAST_DISPATCH_KEY, (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(seconds=10)).isoformat())   # naive = UTC
    assert 48 <= gs.seconds_until_allowed(db) <= 51
    monkeypatch.setenv("JOURNAL_SYNC_COOLDOWN_SECONDS", "0")
    settings.set_setting(db, gs.LAST_DISPATCH_KEY, now.isoformat())                      # 'just now' with no cooldown: still allowed
    assert gs.seconds_until_allowed(db) == 0
    monkeypatch.setenv("JOURNAL_SYNC_COOLDOWN_SECONDS", "60")
    settings.set_setting(db, gs.LAST_DISPATCH_KEY, (now - dt.timedelta(seconds=59.4)).isoformat())
    assert gs.seconds_until_allowed(db) == 1                                             # under a second left rounds up to 1, never 0 early


def test_start_dispatches_once_and_blocks_the_next_click(db, monkeypatch):
    calls = []
    fake(monkeypatch, post=lambda *a, **k: (calls.append(1), Resp(204))[1])
    gs.start(db)
    assert len(calls) == 1
    with pytest.raises(gs.CoolingDown) as e:
        gs.start(db)
    assert len(calls) == 1 and 1 <= e.value.seconds <= 60 and "Try again in" in str(e.value)


def test_a_failed_start_does_not_use_up_the_cooldown(db, monkeypatch):
    fake(monkeypatch, post=lambda *a, **k: Resp(403))
    with pytest.raises(gs.SyncError):
        gs.start(db)
    assert gs.seconds_until_allowed(db) == 0                                            # retry straight away
    fake(monkeypatch, post=lambda *a, **k: Resp(204))
    gs.start(db)
