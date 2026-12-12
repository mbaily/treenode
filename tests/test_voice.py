"""Tests for date templates, children:/path: selectors, voice_readout ops/sync,
web voice API/SPA endpoints, and TUI voice readout configuration."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from treenode.core import ops, sync as S, versioning as V, voice
from treenode.core.query import QueryError, expand_date_templates, run_query
from treenode.core.store import Store
from treenode.db.schema import SCHEMA_VERSION
from treenode.errors import NameConflictError, ValidationError
from treenode.io import json_io
from treenode.web.app import create_app
from treenode.web.server import Registry, Server


# ---- Date templates & children:/path: query selectors -----------------------

def test_expand_date_templates_formats_and_offsets() -> None:
    dt = datetime(2026, 12, 3, 14, 5, 9, tzinfo=timezone(timedelta(hours=11)))
    assert expand_date_templates("{{YYYY-MM-DD}}", dt) == "2026-12-03"
    assert expand_date_templates("{{yyyy-MM-DD}}", dt) == "2026-12-03"
    assert expand_date_templates("{{DD/MM/YYYY}}", dt) == "03/12/2026"
    assert expand_date_templates("{{D MMM YY}}", dt) == "3 Dec 26"
    assert expand_date_templates("{{dddd, MMMM Do, YYYY}}", dt) == "Thursday, December 3rd, 2026"
    assert expand_date_templates("{{dd}} {{ddd}} {{E}} {{d}} Q{{Q}}", dt) == "Th Thu 4 4 Q4"
    assert expand_date_templates("{{YYYY-[W]WW}}", dt) == "2026-W49"
    assert expand_date_templates("{{HH:mm:ss}} {{h:mm a}} {{A}}", dt) == "14:05:09 2:05 pm PM"
    assert expand_date_templates("{{%Y-%m-%d %a %b %-d %H:%M %p %%}}", dt) == "2026-12-03 Thu Dec 3 14:05 PM %"
    assert expand_date_templates("{{%F}} {{%T}} {{%G}}-W{{%V}}", dt) == "2026-12-03 14:05:09 2026-W49"

    # Relative offsets
    assert expand_date_templates("{{today:YYYY-MM-DD}}", dt) == "2026-12-03"
    assert expand_date_templates("{{yesterday:YYYY-MM-DD}}", dt) == "2026-12-02"
    assert expand_date_templates("{{tomorrow:YYYY-MM-DD}}", dt) == "2026-12-04"
    assert expand_date_templates("{{+7d:YYYY-MM-DD}}", dt) == "2026-12-10"
    assert expand_date_templates("{{-1w:YYYY-MM-DD}}", dt) == "2026-11-26"
    assert expand_date_templates("{{+1m:YYYY-MM-DD}}", dt) == "2027-01-03"
    assert expand_date_templates("{{-1y:YYYY}}", dt) == "2025"
    assert expand_date_templates("{{+2h:HH:mm}}", dt) == "16:05"

    # Errors
    with pytest.raises(QueryError):
        expand_date_templates("{{}}", dt)
    with pytest.raises(QueryError):
        expand_date_templates("{{+1d:}}", dt)


def test_children_path_and_date_template_queries() -> None:
    s = Store.memory()
    daily = ops.create_node(s, "Daily")
    day_today = ops.create_node(s, "2026-12-03", parent_id=daily)
    t1 = ops.create_node(s, "Buy fresh milk and eggs from market", parent_id=day_today)
    t1_sub = ops.create_node(s, "Grandchild detail should not appear in children:", parent_id=t1)
    t2 = ops.create_node(s, "Call dentist about Thursday checkup", parent_id=day_today)
    day_other = ops.create_node(s, "2026-12-04", parent_id=daily)
    t3 = ops.create_node(s, "Tomorrow task", parent_id=day_other)

    # Another node with human date format
    notes = ops.create_node(s, "Notes")
    human_day = ops.create_node(s, "Thu, 3 Dec 2026", parent_id=notes)
    h1 = ops.create_node(s, "Review design doc", parent_id=human_day)

    now = datetime(2026, 12, 3, 9, 0, tzinfo=timezone(timedelta(hours=11)))

    # children: selects direct children only (not grandchildren)
    assert run_query(s, 'children:"Daily/{{YYYY-MM-DD}}"', now=now) == [t1, t2]
    assert run_query(s, 'children:"{{YYYY-MM-DD}}"', now=now) == [t1, t2]
    # under: selects all descendants including grandchildren
    assert run_query(s, 'under:"Daily/{{YYYY-MM-DD}}"', now=now) == [t1, t1_sub, t2]
    # children: returns empty list (no error!) when target parent does not exist
    assert run_query(s, 'children:"Daily/{{-5d:YYYY-MM-DD}}"', now=now) == []
    # path: matches exact path or exact name, empty if missing
    assert run_query(s, 'path:"Daily/{{YYYY-MM-DD}}"', now=now) == [day_today]
    assert run_query(s, 'parent:(path:"Daily/{{YYYY-MM-DD}}")', now=now) == [t1, t2]
    assert run_query(s, 'path:"Daily/{{-5d:YYYY-MM-DD}}"', now=now) == []
    # Arbitrary date template + tomorrow offset
    assert run_query(s, 'children:"Notes/{{ddd, D MMM YYYY}}"', now=now) == [h1]
    assert run_query(s, 'children:"Daily/{{+1d:YYYY-MM-DD}}"', now=now) == [t3]


# ---- Voice readout evaluation & CRUD ops ------------------------------------

def test_take_first_words_and_format_text() -> None:
    assert voice.take_first_words("One   two\tthree four five", 3) == "One two three"
    assert voice.take_first_words("One two", 5) == "One two"
    assert voice.take_first_words("One   two three", 0) == "One two three"
    assert voice.format_voice_text("Morning", ["Buy milk", "Call dentist!", "Check mail?"]) == (
        "Buy milk. Call dentist! Check mail?"
    )
    assert voice.format_voice_text("Morning", []) == "No items for Morning."


def test_hashtag_speech_cleaning_splitting_and_skip_tags() -> None:
    # Joined suffixes & prefixes (no separators)
    assert voice.clean_hashtag_for_speech("loyolacrt") == "loyola court"
    assert voice.clean_hashtag_for_speech("smithst") == "smith street"
    assert voice.clean_hashtag_for_speech("chapelst") == "chapel street"
    assert voice.clean_hashtag_for_speech("sydneyrd") == "sydney road"
    assert voice.clean_hashtag_for_speech("oakave") == "oak avenue"
    assert voice.clean_hashtag_for_speech("riverdr") == "river drive"
    assert voice.clean_hashtag_for_speech("parkpl") == "park place"
    assert voice.clean_hashtag_for_speech("westln") == "west lane"
    assert voice.clean_hashtag_for_speech("marinepde") == "marine parade"
    assert voice.clean_hashtag_for_speech("northtce") == "north terrace"
    assert voice.clean_hashtag_for_speech("oakcres") == "oak crescent"
    assert voice.clean_hashtag_for_speech("princeshwy") == "princes highway"
    assert voice.clean_hashtag_for_speech("oakcct") == "oak circuit"
    assert voice.clean_hashtag_for_speech("mtwaverley") == "mount waverley"
    assert voice.clean_hashtag_for_speech("todo2026") == "todo 2026"

    # Separators & camelCase + leading/trailing/general abbreviations
    assert voice.clean_hashtag_for_speech("LoyolaCrt") == "Loyola court"
    assert voice.clean_hashtag_for_speech("loyola-crt") == "loyola court"
    assert voice.clean_hashtag_for_speech("GeorgeSt") == "George street"
    assert voice.clean_hashtag_for_speech("StKilda") == "saint Kilda"
    assert voice.clean_hashtag_for_speech("DrSmith") == "doctor Smith"
    assert voice.clean_hashtag_for_speech("home/errands") == "home errands"
    assert voice.clean_hashtag_for_speech("work/appt") == "work appointment"

    # Normal English words must NOT be falsely split
    for word in (
        "dentist", "checklist", "first", "west", "against", "whilst",
        "password", "record", "board", "project", "contact", "microwave",
        "lincoln", "acres", "nights", "urgent",
    ):
        assert voice.clean_hashtag_for_speech(word) == word

    # Full node name cleaning: clean tags vs skip_tags
    assert voice.clean_node_name_for_speech("Fix fence #loyolacrt #urgent") == "Fix fence loyola court urgent"
    assert voice.clean_node_name_for_speech("Fix fence #loyolacrt (#urgent)", skip_tags=True) == "Fix fence"
    # Tag-only node falls back to cleaned tag when skip_tags=True
    assert voice.clean_node_name_for_speech("#loyolacrt", skip_tags=True) == "loyola court"
    # Numeric #42 is not a hashtag
    assert voice.clean_node_name_for_speech("Invoice #42 #loyolacrt", skip_tags=True) == "Invoice #42"


def test_schema_v11_to_v12_migration(tmp_path: Path) -> None:
    p = tmp_path / "v11.db"
    s = Store.open(p)
    ops.save_voice_readout(s, "Morning", "is:root", 5)
    s.conn.execute("ALTER TABLE voice_readout DROP COLUMN skip_tags")
    s.conn.execute("UPDATE meta SET value = '11' WHERE key = 'schema_version'")
    s.close()

    s2 = Store.open(p)
    try:
        assert s2.scalar("SELECT value FROM meta WHERE key = 'schema_version'") == str(SCHEMA_VERSION)
        row = voice.find_voice_readout(s2, "Morning")
        assert row is not None and row["skip_tags"] == 0
        ops.update_voice_readout(s2, row["id"], skip_tags=True)
        assert voice.find_voice_readout(s2, "Morning")["skip_tags"] == 1
    finally:
        s2.close()


def test_voice_readout_ops_undo_redo_and_validation() -> None:
    s = Store.memory()
    v1 = ops.save_voice_readout(s, "Morning", 'children:"Daily/{{YYYY-MM-DD}}"', 4)
    v2 = ops.save_voice_readout(s, "Evening", "#evening", 0)
    rows = voice.list_voice_readouts(s)
    assert [r["name"] for r in rows] == ["Morning", "Evening"]
    assert rows[0]["max_words"] == 4
    assert rows[1]["max_words"] == 0

    # Upsert case-insensitively updates existing row
    v1_again = ops.save_voice_readout(s, "morning", 'children:"Daily/{{YYYY-MM-DD}}"', 6)
    assert v1_again == v1
    assert voice.find_voice_readout(s, "MORNING")["max_words"] == 6

    # Update, shift, delete + undo/redo
    ops.update_voice_readout(s, v1, name="AM Briefing", max_words=3)
    assert voice.find_voice_readout(s, "am briefing")["max_words"] == 3
    assert ops.shift_voice_readout(s, v1, 1) is True
    assert [r["id"] for r in voice.list_voice_readouts(s)] == [v2, v1]
    ops.delete_voice_readout(s, v2)
    assert [r["id"] for r in voice.list_voice_readouts(s)] == [v1]
    assert s.undo() is not None
    assert [r["id"] for r in voice.list_voice_readouts(s)] == [v2, v1]
    assert s.redo() is not None
    assert [r["id"] for r in voice.list_voice_readouts(s)] == [v1]

    # Validation errors
    with pytest.raises(ValidationError):
        ops.save_voice_readout(s, "", "#a", 5)
    with pytest.raises(ValidationError):
        ops.save_voice_readout(s, "bad/name", "#a", 5)
    with pytest.raises(ValidationError):
        ops.save_voice_readout(s, "BadQ", "", 5)
    with pytest.raises(ValidationError):
        ops.save_voice_readout(s, "Neg", "#a", -1)
    v3 = ops.save_voice_readout(s, "Other", "#b", 5)
    with pytest.raises(NameConflictError):
        ops.update_voice_readout(s, v3, name="am briefing")


# ---- Schema migration, snapshots, JSON I/O, sync ----------------------------

def test_schema_v10_to_v11_migration(tmp_path: Path) -> None:
    p = tmp_path / "v10.db"
    s = Store.open(p)
    ops.create_node(s, "Keep")
    s.conn.execute("DROP TABLE voice_readout")
    s.conn.execute("UPDATE meta SET value = '10' WHERE key = 'schema_version'")
    s.close()

    s2 = Store.open(p)
    try:
        assert s2.scalar("SELECT value FROM meta WHERE key = 'schema_version'") == str(SCHEMA_VERSION)
        vid = ops.save_voice_readout(s2, "Today", 'children:"{{YYYY-MM-DD}}"', 5)
        assert s2.get("voice_readout", vid)["name"] == "Today"
    finally:
        s2.close()


def test_schema_v12_to_v13_migration(tmp_path: Path) -> None:
    p = tmp_path / "v12.db"
    s = Store.open(p)
    ops.save_voice_readout(s, "Morning", "is:root", 5)
    s.conn.execute("ALTER TABLE voice_readout DROP COLUMN pinned")
    s.conn.execute("UPDATE meta SET value = '12' WHERE key = 'schema_version'")
    s.close()

    s2 = Store.open(p)
    try:
        assert s2.scalar("SELECT value FROM meta WHERE key = 'schema_version'") == str(SCHEMA_VERSION)
        row = voice.find_voice_readout(s2, "Morning")
        assert row is not None and row["pinned"] == 0
        ops.set_voice_readout_pinned(s2, row["id"], True)
        assert voice.find_voice_readout(s2, "Morning")["pinned"] == 1
        assert s2.undo() is not None
        assert voice.find_voice_readout(s2, "Morning")["pinned"] == 0
    finally:
        s2.close()


def test_voice_readout_db_snapshot_and_json_roundtrip() -> None:
    s = Store.memory()
    ops.create_node(s, "Alpha")
    vid = ops.save_voice_readout(s, "Morning", 'children:"Daily/{{YYYY-MM-DD}}"', 5)
    ops.set_voice_readout_pinned(s, vid, True)
    snap_id = V.create_db_snapshot(s, "with voice")
    exported = json_io.export(s)

    # Delete and restore via DB snapshot
    v = voice.find_voice_readout(s, "Morning")
    ops.delete_voice_readout(s, v["id"])
    assert voice.list_voice_readouts(s) == []
    V.restore_db_snapshot(s, snap_id, auto_snapshot=False)
    restored = voice.list_voice_readouts(s)
    assert len(restored) == 1
    assert restored[0]["name"] == "Morning"
    assert restored[0]["max_words"] == 5

    # Round-trip via JSON import into fresh store
    s2 = Store.memory()
    with s2.action("import") as tx:
        json_io.import_(tx, exported, None)
    imported = voice.list_voice_readouts(s2)
    assert len(imported) == 1
    assert imported[0]["name"] == "Morning"
    assert imported[0]["query"] == 'children:"Daily/{{YYYY-MM-DD}}"'
    assert imported[0]["max_words"] == 5
    assert imported[0]["pinned"] == 1


def test_voice_readout_sync_ops_and_lww() -> None:
    s = Store.memory()
    res = S.apply_sync_ops(
        s,
        "client-a",
        [
            {
                "op_id": "op1",
                "type": "voice_readout.save",
                "ts": "2026-12-03T10:00:00.000000Z",
                "payload": {"temp_id": -1, "name": "Morning", "query": "#todo", "max_words": 4},
            },
            {
                "op_id": "op2",
                "type": "voice_readout.update",
                "ts": "2026-12-03T10:00:01.000000Z",
                "payload": {"readout_id": -1, "name": "Daily", "query": 'children:"{{YYYY-MM-DD}}"', "max_words": 7},
            },
            {
                "op_id": "op2b",
                "type": "voice_readout.pin",
                "ts": "2026-12-03T10:00:02.000000Z",
                "payload": {"readout_id": -1, "pinned": True},
            },
        ],
    )
    assert res["ok"] is True
    vid = res["id_map"]["voice_readout"]["-1"]
    row = s.get("voice_readout", vid)
    assert row["name"] == "Daily"
    assert row["max_words"] == 7
    assert row["pinned"] == 1

    # Stale update from older timestamp is LWW-skipped
    res_stale = S.apply_sync_ops(
        s,
        "client-b",
        [
            {
                "op_id": "op3",
                "type": "voice_readout.update",
                "ts": "2026-12-03T09:00:00.000000Z",
                "payload": {"readout_id": vid, "name": "Stale", "query": "#x", "max_words": 2},
            },
        ],
    )
    assert res_stale["results"][0]["status"] == "lww_skipped"
    assert s.get("voice_readout", vid)["name"] == "Daily"

    # Delete
    res_del = S.apply_sync_ops(
        s,
        "client-a",
        [
            {
                "op_id": "op4",
                "type": "voice_readout.delete",
                "ts": "2026-12-03T10:00:05.000000Z",
                "payload": {"readout_id": vid},
            },
        ],
    )
    assert res_del["results"][0]["status"] == "applied"
    assert s.get("voice_readout", vid) is None


# ---- Web API & SPA routes (including multi-DB + prefix + iOS Shortcuts) -----

def test_web_voice_endpoints_and_ios_shortcuts(tmp_path: Path) -> None:
    s = Store.memory()
    today_utc = datetime.now(UTC).strftime("%Y-%m-%d")
    daily = ops.create_node(s, "Daily")
    day = ops.create_node(s, today_utc, parent_id=daily)
    ops.create_node(s, "Buy organic oat milk and fresh sourdough bread", parent_id=day)
    ops.create_node(s, "Schedule quarterly dentist appointment soon", parent_id=day)
    ops.save_voice_readout(s, "Morning", 'children:"Daily/{{YYYY-MM-DD}}"', 3)

    app = create_app(s)
    client = TestClient(app)

    # Plain-text default for iOS Shortcuts ("Get Contents of URL" -> "Speak Text")
    r_txt = client.get("/api/voice/morning?tz=UTC")
    assert r_txt.status_code == 200
    assert r_txt.headers["content-type"].startswith("text/plain")
    assert r_txt.text == "Buy organic oat. Schedule quarterly dentist."

    # JSON via ?format=json
    r_json = client.get("/api/voice/Morning?format=json&tz=UTC")
    assert r_json.status_code == 200
    data = r_json.json()
    assert data["ok"] is True
    assert data["name"] == "Morning"
    assert data["max_words"] == 3
    assert data["count"] == 2
    assert [it["spoken"] for it in data["items"]] == [
        "Buy organic oat",
        "Schedule quarterly dentist",
    ]
    assert data["text"] == "Buy organic oat. Schedule quarterly dentist."

    # JSON via Accept header (supports both unencoded `+00:00` and `%2B00:00`)
    r_acc = client.get("/api/voice/Morning?tz=+00:00", headers={"Accept": "application/json"})
    assert r_acc.status_code == 200
    assert r_acc.json()["count"] == 2
    r_enc = client.get("/api/voice/Morning?tz=%2B00:00", headers={"Accept": "application/json"})
    assert r_enc.status_code == 200
    assert r_enc.json()["count"] == 2

    # List endpoint & prefix awareness
    r_list = client.get("/api/voice", headers={"X-Forwarded-Prefix": "/treenode_web"})
    assert r_list.status_code == 200
    items = r_list.json()["readouts"]
    assert len(items) == 1
    assert items[0]["url"] == "/treenode_web/voice/Morning"
    assert items[0]["api_url"] == "/treenode_web/api/voice/Morning"

    # 404 for unknown readout (plain text and JSON)
    assert client.get("/api/voice/DoesNotExist").status_code == 404
    r_404_json = client.get("/api/voice/DoesNotExist?format=json")
    assert r_404_json.status_code == 404
    assert r_404_json.json()["ok"] is False

    # Invalid timezone returns 400
    assert client.get("/api/voice/Morning?tz=Mars/Olympus").status_code == 400

    # SPA routes serve HTML
    assert client.get("/voice").status_code == 200
    assert client.get("/voice/Morning").status_code == 200

    # Multi-DB server mount
    db_path = tmp_path / "work.db"
    st = Store.open(db_path)
    ops.create_node(st, "Top Task One Two Three Four")
    ops.save_voice_readout(st, "Top", "is:root", 2)
    st.close()
    reg = Registry()
    reg.add(db_path, "work")
    try:
        mc = TestClient(Server(reg))
        mr = mc.get("/work/api/voice/top")
        assert mr.status_code == 200
        assert mr.text == "Top Task."
        assert mc.get("/work/voice/top").status_code == 200
    finally:
        reg.close_all()


# ---- TUI config screen & :voice command -------------------------------------

def test_tui_voice_command_and_screen(tmp_path: Path) -> None:
    from treenode.config import Config, DEFAULTS
    from treenode.ui.app import TreenodeApp
    from treenode.ui.screens.lists import VoiceReadoutsScreen

    async def _run() -> None:
        p = tmp_path / "tui.db"
        s = Store.open(p)
        ops.create_node(s, "Buy milk and eggs")
        cfg = Config(DEFAULTS)
        app = TreenodeApp(s, cfg)
        try:
            async with app.run_test() as pilot:
                # :voice add via command line
                await app.tree_screen.run_command("voice add Morning 2 is:root")
                row = voice.find_voice_readout(s, "Morning")
                assert row is not None
                assert row["max_words"] == 2
                assert row["query"] == "is:root"

                # :voice opens VoiceReadoutsScreen
                await app.tree_screen.run_command("voice")
                await pilot.pause()
                assert isinstance(app.screen, VoiceReadoutsScreen)
                assert len(app.screen.items) == 1

                # Toggle skip_tags with t and favourite/pin with p
                await pilot.press("t")
                await pilot.pause()
                assert voice.find_voice_readout(s, "Morning")["skip_tags"] == 1
                await pilot.press("p")
                await pilot.pause()
                assert voice.find_voice_readout(s, "Morning")["pinned"] == 1

                # Delete with x
                await pilot.press("x")
                await pilot.pause()
                assert voice.list_voice_readouts(s) == []

                # Undo restores it
                await pilot.press("u")
                await pilot.pause()
                assert len(voice.list_voice_readouts(s)) == 1

                # Back to tree and :voice delete
                await pilot.press("q")
                await pilot.pause()
                await app.tree_screen.run_command("voice delete Morning")
                assert voice.list_voice_readouts(s) == []
        finally:
            s.close()

    asyncio.run(_run())


def test_tui_voice_preview_and_full_matches(store):
    from uihelp import run_ui

    nid = ops.create_node(store, "Buy #shop milk today")
    ops.save_voice_readout(store, "Errands", "#shop", 2, skip_tags=True)

    async def scenario(ui):
        await ui.cmd("voices")
        await ui.press("enter")
        assert ui.screen.lst.get_row(0).plain == "Buy milk."
        await ui.press("enter")
        assert ui.cursor_name == "Buy #shop milk today"
        await ui.cmd("voices")
        await ui.press("f")
        assert ui.screen.ids == [nid]

    run_ui(store, scenario)
