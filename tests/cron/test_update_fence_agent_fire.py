"""An agent cron fire during an ``hermes update`` fence is held, not booked FAILED.

While an update owns the install, ``ensure_gateway_runtime`` answers ``_fenced_verdict``:
``GatewayUnavailableError("Gateway draining: update_paused", "draining", "update_paused")``.
The in-process ticker (and the restart-safe external worker whose work still executes in the
gateway) can fire a due agent job into that fence. Nothing was admitted, so the refusal used to
become a booked failed run, an incident and a Telegram failure notice — and for a weekly/monthly
job, a week to a month of silence.

This is the same "held, not failed" class as ``cron/scheduler_gateway_gate.py`` (headless ticks),
``cron/dispatch_hold.py`` (draining dispatch) and ``cron/unreachable_retry.py`` (runs that
provably did nothing): the due instant is restored so the next healthy tick re-fires the job,
without a failure streak, incident or notice during the existing 30-minute dispatch-hold window.
Known holds cool down before worker creation; beyond the window the ordinary failure path alerts.
Other gateway refusals and genuine agent failures must stay unchanged.
"""

from datetime import datetime, timedelta

from croniter import croniter
import pytest

import cron.delivery_queue as DQ
import cron.jobs as J
import cron.scheduler as S
from cron import executions, extra_fire, incidents, scheduler_authority
from hermes_cli.gateway_client import GatewayUnavailableError


class _RefusingConnect:
    """Async context manager that stands in for ``connect_gateway`` under the update fence."""

    def __init__(self, exc):
        self.exc = exc

    async def __aenter__(self):
        raise self.exc

    async def __aexit__(self, *_args):
        return False


@pytest.fixture
def fenced_cron(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    (home / "cron" / "output").mkdir(parents=True)
    (home / "config.yaml").write_text(
        "platforms:\n  slack:\n    enabled: true\n    token: xoxb-test\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(J, "HERMES_DIR", home)
    monkeypatch.setattr(J, "CRON_DIR", home / "cron")
    monkeypatch.setattr(J, "JOBS_FILE", home / "cron" / "jobs.json")
    monkeypatch.setattr(J, "OUTPUT_DIR", home / "cron" / "output")
    monkeypatch.setattr(S, "_hermes_home", home)
    monkeypatch.setattr(S, "_sweep_mcp_orphans", lambda: None)
    monkeypatch.setattr(S, "_launch_external_cron_worker", lambda job: False)
    monkeypatch.setattr(S, "load_config", dict)
    monkeypatch.setattr(scheduler_authority, "reconcile_pending", lambda **_kw: None)

    from cron import dispatch_hold

    S._running_job_ids.clear()
    S._running_registration_owners.clear()
    S._running_futures.clear()
    dispatch_hold._hold_since.clear()

    state = {"enqueued": [], "delivered": [], "fence": GatewayUnavailableError(
        "Gateway draining: update_paused", "draining", "update_paused")}
    monkeypatch.setattr(scheduler_authority, "_update_fence_active", lambda: state["fence"] is not None)
    monkeypatch.setattr(
        DQ, "enqueue",
        lambda execution_id, job, content, *, for_failure: state["enqueued"].append(
            {"execution_id": execution_id, "content": content, "for_failure": for_failure})
        or {"status": "pending", "execution_id": execution_id})
    monkeypatch.setattr(
        S, "_deliver_result",
        lambda job, content, **kw: state["delivered"].append(content) or None)
    monkeypatch.setattr(
        "hermes_cli.gateway_client.connect_gateway",
        lambda *a, **kw: _RefusingConnect(state["fence"]))
    yield home, state
    S._shutdown_parallel_pool()
    dispatch_hold._hold_since.clear()


def _make_due(job_id, *, minutes_ago=1):
    """Put *job_id* on a legal past occurrence (the wall-clock repair rejects off-lattice cron slots)."""
    stored = J.load_jobs()
    job = next(j for j in stored if j["id"] == job_id)
    expr = (job.get("schedule") or {}).get("expr")
    if expr:
        slot = croniter(expr, J._hermes_now() - timedelta(days=14)).get_next(datetime)
        slot = slot.replace(microsecond=0).isoformat()
    else:
        slot = (J._hermes_now() - timedelta(minutes=minutes_ago)).replace(microsecond=0).isoformat()
    job["next_run_at"] = slot
    J.save_jobs(stored)
    return slot


def _stored(job_id):
    return next(job for job in J.load_jobs() if job["id"] == job_id)


def _execution_rows(job_id):
    return executions.list_executions(job_id=job_id)


def test_update_fenced_agent_fire_is_held_and_refires_when_gateway_is_ready(fenced_cron, monkeypatch):
    home, state = fenced_cron
    job = J.create_job(prompt="check upstream", schedule="0 9 * * 5", name="mpt-minimax-upstream-check",
                       deliver="slack:D0MAIN")
    due = _make_due(job["id"])

    assert S.tick(verbose=False) == 1
    stored = _stored(job["id"])
    assert stored["last_run_at"] is None and stored["last_status"] is None
    assert stored.get("failure_streak", 0) == 0
    from cron.occurrences import scheduled_instant
    assert scheduled_instant(stored["next_run_at"]) == scheduled_instant(due), "the due instant is not consumed"
    assert stored.get("fire_claim") is None and "pending_slot" not in stored
    assert stored.get("run_claim") is None
    assert "gateway fenced for update" in stored["last_fire_error"]["detail"]
    held_rows = [row for row in _execution_rows(job["id"]) if row["status"] == "cancelled"]
    assert len(held_rows) == 1 and held_rows[0]["error"] == "held: gateway fenced for update"
    assert state["enqueued"] == [] and state["delivered"] == []
    assert incidents.list_incidents() == []
    assert all(row["status"] != "failed" for row in _execution_rows(job["id"]))
    assert not list((home / "cron" / "output").glob("*")), "no failed output document is written"
    assert (home / "cron" / "dispatch_held.json").exists()

    # Once the update is over and the gateway answers again, the SAME due instant re-fires.
    state["fence"] = None
    monkeypatch.setattr(
        scheduler_authority, "run_canonical_job",
        lambda job, **kw: (True, "# Cron Job: ok\n", "all clear", None))
    assert S.tick(verbose=False) == 1
    recovered = _stored(job["id"])
    assert recovered["last_status"] in {"ok", "delivery_queued"} and recovered["last_run_at"] is not None
    assert scheduled_instant(recovered["next_run_at"]) != scheduled_instant(due)
    assert incidents.list_incidents() == []
    assert any(row["status"] == "completed" for row in _execution_rows(job["id"]))


def test_update_fenced_one_shot_keeps_its_dispatch_budget(fenced_cron, monkeypatch):
    _home, state = fenced_cron
    clock = [J._hermes_now().replace(microsecond=0)]
    monkeypatch.setattr(J, "_hermes_now", lambda: clock[0])
    monkeypatch.setattr(S, "_hermes_now", lambda: clock[0])
    run_at = J._hermes_now() - timedelta(minutes=1)
    job = J.create_job(prompt="one-time check", schedule=run_at.isoformat(), name="one-shot",
                       deliver="slack:D0MAIN")
    _make_due(job["id"])

    assert S.tick(verbose=False) == 1
    stored = _stored(job["id"])
    assert stored["repeat"]["completed"] == 0, "the pre-claimed dispatch is undone"
    assert stored["next_run_at"] == run_at.replace(microsecond=0).isoformat()
    assert stored.get("fire_claim") is None and stored.get("run_claim") is None
    assert state["enqueued"] == [] and incidents.list_incidents() == []

    state["fence"] = None
    monkeypatch.setattr(
        scheduler_authority, "run_canonical_job",
        lambda job, **kw: (True, "# Cron Job: ok\n", "done", None))
    assert S.tick(verbose=False) == 1
    # Same acceptance as the recurring sibling above: a run whose delivery was queued (this
    # fixture never confirms a send) is "delivery_queued", not "ok".
    recovered = _stored(job["id"])
    assert recovered["last_status"] in {"ok", "delivery_queued"}
    assert recovered["last_run_at"] is not None
    assert recovered["repeat"]["completed"] == 1, "the one-shot is consumed by its one real run"


def test_genuine_agent_failure_still_books_failed_incident_and_notice(fenced_cron, monkeypatch):
    """Guard against over-broadening: an agent that ran and failed is still a hard failure."""
    _home, state = fenced_cron
    job = J.create_job(prompt="check upstream", schedule="0 9 * * 5", name="mpt-minimax-upstream-check",
                       deliver="slack:D0MAIN")
    _make_due(job["id"])
    monkeypatch.setattr(S, "run_job", lambda job, **kw: (False, "raw output", "", "provider exploded"))

    assert S.tick(verbose=False) == 1
    stored = _stored(job["id"])
    assert stored["last_status"] == "error" or stored["last_status"] == "failed"
    assert stored["failure_streak"] == 1
    assert "provider exploded" in (stored.get("last_error") or "")
    assert len(incidents.list_incidents()) == 1
    assert any(row["status"] == "failed" for row in _execution_rows(job["id"]))
    assert len(state["enqueued"]) == 1 and state["enqueued"][0]["for_failure"] is True


@pytest.mark.parametrize("state,reason", [
    ("starting", "deadline"),
    ("inaccessible", "runtime_start_failed"),
    ("draining", "replaced"),
    ("draining", "idle_exit"),
    ("starting", "update_paused"),
])
def test_other_gateway_unavailable_reasons_keep_failure_path(fenced_cron, state, reason):
    _home, s = fenced_cron
    s["fence"] = GatewayUnavailableError(f"Gateway {state}: {reason}", state, reason)
    job = J.create_job(prompt="check upstream", schedule="0 9 * * 5", name="upstream-check",
                       deliver="slack:D0MAIN")
    _make_due(job["id"])

    assert S.tick(verbose=False) == 1
    assert len(incidents.list_incidents()) == 1
    assert any(row["status"] == "failed" for row in _execution_rows(job["id"]))
    assert len(s["enqueued"]) == 1 and s["enqueued"][0]["for_failure"] is True

def test_update_fenced_unpinned_cron_refires_west_of_utc(fenced_cron, monkeypatch):
    """UTC wall digits must not make timezone repair skip a held Chicago occurrence."""
    from zoneinfo import ZoneInfo

    monkeypatch.setenv("TZ", "America/Chicago")
    monkeypatch.setenv("HERMES_TIMEZONE", "America/Chicago")
    clock = [datetime(2027, 1, 1, 4, 48, tzinfo=ZoneInfo("America/Chicago"))]
    monkeypatch.setattr(J, "_hermes_now", lambda: clock[0])
    monkeypatch.setattr(S, "_hermes_now", lambda: clock[0])
    job = J.create_job(prompt="daily check", schedule="47 4 * * *", deliver="slack:D0MAIN")
    assert not job.get("timezone"), "an unpinned job must exercise timezone repair"
    due = clock[0].replace(minute=47, second=0, microsecond=0).isoformat()
    jobs = J.load_jobs()
    jobs[0]["next_run_at"] = due
    J.save_jobs(jobs)
    repairs = []
    repair = J._repair_timezone_shifted_cron

    def record_repair(d):
        repaired = repair(d)
        repairs.append(repaired)
        return repaired

    monkeypatch.setattr(J, "_repair_timezone_shifted_cron", record_repair)
    assert S.tick(verbose=False) == 1
    clock[0] += timedelta(minutes=5)
    assert S.tick(verbose=False) == 1, "the held occurrence must survive a second fenced tick"
    assert _stored(job["id"])["next_run_at"] == due
    clock[0] += timedelta(minutes=5)
    fired = []

    def ready(job, **kw):
        fired.append(job["_scheduled_instant"])
        return True, "# Cron Job: ok\n", "done", None

    monkeypatch.setattr(scheduler_authority, "run_canonical_job", ready)
    assert S.tick(verbose=False) == 1
    from cron.occurrences import scheduled_instant
    assert fired == [scheduled_instant(due)]
    assert len(repairs) >= 3 and not any(repairs), "repair was exercised, never re-anchored"
    assert _stored(job["id"])["last_status"] in {"ok", "delivery_queued"}


@pytest.mark.parametrize("state,reason,expected", [
    ("draining", "update_paused", True),
    ("draining", "replaced", False),
    ("draining", "idle_exit", False),
    ("starting", "update_paused", False),
    ("starting", "deadline", False),
    ("inaccessible", "runtime_start_failed", False),
    (None, None, False),
])
def test_is_update_fence_requires_exact_gateway_verdict(state, reason, expected):
    exc = (GatewayUnavailableError("Gateway unavailable", state, reason)
           if state else RuntimeError("Gateway draining: update_paused"))
    assert scheduler_authority.is_update_fence(exc) is expected


def test_update_fence_cooldown_bounds_workers_history_and_suppression(fenced_cron, monkeypatch):
    """A 50-minute update must not spawn a worker each tick or stay silently green forever."""
    _home, state = fenced_cron
    from cron.dispatch_hold import MAX_EXTENSION_SECONDS
    from cron.unreachable_retry import RETRY_DELAYS_SECONDS

    clock = [J._hermes_now()]
    monkeypatch.setattr(J, "_hermes_now", lambda: clock[0])
    monkeypatch.setattr(S, "_hermes_now", lambda: clock[0])
    launches = []
    monkeypatch.setattr(S, "_launch_external_cron_worker", lambda job: launches.append(job["id"]) or False)
    job = J.create_job(prompt="hourly check", schedule="every 1h", deliver="slack:D0MAIN")
    due = _make_due(job["id"])
    assert S.tick(verbose=False) == 1
    initial = _stored(job["id"])["last_fire_error"]
    first_rows = _execution_rows(job["id"])
    assert len(launches) == 1
    assert "gateway fenced for update" in initial["detail"]
    for _ in range(int(RETRY_DELAYS_SECONDS[0] / 60) - 1):
        clock[0] += timedelta(seconds=60)
        assert S.tick(verbose=False) == 0
        assert _execution_rows(job["id"]) == first_rows, "cooldown must not consume ledger history"
        assert len(launches) == 1, "cooldown must precede the external-worker launch seam"
        stored = _stored(job["id"])
        assert stored["next_run_at"] == due
        assert stored.get("fire_claim") is None and stored.get("run_claim") is None
        assert "pending_slot" not in stored
    clock[0] += timedelta(seconds=60)
    assert S.tick(verbose=False) == 1
    assert len(launches) == 2
    assert _stored(job["id"])["last_fire_error"]["update_fence_since"] == initial["update_fence_since"]

    # Keep ticking for the full existing hold window (no sleep, no new config).
    start = datetime.fromisoformat(initial["update_fence_since"])
    while (clock[0] - start).total_seconds() < MAX_EXTENSION_SECONDS - 60:
        clock[0] += timedelta(seconds=60)
        S.tick(verbose=False)
    clock[0] += timedelta(seconds=60)
    assert S.tick(verbose=False) == 0, "at the bound the refusal is a normal failure, not a hold"
    stored = _stored(job["id"])
    assert stored["last_status"] in {"error", "failed"} and stored["failure_streak"] == 1
    assert "update_paused" in stored["last_error"]
    assert stored.get("fire_claim") is None and stored.get("run_claim") is None
    assert len(incidents.list_incidents()) == 1
    assert len(state["delivered"]) == 1, "escaped refusal must issue the normal crash notice"
    rows = _execution_rows(job["id"])
    assert len(launches) == len(rows) == int(MAX_EXTENSION_SECONDS / RETRY_DELAYS_SECONDS[0]) + 1
    assert sum(row["status"] == "failed" for row in rows) == 1
    assert all(row["error"] == "held: gateway fenced for update"
               for row in rows if row["status"] == "cancelled")


def test_manual_fence_hold_clears_prompt_before_next_scheduled_fire(fenced_cron, monkeypatch):
    _home, state = fenced_cron
    clock = [J._hermes_now()]
    monkeypatch.setattr(J, "_hermes_now", lambda: clock[0])
    monkeypatch.setattr(S, "_hermes_now", lambda: clock[0])
    job = J.create_job(prompt="scheduled prompt", schedule="every 1h", deliver="slack:D0MAIN")
    slot = job["next_run_at"]
    J.trigger_job(job["id"], extra_prompt="ONE-OFF MANUAL PROMPT")
    prompts = []
    run = S.run_job

    def record_prompt(job, **kw):
        prompts.append(kw.get("extra_prompt"))
        return run(job, **kw)

    monkeypatch.setattr(S, "run_job", record_prompt)
    assert S.tick(verbose=False) == 1
    held = _stored(job["id"])
    assert held["next_run_at"] == slot
    assert not any(key in held for key in ("manual_run_at", "manual_run_prompt", "manual_run_restore_at"))
    assert all(row["error"] == "held: gateway fenced for update" for row in _execution_rows(job["id"]))
    state["fence"] = None
    clock[0] = datetime.fromisoformat(slot) + timedelta(seconds=1)
    monkeypatch.setattr(scheduler_authority, "run_canonical_job",
                        lambda job, **kw: (True, "# Cron Job: ok\n", "done", None))
    assert S.tick(verbose=False) == 1
    assert prompts == ["ONE-OFF MANUAL PROMPT", None]
    assert _stored(job["id"])["last_status"] in {"ok", "delivery_queued"}
    assert incidents.list_incidents() == []


def test_hold_save_error_keeps_original_refusal_and_failure_bookkeeping(fenced_cron, monkeypatch):
    _home, state = fenced_cron
    job = J.create_job(prompt="check upstream", schedule="every 1h", deliver="slack:D0MAIN")
    _make_due(job["id"])
    save = J.save_jobs
    failed = []

    def fail_hold_save_once(jobs, *args, **kw):
        if not failed and any(j.get("last_fire_error", {}).get("update_fence_since") for j in jobs):
            failed.append(True)
            raise OSError("hold save failed")
        return save(jobs, *args, **kw)

    monkeypatch.setattr(J, "save_jobs", fail_hold_save_once)
    assert S.tick(verbose=False) == 0
    assert failed == [True], "exercise a real hold save error, not a fake agent failure"
    stored = _stored(job["id"])
    assert stored["last_status"] in {"error", "failed"} and stored["failure_streak"] == 1
    assert "update_paused" in stored["last_error"] and "hold save failed" not in stored["last_error"]
    assert stored.get("fire_claim") is None and stored.get("run_claim") is None
    assert len(incidents.list_incidents()) == 1 and len(state["delivered"]) == 1
    rows = _execution_rows(job["id"])
    assert len(rows) == 1 and rows[0]["status"] == "failed"
    assert "update_paused" in rows[0]["error"] and "hold save failed" not in rows[0]["error"]


def test_manual_run_now_queued_during_held_fire_survives(fenced_cron, monkeypatch):
    _home, state = fenced_cron
    clock = [J._hermes_now().replace(microsecond=0)]
    monkeypatch.setattr(J, "_hermes_now", lambda: clock[0])
    monkeypatch.setattr(S, "_hermes_now", lambda: clock[0])
    job = J.create_job(prompt="scheduled prompt", schedule="every 1h", deliver="slack:D0MAIN")
    slot = job["next_run_at"]
    J.trigger_job(job["id"], extra_prompt="FIRST MANUAL")
    canonical = scheduler_authority.run_canonical_job
    calls = []

    def queue_during_first_fire(job, **kw):
        if not calls:
            calls.append(job["id"])
            J.trigger_job(job["id"], extra_prompt="SECOND MANUAL")
            raise state["fence"]
        return canonical(job, **kw)

    monkeypatch.setattr(scheduler_authority, "run_canonical_job", queue_during_first_fire)
    assert S.tick(verbose=False) == 1
    assert calls == [job["id"]]
    held = _stored(job["id"])
    assert held.get("manual_run_prompt") == "SECOND MANUAL"
    assert extra_fire.queued(held)
    assert held["next_run_at"] != slot and "manual_run_at" in held
    assert held["last_status"] != "error"
    assert incidents.list_incidents() == []

    state["fence"] = None
    monkeypatch.setattr(scheduler_authority, "run_canonical_job",
                        lambda job, **kw: (True, "# Cron Job: ok\n", "done", None))
    prompts = []
    run = S.run_job

    def record_prompt(job, **kw):
        prompts.append(kw.get("extra_prompt"))
        return run(job, **kw)

    monkeypatch.setattr(S, "run_job", record_prompt)
    assert S.tick(verbose=False) == 1
    assert prompts.count("SECOND MANUAL") == 1
    assert prompts == ["SECOND MANUAL"]
    assert incidents.list_incidents() == []


def test_new_occurrence_after_bound_expiry_holds_fresh_window(fenced_cron, monkeypatch):
    """After one >30m fence exhausts its hold, a later occurrence must get its own fresh hold
    even though _record_run_outcome keeps last_fire_error until a success."""
    from cron.dispatch_hold import MAX_EXTENSION_SECONDS

    _home, state = fenced_cron
    clock = [J._hermes_now().replace(microsecond=0)]
    monkeypatch.setattr(J, "_hermes_now", lambda: clock[0])
    monkeypatch.setattr(S, "_hermes_now", lambda: clock[0])
    monkeypatch.setattr(S, "_launch_external_cron_worker", lambda job: False)
    job = J.create_job(prompt="hourly check", schedule="every 1h", deliver="slack:D0MAIN")
    _make_due(job["id"])
    start = clock[0]
    assert S.tick(verbose=False) == 1
    first_since = _stored(job["id"])["last_fire_error"]["update_fence_since"]

    while (clock[0] - start).total_seconds() < MAX_EXTENSION_SECONDS - 60:
        clock[0] += timedelta(seconds=60)
        S.tick(verbose=False)
    clock[0] += timedelta(seconds=60)
    assert S.tick(verbose=False) == 0
    exhausted = _stored(job["id"])
    assert exhausted["failure_streak"] == 1 and len(incidents.list_incidents()) == 1
    assert exhausted["last_fire_error"]["update_fence_since"] == first_since

    # Next scheduled occurrence becomes due with no intervening success; fence still active.
    next_due = datetime.fromisoformat(exhausted["next_run_at"]).replace(microsecond=0)
    clock[0] = max(next_due, start + timedelta(minutes=40))
    assert (clock[0] - start).total_seconds() >= MAX_EXTENSION_SECONDS

    assert S.tick(verbose=False) == 1, "a new occurrence must start a fresh hold, not fail on stale since"
    after = _stored(job["id"])
    assert after["last_fire_error"]["update_fence_since"] == clock[0].isoformat()
    assert after["failure_streak"] == 1
    assert len(incidents.list_incidents()) == 1 and len(state["delivered"]) == 1
