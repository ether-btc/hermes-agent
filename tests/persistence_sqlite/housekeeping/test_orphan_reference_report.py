"""Regression tests for the read-only FK orphan report (#75194 review).

A legacy FK-off deletion strands child rows. Reconstructing an owner for them is
NOT safe: a housekeeping sweep writes only an expiring tombstone, so once the
tombstone is reclaimed the store cannot tell a deleted id from an owner that was
merely lost. A reconstructed owner would be pinned, undoing the deletion. The
maintenance verb therefore only REPORTS residual violations, as table/count
pairs with no ids or content, and never inserts, deletes, moves or relinks a row.
Explicit offline recovery remains the repair path.

Every database here is a synthetic store under the test's sandboxed HERMES_HOME;
no real profile is ever touched.
"""

from __future__ import annotations

import json
import time

import pytest

import session_retention
from persistence.housekeeping.maintenance import OrphanReferenceReport
from persistence.sqlite.conversation._store.messages import append_message
from persistence.sqlite.conversation._store.sessions import create_session
from persistence.sqlite.gateway._routes import apply_telegram_topic_migration
from persistence.sqlite.housekeeping._retirement import prune_retired_tombstones


@pytest.fixture
def store(backend, scope_a):
    return backend.open(scope_a)


@pytest.fixture
def db(store):
    return store.holder()


def _fk_off_execute_commit(db, sql, params=()):
    """Run corrupting DML on an FK-off connection, commit, then re-enable enforcement.

    Mirrors the real-world corruption (a deletion via a connection opened before FK
    enforcement). SQLite ignores ``PRAGMA foreign_keys`` changes inside a pending
    transaction, so the DML commits BEFORE re-enabling enforcement.
    """
    conn = db._conn
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute(sql, params)
    conn.commit()
    conn.execute("PRAGMA foreign_keys=ON")
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def _fk_violations(db):
    return db._conn.execute("PRAGMA foreign_key_check").fetchall()


def _violation_rows(report):
    return {(violation.child_table, violation.parent_table): violation.rows
            for violation in report.violations}


def _binding(db, profile, chat, thread, session_id, stamp):
    _fk_off_execute_commit(
        db,
        "INSERT INTO telegram_dm_topic_bindings "
        "(profile_name, chat_id, thread_id, user_id, session_key, session_id, linked_at, updated_at) "
        "VALUES (?, ?, ?, 'user', ?, ?, ?, ?)",
        (profile, chat, thread, f"key-{chat}", session_id, stamp, stamp),
    )


def test_report_covers_every_fk_class_without_changing_a_row(store):
    db = store.holder()
    now = time.time()
    create_session(db, "owner", source="cli")
    append_message(db, "owner", role="user", content="real transcript")
    apply_telegram_topic_migration(db)

    # One orphan of every child class, including the two the old result missed.
    _fk_off_execute_commit(
        db,
        "INSERT INTO messages (session_id, role, content, timestamp) "
        "VALUES ('private-session', 'user', 'private transcript', ?)",
        (now,),
    )
    _fk_off_execute_commit(
        db,
        "INSERT INTO session_model_usage (session_id, model, billing_provider, api_call_count) "
        "VALUES ('private-usage', 'm', 'p', 1)",
    )
    _binding(db, "default", "chat", "thread", "private-binding", now)
    _fk_off_execute_commit(
        db,
        "INSERT INTO worker_executions "
        "(execution_id, session_id, kind, owner_epoch, generation, status, adoption_digest) "
        "VALUES ('exec-1', 'private-worker', 'child', 1, 1, 'terminal', 'digest')",
    )
    prompt_hash = "f" * 64
    _fk_off_execute_commit(
        db,
        "UPDATE sessions SET parent_session_id = 'missing-parent', system_prompt_hash = ? "
        "WHERE id = 'owner'",
        (prompt_hash,),
    )

    sessions_before = db._conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    messages_before = db._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    worker_before = db._conn.execute("SELECT COUNT(*) FROM worker_executions").fetchone()[0]

    report = store.maintenance.inspect_orphan_references()

    assert _violation_rows(report) == {
        ("messages", "sessions"): 1,
        ("session_model_usage", "sessions"): 1,
        ("sessions", "sessions"): 1,
        ("sessions", "system_prompts"): 1,
        ("telegram_dm_topic_bindings", "sessions"): 1,
        ("worker_executions", "sessions"): 1,
    }
    assert report.total_rows == 6
    # Conservative policy: no owner is reconstructed for any of them.
    assert db._conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == sessions_before
    assert db._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == messages_before
    assert db._conn.execute("SELECT COUNT(*) FROM worker_executions").fetchone()[0] == worker_before
    assert db._conn.execute("SELECT 1 FROM sessions WHERE id IN "
                            "('private-session', 'private-usage', 'private-binding', 'private-worker')"
                            ).fetchone() is None
    owner = db._conn.execute(
        "SELECT parent_session_id, system_prompt_hash FROM sessions WHERE id = 'owner'").fetchone()
    assert owner["parent_session_id"] == "missing-parent"
    assert owner["system_prompt_hash"] == prompt_hash
    assert db._conn.execute(
        "SELECT content FROM messages WHERE session_id = 'private-session'").fetchone()[0] == "private transcript"
    # Only table names and counts leave the verb: no id, transcript or hash.
    rendered = repr(report)
    assert "private-session" not in rendered and prompt_hash not in rendered
    # Repeating it is the same read, and still changes nothing.
    assert store.maintenance.inspect_orphan_references() == report


def test_a_reclaimed_sweep_tombstone_never_resurrects_a_pinned_owner(store):
    db = store.holder()
    now = time.time()
    # A sweep deleted this id and left only its expiring marker, plus child rows
    # stranded by the same legacy FK-off delete.
    _fk_off_execute_commit(
        db,
        "INSERT INTO messages (session_id, role, content, timestamp) "
        "VALUES ('swept-owner', 'user', 'must survive', ?)",
        (now,),
    )
    store.state_meta.set(
        "gateway.retired_session.v1.swept-owner",
        json.dumps({"retired_at": now - 100_000, "expires": True, "own": True}))

    # The prune reclaims the aged-out tombstone: deletion history is now gone.
    db._execute_write(lambda conn: prune_retired_tombstones(conn, older_than=0))
    assert store.state_meta.get("gateway.retired_session.v1.swept-owner") is None

    report = store.maintenance.inspect_orphan_references()

    assert _violation_rows(report) == {("messages", "sessions"): 1}
    # No pinned stub resurrects the swept id, and the message is preserved.
    assert db._conn.execute("SELECT 1 FROM sessions WHERE id = 'swept-owner'").fetchone() is None
    assert db._conn.execute(
        "SELECT content FROM messages WHERE session_id = 'swept-owner'").fetchone()[0] == "must survive"


def test_a_binding_profile_never_creates_an_owner(store):
    db = store.holder()
    now = time.time()
    apply_telegram_topic_migration(db)
    # 'default' is the column default, not an ownership fact, and a named profile is
    # still only a routing hint: neither may manufacture a session.
    _binding(db, "default", "chat-default", "thread-default", "binding-default", now)
    _binding(db, "gamma", "chat-named", "thread-named", "binding-named", now)

    report = store.maintenance.inspect_orphan_references()

    assert _violation_rows(report) == {("telegram_dm_topic_bindings", "sessions"): 2}
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sessions WHERE id IN ('binding-default', 'binding-named')"
    ).fetchone()[0] == 0
    profiles = [row[0] for row in db._conn.execute(
        "SELECT profile_name FROM telegram_dm_topic_bindings ORDER BY session_id")]
    assert profiles == ["default", "gamma"]  # untouched


def test_the_report_is_empty_on_a_consistent_store(store):
    db = store.holder()
    create_session(db, "s1", source="cli")
    append_message(db, "s1", role="user", content="hello")

    report = store.maintenance.inspect_orphan_references()

    assert report.violations == () and report.total_rows == 0 and report.clean
    assert _fk_violations(db) == []


def test_a_failed_inspection_backs_off_instead_of_waiting_an_interval(store, monkeypatch, caplog):
    def boom():
        raise RuntimeError("inspect boom")

    monkeypatch.setattr(store.maintenance, "inspect_orphan_references", boom)
    first = session_retention.maybe_inspect_orphan_references(store, min_interval_hours=24)

    assert first["skipped"] is False and first["error"] == "inspect boom"
    # A failure never writes the success stamp, so it does not delay the retry a whole interval.
    assert store.state_meta.get("last_orphan_inspection") is None
    assert store.state_meta.get("orphan_inspection_failures") == "1"
    assert float(store.state_meta.get("orphan_inspection_retry_after")) > time.time()
    assert any("inspect boom" in record.getMessage() for record in caplog.records)

    # Inside the bounded retry window it is skipped...
    assert session_retention.maybe_inspect_orphan_references(store, min_interval_hours=24)["skipped"] is True
    # ...and once the window passes the retry runs, resetting the failure state on success.
    store.state_meta.set("orphan_inspection_retry_after", "0")
    monkeypatch.setattr(store.maintenance, "inspect_orphan_references", OrphanReferenceReport)
    second = session_retention.maybe_inspect_orphan_references(store, min_interval_hours=24)

    assert second["skipped"] is False and second["report"].clean
    assert store.state_meta.get("orphan_inspection_failures") == "0"
    assert store.state_meta.get("orphan_inspection_retry_after") == "0"
    assert store.state_meta.get("last_orphan_inspection") is not None
    assert session_retention.maybe_inspect_orphan_references(store, min_interval_hours=24)["skipped"] is True


def test_auto_prune_reports_orphans_without_repairing_them(backend, scope_a, tmp_path):
    store = backend.open(scope_a)
    db = store.holder()
    create_session(db, "old", source="cli")
    db._write_sql("UPDATE sessions SET ended_at = ?, started_at = ? WHERE id = 'old'",
                  (time.time() - 100 * 86400, time.time() - 100 * 86400))
    _fk_off_execute_commit(
        db,
        "INSERT INTO session_model_usage (session_id, model, billing_provider, api_call_count) "
        "VALUES ('ghost', 'm', 'p', 1)",
    )

    admin = backend.open_store_admin(scope_a, read_only=False)
    result = session_retention.run_auto_prune_and_vacuum(
        store, admin, store_home=scope_a.profile_dir,
        media_root=str(tmp_path / "media"), retention_days=90,
        sessions_dir=tmp_path / "sessions")

    assert result["pruned"] == 1
    assert _violation_rows(result["orphan_references"]) == {("session_model_usage", "sessions"): 1}
    assert db._conn.execute(
        "SELECT COUNT(*) FROM session_model_usage WHERE session_id = 'ghost'").fetchone()[0] == 1
    assert db._conn.execute("SELECT 1 FROM sessions WHERE id = 'ghost'").fetchone() is None
    assert store.state_meta.get("last_auto_prune") is not None


def test_a_failed_auto_prune_inspection_retries_before_the_next_prune(backend, scope_a, tmp_path, monkeypatch):
    store = backend.open(scope_a)
    monkeypatch.setattr(store.maintenance, "inspect_orphan_references",
                        lambda: (_ for _ in ()).throw(RuntimeError("inspect boom")))
    admin = backend.open_store_admin(scope_a, read_only=False)
    kwargs = dict(store_home=scope_a.profile_dir, media_root=str(tmp_path / "media"),
                  retention_days=90, sessions_dir=tmp_path / "sessions")
    session_retention.run_auto_prune_and_vacuum(store, admin, **kwargs)
    assert store.state_meta.get("last_auto_prune") is not None
    assert float(store.state_meta.get("orphan_inspection_retry_after")) > time.time()

    # The prune is now throttled, but the read-only probe's retry is not: with the
    # retry window elapsed it runs again in the same throttled pass.
    store.state_meta.set("orphan_inspection_retry_after", "0")
    calls = []
    monkeypatch.setattr(store.maintenance, "inspect_orphan_references",
                        lambda: calls.append(1) or OrphanReferenceReport())
    second = session_retention.run_auto_prune_and_vacuum(store, admin, **kwargs)
    assert second["skipped"] is True
    assert calls == [1]
