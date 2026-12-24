"""Regression: housekeeping does not open a profile's state.db unless a session pass is enabled.

The earlier #75194 port opened every existing profile database just to self-heal FK
orphans, even with ``auto_archive`` and ``auto_prune`` off. Opening can migrate (or
recover) the store, and the repair itself resurrected owners whose deletion history
was no longer knowable. With both flags off nothing may be opened, migrated or
repaired: the orphan rows stay exactly where they are for an explicit offline
recovery. Runs against a synthetic store under the test's sandboxed HERMES_HOME only.
"""

from __future__ import annotations

import sqlite3

from gateway.run import _housekeeping_state_db_maintenance
from hermes_constants import get_hermes_home
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.messages import append_message
from persistence.sqlite.conversation._store.sessions import create_session


def _default_state_db_path():
    return get_hermes_home() / "state.db"


def _seed_orphans(db_path):
    """Synthetic store with a dangling child edge and a ghost usage row (FK-off)."""
    holder = StoreHolder(db_path)
    try:
        create_session(holder, "parent", source="cli")
        create_session(holder, "child", source="cli", parent_session_id="parent")
        append_message(holder, "parent", role="user", content="parent transcript")
        conn = holder._conn
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("DELETE FROM sessions WHERE id = 'parent'")
        conn.execute(
            "INSERT INTO session_model_usage "
            "(session_id, model, billing_provider, api_call_count) "
            "VALUES ('ghost_session', 'test-model', 'test', 1)")
        conn.commit()
        conn.execute("PRAGMA foreign_keys=ON")
    finally:
        holder.close()


def _snapshot(db_path):
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return {
            "sessions": [tuple(row) for row in conn.execute(
                "SELECT id, source, pinned FROM sessions ORDER BY id")],
            "child_parent": conn.execute(
                "SELECT parent_session_id FROM sessions WHERE id = 'child'").fetchone()[0],
            "messages": conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
            "usage": conn.execute("SELECT COUNT(*) FROM session_model_usage").fetchone()[0],
            "meta": [tuple(row) for row in conn.execute(
                "SELECT key, value FROM state_meta WHERE key LIKE 'last_orphan%' "
                "OR key LIKE 'orphan_inspection%' ORDER BY key")],
        }
    finally:
        conn.close()


def test_flags_off_never_opens_or_repairs_an_existing_store(monkeypatch):
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: {"sessions": {}})
    db_path = _default_state_db_path()
    _seed_orphans(db_path)
    before = _snapshot(db_path)

    def refuse(*args, **kwargs):
        raise AssertionError("state.db must not be opened when no session pass is enabled")

    monkeypatch.setattr("persistence_assembly.open_persistence", refuse)
    _housekeeping_state_db_maintenance()

    # No owner was resurrected, no edge cleared, no row moved, no probe stamp written.
    assert _snapshot(db_path) == before


def test_flags_off_without_a_store_opens_nothing(monkeypatch):
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: {"sessions": {}})

    def refuse(*args, **kwargs):
        raise AssertionError("state.db must not be opened or created")

    monkeypatch.setattr("persistence_assembly.open_persistence", refuse)
    _housekeeping_state_db_maintenance()
    assert not _default_state_db_path().exists()
