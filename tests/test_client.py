import asyncio
import hashlib
import hmac
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest
from nio import (
    InviteMemberEvent,
    RoomLeaveError,
    RoomReadMarkersError,
    RoomReadMarkersResponse,
)
from nio.events.room_events import Event, RoomMessageText, RoomSpaceChildEvent

from matrixcli.client import (
    STATE_SAVE_INTERVAL,
    MatrixSession,
    Message,
    NeedsPassword,
    fold_edits,
    unread_summary,
)

ME = "@me:example.org"
ALICE = "@alice:example.org"
BOB = "@bob:example.org"


def text_event(event_id, sender, ts, body, relates=None, unsigned=None):
    content = {"msgtype": "m.text", "body": body}
    if relates:
        content["m.relates_to"] = relates
    event = {
        "type": "m.room.message",
        "event_id": event_id,
        "sender": sender,
        "origin_server_ts": ts,
        "content": content,
    }
    if unsigned:
        event["unsigned"] = unsigned
    return RoomMessageText.from_dict(event)


def edit_source(event_id, sender, ts, new_body, target):
    """The wire form of an m.replace edit, as senders write it: the new text in
    m.new_content, and a "* "-prefixed copy in body for clients that do not
    understand edits."""
    return {
        "type": "m.room.message",
        "event_id": event_id,
        "sender": sender,
        "origin_server_ts": ts,
        "content": {
            "msgtype": "m.text",
            "body": f"* {new_body}",
            "m.new_content": {"msgtype": "m.text", "body": new_body},
            "m.relates_to": {"rel_type": "m.replace", "event_id": target},
        },
    }


class PagingHttp:
    """A fake aiohttp session that serves /relations pages keyed by the `from`
    token in the URL ("" for the first page), so a test can check that
    load_thread/load_edits follow next_batch across pages."""

    def __init__(self, pages):
        self.pages = pages
        self.urls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def get(self, url, headers=None, **kw):
        self.urls.append(url)
        token = url.split("from=")[1].split("&")[0] if "from=" in url else ""
        payload = self.pages[token]

        async def _json():
            return payload

        class Ctx:
            async def __aenter__(ctx):
                return SimpleNamespace(status=200, json=_json)

            async def __aexit__(ctx, *a):
                return False

        return Ctx()


class FakeAccountDataHttp:
    """A fake aiohttp session for the m.direct helpers: a GET that returns a
    fixed (status, body) and a PUT that records every body it is handed, so a
    test can assert whether (and what) _add_direct dared to write."""

    def __init__(self, get_status, get_body=None):
        self.get_status = get_status
        self.get_body = get_body
        self.put_bodies = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    @staticmethod
    def _ctx(status, body):
        class Resp:
            def __init__(self):
                self.status = status

            async def json(self):
                return body

        class Ctx:
            async def __aenter__(self):
                return Resp()

            async def __aexit__(self, *a):
                return False

        return Ctx()

    def get(self, url, headers=None, **kw):
        return self._ctx(self.get_status, self.get_body)

    def put(self, url, headers=None, json=None, **kw):
        self.put_bodies.append(json)
        return self._ctx(200, None)


class TestEntry:
    def test_dm_via_m_direct(self, session, fake_room):
        room = fake_room("!a:hs", users={ME: {}, ALICE: {}}, names={ALICE: "Alice"})
        session.direct_by_room["!a:hs"] = ALICE
        e = session._entry(room)
        assert e.is_direct and e.person == ALICE and e.title == "Alice"

    def test_dm_via_two_member_fallback(self, session, fake_room):
        room = fake_room("!a:hs", users={ME: {}, ALICE: {}})
        e = session._entry(room)
        assert e.is_direct and e.person == ALICE

    def test_group_room(self, session, fake_room):
        room = fake_room(
            "!g:hs", display_name="general", users={ME: {}, ALICE: {}, BOB: {}}
        )
        e = session._entry(room)
        assert not e.is_direct and e.person is None and e.title == "general"

    def test_space_and_favourite_and_unread(self, session, fake_room):
        room = fake_room(
            "!s:hs",
            room_type="m.space",
            unread=2,
            highlights=1,
            tags={"m.favourite": {}},
        )
        e = session._entry(room)
        # notification_count already includes highlights, so unread is 2,
        # not 2 + 1.
        assert e.is_space and e.is_favourite and e.unread == 2


class TestDashboard:
    def test_dms_dedup_per_person_keeps_newest_and_merges_unread(
        self, session, fake_room
    ):
        old = fake_room("!old:hs", users={ME: {}, ALICE: {}}, unread=5)
        new = fake_room("!new:hs", users={ME: {}, ALICE: {}})
        session.client.rooms.update({"!old:hs": old, "!new:hs": new})
        session.state["last_event_ts"] = {"!old:hs": 100, "!new:hs": 200}
        dms = session.dashboard()["dms"]
        assert [e.room_id for e in dms] == ["!new:hs"]
        assert dms[0].unread == 5

    def test_dms_sorted_most_recent_first(self, session, fake_room):
        a = fake_room("!a:hs", users={ME: {}, ALICE: {}})
        b = fake_room("!b:hs", users={ME: {}, BOB: {}})
        session.client.rooms.update({"!a:hs": a, "!b:hs": b})
        session.state["last_event_ts"] = {"!a:hs": 100, "!b:hs": 200}
        dms = session.dashboard()["dms"]
        assert [e.room_id for e in dms] == ["!b:hs", "!a:hs"]

    def test_favourites_exclude_spaces(self, session, fake_room):
        fav = fake_room("!f:hs", tags={"m.favourite": {}})
        space = fake_room("!s:hs", room_type="m.space", tags={"m.favourite": {}})
        plain = fake_room("!p:hs")
        session.client.rooms.update(
            {"!f:hs": fav, "!s:hs": space, "!p:hs": plain}
        )
        favs = session.dashboard()["favourites"]
        assert [e.room_id for e in favs] == ["!f:hs"]

    def test_space_rooms_union_children_and_parents(self, session, fake_room):
        space = fake_room("!s:hs", room_type="m.space", children={"!child:hs"})
        child = fake_room("!child:hs")
        viaparent = fake_room("!via:hs", parents={"!s:hs"})
        dm = fake_room("!dm:hs", users={ME: {}, ALICE: {}}, parents={"!s:hs"})
        session.client.rooms.update(
            {
                "!s:hs": space,
                "!child:hs": child,
                "!via:hs": viaparent,
                "!dm:hs": dm,
            }
        )
        rooms = session.dashboard("!s:hs")["space_rooms"]
        assert {e.room_id for e in rooms} == {"!child:hs", "!via:hs"}

    def test_space_rooms_include_hierarchy_fallback(self, session, fake_room):
        # nio drops malformed m.space.child links; the cached /hierarchy map fills in.
        space = fake_room("!s:hs", room_type="m.space")
        orphan = fake_room("!orphan:hs")
        session.client.rooms.update({"!s:hs": space, "!orphan:hs": orphan})
        session.space_children["!s:hs"] = {"!orphan:hs", "!notjoined:hs"}
        rooms = session.dashboard("!s:hs")["space_rooms"]
        assert {e.room_id for e in rooms} == {"!orphan:hs"}

    def test_others_lists_rooms_outside_every_space(self, session, fake_room):
        # Rooms linked via any of the three link kinds are not orphans.
        space = fake_room("!s:hs", room_type="m.space", children={"!child:hs"})
        child = fake_room("!child:hs")
        viaparent = fake_room("!via:hs", parents={"!s:hs"})
        fallback = fake_room("!fb:hs")
        dm = fake_room("!dm:hs", users={ME: {}, ALICE: {}})
        orphan = fake_room("!weoi:hs")
        # A parent pointer at an unjoined space does not rescue a room.
        stray = fake_room("!stray:hs", parents={"!unjoined:hs"})
        session.client.rooms.update(
            {
                "!s:hs": space,
                "!child:hs": child,
                "!via:hs": viaparent,
                "!fb:hs": fallback,
                "!dm:hs": dm,
                "!weoi:hs": orphan,
                "!stray:hs": stray,
            }
        )
        session.space_children["!s:hs"] = {"!fb:hs"}
        others = session.dashboard()["others"]
        assert {e.room_id for e in others} == {"!weoi:hs", "!stray:hs"}

    def test_recent_lists_last_opened_first_capped_at_five(
        self, session, fake_room
    ):
        for i in range(7):
            rid = f"!r{i}:hs"
            session.client.rooms[rid] = fake_room(rid, display_name=f"room{i}")
            session.state["last_opened_ts"][rid] = 100 + i
        session.client.rooms["!s:hs"] = fake_room("!s:hs", room_type="m.space")
        session.state["last_opened_ts"]["!s:hs"] = 1000
        session.client.rooms["!never:hs"] = fake_room("!never:hs")
        recent = session.dashboard()["recent"]
        assert [e.room_id for e in recent] == [
            "!r6:hs", "!r5:hs", "!r4:hs", "!r3:hs", "!r2:hs"
        ]


class TestRecordRoomTimestamps:
    def test_records_ts_and_event_id_and_persists(self, session, fake_room):
        resp = SimpleNamespace(
            rooms=SimpleNamespace(
                join={
                    "!a:hs": SimpleNamespace(
                        timeline=SimpleNamespace(
                            events=[
                                SimpleNamespace(server_timestamp=100, event_id="$1"),
                                SimpleNamespace(server_timestamp=300, event_id="$2"),
                            ]
                        )
                    )
                }
            )
        )
        session._record_room_timestamps(resp)
        assert session.state["last_event_ts"]["!a:hs"] == 300
        assert session.last_event_id["!a:hs"] == "$2"
        assert session.cfg.load_state()["last_event_ts"]["!a:hs"] == 300

    def test_older_ts_does_not_regress_but_event_id_follows_stream(self, session):
        session.state["last_event_ts"]["!a:hs"] = 500
        session.last_event_id["!a:hs"] = "$new"
        resp = SimpleNamespace(
            rooms=SimpleNamespace(
                join={
                    "!a:hs": SimpleNamespace(
                        timeline=SimpleNamespace(
                            events=[
                                SimpleNamespace(server_timestamp=100, event_id="$skewed")
                            ]
                        )
                    )
                }
            )
        )
        session._record_room_timestamps(resp)
        # The timestamp never regresses, but the event id follows stream order.
        assert session.state["last_event_ts"]["!a:hs"] == 500
        assert session.last_event_id["!a:hs"] == "$skewed"


class TestFindRoom:
    def test_by_id_and_alias(self, session, fake_room):
        room = fake_room("!a:hs", canonical_alias="#general:hs")
        session.client.rooms["!a:hs"] = room
        assert session.find_room("!a:hs").room_id == "!a:hs"
        assert session.find_room("#general:hs").room_id == "!a:hs"
        assert session.find_room("#nope:hs") is None


class TestSearch:
    def test_matches_title_person_and_id(self, session, fake_room):
        dm = fake_room("!dm:hs", users={ME: {}, ALICE: {}}, names={ALICE: "Alice"})
        session.direct_by_room["!dm:hs"] = ALICE
        group = fake_room("!g:hs", display_name="general chat")
        session.client.rooms.update({"!dm:hs": dm, "!g:hs": group})
        assert [e.room_id for e in session.search("alice")] == ["!dm:hs"]
        assert [e.room_id for e in session.search("general")] == ["!g:hs"]
        assert [e.room_id for e in session.search("!dm")] == ["!dm:hs"]
        assert session.search("   ") == []

    def test_accent_insensitive(self, session, fake_room):
        agnes = fake_room(
            "!a:hs", users={ME: {}, ALICE: {}}, names={ALICE: "IC_\u00c1gnes_N\u00e9meth"}
        )
        session.direct_by_room["!a:hs"] = ALICE
        mares = fake_room("!m:hs", display_name="ITC-Martin Mare\u0161")
        session.client.rooms.update({"!a:hs": agnes, "!m:hs": mares})
        assert [e.room_id for e in session.search("agnes")] == ["!a:hs"]
        assert [e.room_id for e in session.search("nemeth")] == ["!a:hs"]
        assert [e.room_id for e in session.search("mares")] == ["!m:hs"]
        assert [e.room_id for e in session.search("\u00c1gnes")] == ["!a:hs"]

    def test_scoped_search_covers_the_whole_section(self, session, fake_room):
        fav_a = fake_room("!fa:hs", display_name="alpha team", tags={"m.favourite": {}})
        fav_b = fake_room("!fb:hs", display_name="beta team", tags={"m.favourite": {}})
        other = fake_room("!o:hs", display_name="alpha misc")
        session.client.rooms.update(
            {"!fa:hs": fav_a, "!fb:hs": fav_b, "!o:hs": other}
        )
        session.state["last_opened_ts"]["!o:hs"] = 100
        session.state["last_opened_ts"]["!fb:hs"] = 200
        # An empty scoped query lists the full section; global stays empty.
        assert {e.room_id for e in session.search("", "favourites")} == {
            "!fa:hs",
            "!fb:hs",
        }
        assert session.search("") == []
        # A scoped query matches only inside its section.
        assert [e.room_id for e in session.search("alpha", "favourites")] == ["!fa:hs"]
        assert [e.room_id for e in session.search("team", "recent")] == ["!fb:hs"]
        # Recents keep the section's order: most recently opened first.
        assert [e.room_id for e in session.search("", "recent")] == ["!fb:hs", "!o:hs"]


class TestMessageIndex:
    def test_merges_archives_and_live_windows(self, session, fake_room):
        room = fake_room("!a:hs", display_name="general chat")
        session.client.rooms["!a:hs"] = room
        old = Message(sender="@a:hs", sender_name="A", body="archived",
                      ts=100, event_id="$old")
        live = Message(sender="@b:hs", sender_name="B", body="live",
                       ts=200, event_id="$live")
        session.archives["!a:hs"] = {"$old": old}
        session.timelines["!a:hs"].append(live)
        # A cached room that no longer resolves to a joined room stays out.
        session.archives["!gone:hs"] = {"$x": old}
        pairs = session.message_index()
        assert [(e.room_id, m.event_id) for e, m in pairs] == [
            ("!a:hs", "$old"),
            ("!a:hs", "$live"),
        ]
        assert pairs[0][0].title == "general chat"


class TestBackfillAll:
    def test_skips_spaces_and_finished_rooms(self, session, fake_room):
        session.client.rooms.update(
            {
                "!r1:hs": fake_room("!r1:hs", display_name="one"),
                "!r2:hs": fake_room("!r2:hs", display_name="two"),
                "!s:hs": fake_room("!s:hs", display_name="a space",
                                   room_type="m.space"),
            }
        )
        session.archive_done.add("!r2:hs")
        kicked = []
        session.start_backfill = kicked.append
        assert session.backfill_all() == 1
        assert kicked == ["!r1:hs"]
        # A finished-but-stale room needs its head re-covered, so it counts.
        session.archive_stale.add("!r2:hs")
        kicked.clear()
        assert session.backfill_all() == 2
        assert sorted(kicked) == ["!r1:hs", "!r2:hs"]


class TestReadMarker:
    def test_fully_read_skips_thread_replies_and_their_edits(self, session):
        posted = []

        async def room_read_markers(room_id, fully_read_event=None, read_event=None):
            posted.append((room_id, fully_read_event, read_event))

        session.client.room_read_markers = room_read_markers
        main = Message(sender="@a:hs", sender_name="A", body="main",
                       ts=100, event_id="$main")
        reply = Message(sender="@b:hs", sender_name="B", body="in thread",
                        ts=200, event_id="$reply", thread_root="$main")
        edit = Message(sender="@b:hs", sender_name="B", body="in thread v2",
                       ts=300, event_id="$edit", replaces="$reply")
        session.timelines["!a:hs"].extend([main, reply, edit])
        session.last_event_id["!a:hs"] = "$latest-reaction"
        asyncio.run(session._send_read_marker("!a:hs", 0))
        # The marker must land on a main-timeline row the divider can find;
        # the receipt still names the true latest event.
        assert posted == [("!a:hs", "$main", "$latest-reaction")]

    def test_edit_with_an_unknown_target_is_skipped(self, session):
        # An edit whose target is outside the loaded window (target is None)
        # must not anchor the marker; the real main row below it should.
        posts = []

        async def room_read_markers(room_id, fully_read_event=None, read_event=None):
            posts.append(fully_read_event)
            return RoomReadMarkersResponse(room_id)

        session.client.room_read_markers = room_read_markers
        main = Message(sender="@a:hs", sender_name="A", body="main",
                       ts=100, event_id="$main")
        edit = Message(sender="@a:hs", sender_name="A", body="v2", ts=300,
                       event_id="$edit", replaces="$outside-window")
        session.timelines["!a:hs"].extend([main, edit])
        session.last_event_id["!a:hs"] = "$react"
        asyncio.run(session._send_read_marker("!a:hs", 0))
        assert posts == ["$main"]

    def test_no_safe_main_row_sends_a_raw_receipt_but_no_fully_read(self, session):
        # Every cached row is a thread reply: a fully_read marker there would
        # misplace the divider, so only an UNTHREADED public read receipt goes
        # out, as a raw m.read POST (nio's room_read_markers always attaches
        # m.fully_read, which Synapse 400s on a thread-reply event).
        markers = []
        posts = []

        async def room_read_markers(room_id, fully_read_event=None, read_event=None):
            markers.append((fully_read_event, read_event))
            return RoomReadMarkersResponse(room_id)

        async def get_json(method, path, body=None):
            posts.append((method, path, body))
            return {}

        session.client.room_read_markers = room_read_markers
        session._get_json = get_json
        reply = Message(sender="@b:hs", sender_name="B", body="in thread",
                        ts=100, event_id="$reply", thread_root="$root")
        session.timelines["!a:hs"].append(reply)
        session.last_event_id["!a:hs"] = "$react"
        asyncio.run(session._send_read_marker("!a:hs", 0))
        assert markers == []  # never routed through the fully_read endpoint
        assert posts == [
            ("POST", "/_matrix/client/v3/rooms/%21a%3Ahs/read_markers", {"m.read": "$react"})
        ]
        # No m.fully_read and no thread_id anywhere in the receipt.
        assert "m.fully_read" not in posts[0][2] and "thread_id" not in posts[0][2]
        assert session._marker_sent["!a:hs"] == "$react"  # {} is a success

    def test_error_response_is_not_recorded_as_sent_but_throttles(self, session):
        # nio hands back an error OBJECT on 5xx/403 (it does not raise), so a
        # failed post must leave _marker_sent clear and the next refresh retry.
        # The attempt still stamps _marker_time, so a persistent error retries
        # at most once per window, not once per sync tick.
        async def failing(room_id, fully_read_event=None, read_event=None):
            return RoomReadMarkersError("boom")

        session.client.room_read_markers = failing
        session.timelines["!a:hs"].append(
            Message(sender="@a:hs", sender_name="A", body="hi", ts=1, event_id="$m")
        )
        session.last_event_id["!a:hs"] = "$m"
        asyncio.run(session._send_read_marker("!a:hs", 0))
        assert "!a:hs" not in session._marker_sent
        assert "!a:hs" in session._marker_time  # throttle stamped on failure

        async def ok(room_id, fully_read_event=None, read_event=None):
            return RoomReadMarkersResponse(room_id)

        session.client.room_read_markers = ok
        asyncio.run(session._send_read_marker("!a:hs", 0))
        assert session._marker_sent["!a:hs"] == "$m"


class TestSanitize:
    def test_clean_strips_escape_and_bidi_keeps_newline_tab(self):
        from matrixcli.client import _clean

        assert "\x1b" not in _clean("a\x1b]52;c;x\x1b\\b")
        assert _clean("a\x7f\x9bb") == "ab"
        assert _clean("a‮b⁦c") == "abc"
        assert _clean("a\nb\tc") == "a\nb\tc"
        assert _clean(None) == ""

    def test_message_body_and_sender_are_sanitized(self, session, fake_room):
        room = fake_room("!a:hs", names={ALICE: "Ali\x1b[31mce"})
        session.client.rooms["!a:hs"] = room
        ev = text_event("$1", ALICE, 100, "hi\x1b[2Jthere")
        asyncio.run(session._on_message(room, ev))
        msg = session.timelines["!a:hs"][-1]
        assert "\x1b" not in msg.body
        assert "\x1b" not in msg.sender_name

    def test_entry_title_is_sanitized(self, session, fake_room):
        room = fake_room("!r:hs", display_name="Room\x1b]0;pwned\x07", room_type=None)
        e = session._entry(room)
        assert "\x1b" not in e.title


class TestSasEmoji:
    """vodozemac's emoji_indices are the final SAS indices and map straight
    onto the emoji table; nio's get_emoji() scrambles them, so _sas_emoji
    bypasses it."""

    def _fake_sas(self, indices):
        return SimpleNamespace(
            _extra_info="MATRIX_KEY_VERIFICATION_SAS|...",
            established_sas=SimpleNamespace(
                bytes=lambda info: SimpleNamespace(emoji_indices=list(indices))
            ),
        )

    def test_maps_indices_directly_to_emoji_table(self):
        from matrixcli.client import _sas_emoji

        # These indices are a real SAS run that matched Element (Tree, Flower,
        # Panda, Rocket, Apple, Octopus, Train).
        emoji = _sas_emoji(self._fake_sas([16, 15, 8, 54, 24, 13, 51]))
        assert [name for _, name in emoji] == [
            "Tree",
            "Flower",
            "Panda",
            "Rocket",
            "Apple",
            "Octopus",
            "Train",
        ]

    def test_does_not_reinterpret_indices_as_bytes(self):
        # get_emoji() would regroup these into 6-bit chunks; we must not.
        from matrixcli.client import _sas_emoji
        from nio.crypto.sas import Sas

        indices = [1, 2, 3, 4, 5, 6, 7]
        emoji = _sas_emoji(self._fake_sas(indices))
        assert [g for g, _ in emoji] == [Sas.emoji[i][0] for i in indices]


class TestLoadHistory:
    def run(self, session, room_id="!a:hs", limit=10, chunk=()):
        async def fake_room_messages(*args, **kwargs):
            return SimpleNamespace(chunk=list(chunk))

        session.client.room_messages = fake_room_messages
        return asyncio.run(session.load_history(room_id, limit=limit))

    def test_member_fetch_runs_in_background(self, session, fake_room):
        # /joined_members can take seconds; history must not wait for it.
        room = fake_room("!a:hs")
        room.members_synced = False
        session.client.rooms["!a:hs"] = room
        calls = []
        repainted = []
        session.on_members_loaded = repainted.append

        async def main():
            release = asyncio.Event()

            async def fake_joined_members(room_id):
                calls.append(room_id)
                await release.wait()
                room._names[ALICE] = "Alice"
                room.members_synced = True
                return SimpleNamespace()

            async def fake_room_messages(*args, **kwargs):
                return SimpleNamespace(chunk=[text_event("$1", ALICE, 100, "hi")])

            session.client.joined_members = fake_joined_members
            session.client.room_messages = fake_room_messages
            msgs = await session.load_history("!a:hs", limit=10)
            # History arrived while the member fetch was still blocked.
            assert [m.event_id for m in msgs] == ["$1"]
            assert [m.sender_name for m in msgs] == [ALICE]
            release.set()
            for _ in range(5):
                await asyncio.sleep(0)

        asyncio.run(main())
        assert calls == ["!a:hs"]
        assert [m.sender_name for m in session.timelines["!a:hs"]] == ["Alice"]
        assert repainted == ["!a:hs"]

    def test_quiet_room_absent_from_rooms_map_still_gets_names(self, session):
        # A resumed sync omits quiet rooms; load_history must register the
        # room itself so the member fetch runs and names resolve.
        repainted = []
        session.on_members_loaded = repainted.append

        async def main():
            async def fake_joined_members(room_id):
                room = session.client.rooms[room_id]
                room.add_member(ALICE, "Alice", None)
                room.members_synced = True
                return SimpleNamespace()

            async def fake_room_messages(*args, **kwargs):
                return SimpleNamespace(chunk=[text_event("$1", ALICE, 100, "hi")])

            session.client.joined_members = fake_joined_members
            session.client.room_messages = fake_room_messages
            await session.load_history("!quiet:hs", limit=10)
            for _ in range(5):
                await asyncio.sleep(0)

        asyncio.run(main())
        assert "!quiet:hs" in session.client.rooms
        assert [m.sender_name for m in session.timelines["!quiet:hs"]] == ["Alice"]
        assert repainted == ["!quiet:hs"]

    def test_failed_member_fetch_only_costs_names(self, session, fake_room):
        room = fake_room("!a:hs")
        room.members_synced = False
        session.client.rooms["!a:hs"] = room
        repainted = []
        session.on_members_loaded = repainted.append

        async def main():
            async def fake_joined_members(room_id):
                raise RuntimeError("server hiccup")

            async def fake_room_messages(*args, **kwargs):
                return SimpleNamespace(chunk=[text_event("$1", ALICE, 100, "hi")])

            session.client.joined_members = fake_joined_members
            session.client.room_messages = fake_room_messages
            msgs = await session.load_history("!a:hs", limit=10)
            for _ in range(5):
                await asyncio.sleep(0)
            return msgs

        msgs = asyncio.run(main())
        assert [m.event_id for m in msgs] == ["$1"]
        assert repainted == []
        # The in-flight guard was released, so a later open can retry.
        assert "!a:hs" not in session._member_fetches

    def test_reloads_serve_the_cache_after_the_first_fetch(self, session):
        # Once the initial window is merged, the sync-fed cache is authoritative.
        calls = []

        async def fake_room_messages(*args, **kwargs):
            calls.append(1)
            return SimpleNamespace(chunk=[text_event("$1", ALICE, 100, "hi")])

        session.client.room_messages = fake_room_messages
        first = asyncio.run(session.load_history("!a:hs", limit=10))
        again = asyncio.run(session.load_history("!a:hs", limit=10))
        assert [m.event_id for m in first] == ["$1"]
        assert [m.event_id for m in again] == ["$1"]
        assert len(calls) == 1

    def test_gappy_sync_refetches_even_with_a_full_cache(self, session):
        # A full cache must not mask the hole a limited sync left.
        calls = []

        async def fake_room_messages(*args, **kwargs):
            calls.append(1)
            return SimpleNamespace(chunk=[text_event("$s", ALICE, 5000, "srv")])

        session.client.room_messages = fake_room_messages
        for i in range(12):
            session.timelines["!a:hs"].append(
                Message(
                    sender=ALICE,
                    sender_name="Alice",
                    body=f"m{i}",
                    ts=i + 1,
                    event_id=f"${i}",
                )
            )
        gappy = SimpleNamespace(
            rooms=SimpleNamespace(
                join={
                    "!a:hs": SimpleNamespace(
                        timeline=SimpleNamespace(events=[], limited=True)
                    )
                }
            )
        )
        session._record_room_timestamps(gappy)
        asyncio.run(session.load_history("!a:hs", limit=10))
        assert len(calls) == 1

    def test_gap_landing_mid_fetch_leaves_the_room_unloaded(self, session):
        # The merged window cannot hold the skipped events; stay unloaded.
        async def main():
            async def fake_room_messages(*args, **kwargs):
                gappy = SimpleNamespace(
                    rooms=SimpleNamespace(
                        join={
                            "!a:hs": SimpleNamespace(
                                timeline=SimpleNamespace(events=[], limited=True)
                            )
                        }
                    )
                )
                session._record_room_timestamps(gappy)
                return SimpleNamespace(chunk=[text_event("$1", ALICE, 100, "hi")])

            session.client.room_messages = fake_room_messages
            await session.load_history("!a:hs", limit=10)

        asyncio.run(main())
        assert "!a:hs" not in session.history_loaded

    def test_decrypted_fetch_beats_cached_placeholder(self, session):
        # A refetch can decrypt what the cached placeholder could not; it wins.
        session.timelines["!a:hs"].append(
            Message(
                sender=ALICE,
                sender_name="Alice",
                body="[encrypted: no key for this message]",
                ts=100,
                event_id="$1",
                undecryptable=True,
            )
        )
        async def fake_room_messages(*args, **kwargs):
            return SimpleNamespace(chunk=[text_event("$1", ALICE, 100, "secret")])

        session.client.room_messages = fake_room_messages
        msgs = asyncio.run(session.load_history("!a:hs", limit=10))
        assert [m.body for m in msgs] == ["secret"]

    def test_history_merge_protects_real_text_but_heals_a_placeholder(self, session):
        # The crux of the undecryptable flag: a REAL message whose text starts
        # with "[encrypted" (undecryptable=False) must survive a server
        # deletion tombstone, while a genuine no-key placeholder
        # (undecryptable=True) is still replaced by the readable server copy.
        session.timelines["!a:hs"].extend([
            Message(sender=ALICE, sender_name="Alice",
                    body="[encrypted] the launch code is 1234", ts=100,
                    event_id="$real"),
            Message(sender=ALICE, sender_name="Alice",
                    body="[encrypted: no key for this message]", ts=200,
                    event_id="$ph", undecryptable=True),
        ])
        redacted = {
            "type": "m.room.message", "event_id": "$real", "sender": ALICE,
            "origin_server_ts": 100, "content": {},
            "unsigned": {"redacted_because": {
                "type": "m.room.redaction", "event_id": "$r", "sender": ALICE,
                "origin_server_ts": 400, "redacts": "$real", "content": {},
            }},
        }

        async def fake_room_messages(*args, **kwargs):
            return SimpleNamespace(chunk=[
                Event.parse_event(redacted),
                text_event("$ph", ALICE, 200, "now readable"),
            ])

        session.client.room_messages = fake_room_messages
        msgs = asyncio.run(session.load_history("!a:hs", limit=10))
        rows = {m.event_id: m for m in msgs}
        # Real text kept, deletion marked.
        assert rows["$real"].body == "[encrypted] the launch code is 1234"
        assert rows["$real"].redacted_ts == 400
        # Genuine placeholder healed by the readable copy.
        assert rows["$ph"].body == "now readable"

    def test_gappy_sync_forces_a_refetch(self, session):
        # A limited sync skipped events: the cache has a hole, so refetch.
        calls = []

        async def fake_room_messages(*args, **kwargs):
            calls.append(1)
            return SimpleNamespace(chunk=[text_event("$1", ALICE, 100, "hi")])

        session.client.room_messages = fake_room_messages
        asyncio.run(session.load_history("!a:hs", limit=10))
        gappy = SimpleNamespace(
            rooms=SimpleNamespace(
                join={
                    "!a:hs": SimpleNamespace(
                        timeline=SimpleNamespace(events=[], limited=True)
                    )
                }
            )
        )
        session._record_room_timestamps(gappy)
        asyncio.run(session.load_history("!a:hs", limit=10))
        assert len(calls) == 2

    def test_cached_only_never_touches_the_network(self, session):
        async def fake_room_messages(*args, **kwargs):
            raise AssertionError("cached_only must not fetch")

        session.client.room_messages = fake_room_messages
        assert asyncio.run(session.load_history("!a:hs", cached_only=True)) == []
        session.timelines["!a:hs"].append(
            Message(sender=ALICE, sender_name="Alice", body="hi", ts=100, event_id="$1")
        )
        msgs = asyncio.run(session.load_history("!a:hs", cached_only=True))
        assert [m.event_id for m in msgs] == ["$1"]

    def test_merges_on_event_id_and_keeps_same_timestamp_messages(self, session):
        # Server returns newest-first; two distinct events share ts=100.
        chunk = [
            text_event("$3", BOB, 200, "newest"),
            text_event("$2", ALICE, 100, "same ts"),
            text_event("$1", BOB, 100, "also same ts"),
        ]
        msgs = self.run(session, chunk=chunk)
        assert [m.event_id for m in msgs] == ["$1", "$2", "$3"]
        assert [m.body for m in msgs] == ["also same ts", "same ts", "newest"]

    def test_cached_version_wins_over_fetched(self, session):
        cached = Message(
            sender=ALICE,
            sender_name="Alice",
            body="decrypted",
            ts=100,
            event_id="$1",
        )
        session.timelines["!a:hs"].append(cached)
        chunk = [text_event("$1", ALICE, 100, "from server")]
        msgs = self.run(session, chunk=chunk)
        assert [m.body for m in msgs] == ["decrypted"]

    def test_merged_history_is_written_back_to_cache(self, session):
        chunk = [text_event("$1", ALICE, 100, "hi")]
        self.run(session, chunk=chunk)
        assert [m.event_id for m in session.timelines["!a:hs"]] == ["$1"]

    def test_thread_metadata_is_extracted(self, session):
        chunk = [
            text_event(
                "$reply",
                ALICE,
                200,
                "in thread",
                relates={"rel_type": "m.thread", "event_id": "$root"},
            ),
            text_event(
                "$root",
                BOB,
                100,
                "root",
                unsigned={"m.relations": {"m.thread": {"count": 7}}},
            ),
        ]
        msgs = self.run(session, chunk=chunk)
        by_id = {m.event_id: m for m in msgs}
        assert by_id["$reply"].thread_root == "$root"
        assert by_id["$root"].thread_root == ""
        assert by_id["$root"].thread_count == 7

    def test_reply_fallback_is_stripped_and_quoted(self, session, fake_room):
        session.client.rooms["!a:hs"] = fake_room(
            "!a:hs", names={ALICE: "Alice"}
        )
        chunk = [
            text_event(
                "$reply",
                BOB,
                200,
                "> <@alice:example.org> original text\n"
                "> second quoted line\n"
                "\n"
                "the actual reply",
                relates={"m.in_reply_to": {"event_id": "$orig"}},
            ),
        ]
        m = self.run(session, chunk=chunk)[0]
        assert m.body == "the actual reply"
        assert m.reply_to == "$orig"
        assert m.reply_name == "Alice"
        assert m.reply_snippet == "original text"

    def test_reply_without_fallback_keeps_body_and_target(self, session):
        chunk = [
            text_event(
                "$reply",
                ALICE,
                200,
                "just the reply",
                relates={"m.in_reply_to": {"event_id": "$orig"}},
            )
        ]
        m = self.run(session, chunk=chunk)[0]
        assert m.body == "just the reply"
        assert m.reply_to == "$orig"
        assert m.reply_name == ""
        assert m.reply_snippet == ""

    def test_thread_falling_back_pointer_is_not_a_reply(self, session):
        chunk = [
            text_event(
                "$t",
                ALICE,
                200,
                "in thread",
                relates={
                    "rel_type": "m.thread",
                    "event_id": "$root",
                    "is_falling_back": True,
                    "m.in_reply_to": {"event_id": "$latest"},
                },
            )
        ]
        m = self.run(session, chunk=chunk)[0]
        assert m.reply_to == ""
        assert m.body == "in thread"

    def test_explicit_thread_reply_is_a_reply(self, session):
        chunk = [
            text_event(
                "$t",
                ALICE,
                200,
                "answering you",
                relates={
                    "rel_type": "m.thread",
                    "event_id": "$root",
                    "is_falling_back": False,
                    "m.in_reply_to": {"event_id": "$target"},
                },
            )
        ]
        m = self.run(session, chunk=chunk)[0]
        assert m.reply_to == "$target"

    def test_quoted_own_mxid_in_fallback_is_not_a_mention(self, session):
        # Our own id in the quoted fallback must not count as a mention.
        chunk = [
            text_event(
                "$reply",
                ALICE,
                200,
                f"> <{ME}> what I said\n\nagreed",
                relates={"m.in_reply_to": {"event_id": "$mine"}},
            )
        ]
        m = self.run(session, chunk=chunk)[0]
        assert m.body == "agreed"
        assert not m.mentions_me

    def test_media_metadata_is_extracted(self, session):
        ev = Event.parse_event(
            {
                "type": "m.room.message",
                "event_id": "$img",
                "sender": ALICE,
                "origin_server_ts": 100,
                "room_id": "!a:hs",
                "content": {
                    "msgtype": "m.image",
                    "body": "photo.jpg",
                    "url": "mxc://hs/abc",
                    "info": {"size": 2048, "mimetype": "image/jpeg"},
                },
            }
        )
        msgs = self.run(session, chunk=[ev])
        m = msgs[0]
        assert m.media_url == "mxc://hs/abc"
        assert m.media_name == "photo.jpg"
        assert m.media_size == 2048
        assert m.media_crypt is None

    def test_short_circuits_on_full_cache(self, session):
        for i in range(5):
            session.timelines["!a:hs"].append(
                Message(sender=ALICE, sender_name="A", body=str(i), ts=i, event_id=f"${i}")
            )

        async def boom(*args, **kwargs):
            raise AssertionError("should not hit the network")

        session.client.room_messages = boom
        msgs = asyncio.run(session.load_history("!a:hs", limit=5))
        assert [m.body for m in msgs] == ["0", "1", "2", "3", "4"]


def reaction_event(event_id, sender, ts, target):
    return Event.parse_event(
        {
            "type": "m.reaction",
            "event_id": event_id,
            "sender": sender,
            "origin_server_ts": ts,
            "content": {
                "m.relates_to": {
                    "rel_type": "m.annotation",
                    "event_id": target,
                    "key": "👍",
                }
            },
        }
    )


class TestLoadHistoryStarvedWindow:
    """A raw /messages window says nothing about how many rows it paints:
    reactions and redactions never become Messages, and thread replies
    collapse out of the normal view, so a flood can starve the first window
    of main-timeline messages."""

    def serve(self, session, windows):
        """Serve each (chunk, end) in turn and record the start tokens."""
        calls = []

        async def fake_room_messages(room_id, start, direction, limit):
            calls.append(start)
            chunk, end = windows[min(len(calls) - 1, len(windows) - 1)]
            return SimpleNamespace(chunk=list(chunk), end=end)

        session.client.room_messages = fake_room_messages
        return calls

    def test_reaction_flood_paginates_to_real_messages(self, session):
        flood = [
            reaction_event(f"$r{i}", ALICE, 300 - i, "$old") for i in range(10)
        ]
        older = [
            text_event(f"${i}", ALICE, 200 - i, f"msg {i}") for i in range(10)
        ]
        calls = self.serve(session, [(flood, "t1"), (older, "t2")])
        msgs = asyncio.run(session.load_history("!a:hs", limit=10))
        assert calls == ["", "t1"]
        assert len(msgs) == 10
        assert all(m.body.startswith("msg") for m in msgs)
        # load_older must continue from the deepest window consumed, not
        # refetch the flood.
        assert session.pagination_tokens["!a:hs"] == "t2"

    def test_thread_heavy_tail_extends_the_returned_slice(self, session):
        threads = [
            text_event(
                f"$t{i}",
                ALICE,
                300 - i,
                f"reply {i}",
                relates={"rel_type": "m.thread", "event_id": "$root"},
            )
            for i in range(7)
        ]
        first = threads + [
            text_event(f"$m{i}", BOB, 250 - i, f"main {i}") for i in range(3)
        ]
        older = [
            text_event(f"$o{i}", BOB, 200 - i, f"older {i}") for i in range(5)
        ]
        self.serve(session, [(first, "t1"), (older, "t2")])
        msgs = asyncio.run(session.load_history("!a:hs", limit=10))
        # The slice grows past `limit` entries until it holds limit // 2
        # main-timeline messages; the thread replies ride along inside it.
        assert sum(1 for m in msgs if not m.thread_root) == 5
        assert sum(1 for m in msgs if m.thread_root) == 7

    def test_quiet_room_still_costs_one_round_trip(self, session):
        chunk = [text_event(f"${i}", ALICE, 200 - i, f"m{i}") for i in range(6)]
        calls = self.serve(session, [(chunk, "t1")])
        msgs = asyncio.run(session.load_history("!a:hs", limit=10))
        assert len(calls) == 1
        assert len(msgs) == 6

    def test_pagination_stops_at_start_of_history(self, session):
        flood = [
            reaction_event(f"$r{i}", ALICE, 300 - i, "$old") for i in range(10)
        ]
        calls = self.serve(session, [(flood, "t1"), ([], None)])
        msgs = asyncio.run(session.load_history("!a:hs", limit=10))
        assert calls == ["", "t1"]
        assert msgs == []
        assert session.pagination_done["!a:hs"]

    def test_error_mid_pagination_keeps_the_windows_that_arrived(self, session):
        from nio.responses import RoomMessagesError

        chunk = [text_event("$1", ALICE, 100, "hi")]
        calls = []

        async def fake_room_messages(room_id, start, direction, limit):
            calls.append(start)
            if len(calls) == 1:
                return SimpleNamespace(chunk=list(chunk), end="t1")
            return RoomMessagesError("boom")

        session.client.room_messages = fake_room_messages
        msgs = asyncio.run(session.load_history("!a:hs", limit=10))
        assert [m.event_id for m in msgs] == ["$1"]
        assert len(calls) == 2

    def test_thread_only_cache_does_not_short_circuit(self, session):
        # A cache of nothing but thread replies must not satisfy the reload.
        for i in range(10):
            session.timelines["!a:hs"].append(
                Message(
                    sender=ALICE,
                    sender_name="A",
                    body=f"reply {i}",
                    ts=100 + i,
                    event_id=f"$t{i}",
                    thread_root="$root",
                )
            )
        chunk = [text_event(f"$m{i}", BOB, 90 - i, f"main {i}") for i in range(6)]
        calls = self.serve(session, [(chunk, "t1")])
        msgs = asyncio.run(session.load_history("!a:hs", limit=10))
        assert len(calls) == 1
        # The slice walks back to limit // 2 main-timeline messages.
        assert sum(1 for m in msgs if not m.thread_root) == 5

    def test_floor_unreachable_returns_everything_held(self, session):
        # Fewer messages than the floor: return what exists, do not loop.
        chunk = [text_event(f"${i}", ALICE, 200 - i, f"m{i}") for i in range(3)]
        calls = self.serve(session, [(chunk, "t1"), ([], None)])
        msgs = asyncio.run(session.load_history("!a:hs", limit=10))
        assert calls == ["", "t1"]
        assert [m.body for m in msgs] == ["m2", "m1", "m0"]
        assert session.pagination_done["!a:hs"]

    def test_pagination_is_capped_at_timeline_cap_raw_events(self, session):
        from matrixcli.client import TIMELINE_CAP

        # Endless reactions must stop at the raw-event budget.
        flood = [
            reaction_event(f"$r{i}", ALICE, 300 - i, "$old") for i in range(10)
        ]
        calls = self.serve(session, [(flood, "next")])
        msgs = asyncio.run(session.load_history("!a:hs", limit=10))
        assert len(calls) == TIMELINE_CAP // 10
        assert msgs == []

    def test_overflow_write_back_folds_the_evicted_redacted_row(self, session):
        from matrixcli.client import TIMELINE_CAP

        # 200 cached rows whose oldest is a redacted row with preserved text.
        tl = session.timelines["!a:hs"]
        redacted = Message(sender=ALICE, sender_name="A", body="the secret",
                           ts=1000, event_id="$0", redacted_ts=5)
        tl.append(redacted)
        for i in range(1, TIMELINE_CAP):
            tl.append(Message(sender=ALICE, sender_name="A", body=f"m{i}",
                              ts=1000 + i, event_id=f"${i}"))
        # A gap forces a real fetch past the big-cache early return.
        session.gap_gen["!a:hs"] = 1
        chunk = [text_event(f"$n{i}", BOB, 2000 + i, f"new{i}") for i in range(10)]

        async def fake_room_messages(*args, **kwargs):
            return SimpleNamespace(chunk=list(chunk), end="t_end")

        session.client.room_messages = fake_room_messages
        asyncio.run(session.load_history("!a:hs", limit=10))
        # 210 merged rows overflow the cap; the oldest 10 (redacted $0 among
        # them) are dropped from the deque but folded into the archive first.
        kept = session.archives["!a:hs"]["$0"]
        assert kept.body == "the secret" and kept.redacted_ts == 5
        tl = session.timelines["!a:hs"]
        assert len(tl) == TIMELINE_CAP
        assert all(m.event_id != "$0" for m in tl)

    def test_write_back_under_the_cap_folds_nothing(self, session):
        tl = session.timelines["!a:hs"]
        for i in range(50):
            tl.append(Message(sender=ALICE, sender_name="A", body=f"m{i}",
                              ts=1000 + i, event_id=f"${i}"))
        session.gap_gen["!a:hs"] = 1
        chunk = [text_event(f"$n{i}", BOB, 2000 + i, f"new{i}") for i in range(10)]

        async def fake_room_messages(*args, **kwargs):
            return SimpleNamespace(chunk=list(chunk), end="t_end")

        session.client.room_messages = fake_room_messages
        asyncio.run(session.load_history("!a:hs", limit=10))
        # 60 merged rows fit under the cap: nothing is evicted, so no fold and
        # no archive is created.
        assert "!a:hs" not in session.archives

    def test_starved_cached_only_paint_serves_the_whole_cache(self, session):
        for i in range(3):
            session.timelines["!a:hs"].append(
                Message(
                    sender=BOB,
                    sender_name="B",
                    body=f"main {i}",
                    ts=50 + i,
                    event_id=f"$m{i}",
                )
            )
        for i in range(10):
            session.timelines["!a:hs"].append(
                Message(
                    sender=ALICE,
                    sender_name="A",
                    body=f"reply {i}",
                    ts=100 + i,
                    event_id=f"$t{i}",
                    thread_root="$root",
                )
            )

        async def boom(*args, **kwargs):
            raise AssertionError("cached_only must not fetch")

        session.client.room_messages = boom
        msgs = asyncio.run(session.load_history("!a:hs", limit=10, cached_only=True))
        # A plain [-limit:] tail would be thread replies only; the slice
        # keeps reaching back, here to the whole cache.
        assert len(msgs) == 13
        assert sum(1 for m in msgs if not m.thread_root) == 3


class TestThreads:
    def test_send_attaches_thread_relation(self, session):
        sent = {}

        async def fake_room_send(room_id, message_type, content, **kwargs):
            sent["content"] = content
            return SimpleNamespace(event_id="$new")

        session.client.room_send = fake_room_send
        ok, event_id = asyncio.run(
            session.send(
                "!a:hs", "hi", thread_root="$root", thread_latest="$last"
            )
        )
        assert ok and event_id == "$new"
        rel = sent["content"]["m.relates_to"]
        assert rel["rel_type"] == "m.thread"
        assert rel["event_id"] == "$root"
        assert rel["is_falling_back"] is True
        assert rel["m.in_reply_to"] == {"event_id": "$last"}
        # The local echo carries the thread root so the main timeline can
        # keep it collapsed.
        echo = list(session.timelines["!a:hs"])[-1]
        assert echo.event_id == "$new" and echo.thread_root == "$root"

    def test_explicit_reply_in_thread_clears_fallback(self, session):
        sent = {}

        async def fake_room_send(room_id, message_type, content, **kwargs):
            sent["content"] = content
            return SimpleNamespace(event_id="$new")

        session.client.room_send = fake_room_send
        asyncio.run(
            session.send(
                "!a:hs", "hi", reply_to="$target", thread_root="$root"
            )
        )
        rel = sent["content"]["m.relates_to"]
        assert rel["is_falling_back"] is False
        assert rel["m.in_reply_to"] == {"event_id": "$target"}

    def test_reply_mentions_the_target_sender(self, session):
        session.timelines["!a:hs"].append(
            Message(sender=BOB, sender_name="B", body="original", ts=100,
                    event_id="$target")
        )
        sent = {}

        async def fake_room_send(room_id, message_type, content, **kwargs):
            sent["content"] = content
            return SimpleNamespace(event_id="$new")

        session.client.room_send = fake_room_send
        asyncio.run(session.send("!a:hs", "re", reply_to="$target"))
        assert sent["content"]["m.mentions"] == {"user_ids": [BOB]}

    def test_self_reply_adds_no_mention(self, session):
        # Replying to your own message must not ping yourself: conventional
        # clients omit the sender from m.mentions on a self-reply.
        session.timelines["!a:hs"].append(
            Message(sender=ME, sender_name="Me", body="mine", ts=100,
                    event_id="$target")
        )
        sent = {}

        async def fake_room_send(room_id, message_type, content, **kwargs):
            sent["content"] = content
            return SimpleNamespace(event_id="$new")

        session.client.room_send = fake_room_send
        asyncio.run(session.send("!a:hs", "re", reply_to="$target"))
        assert "m.mentions" not in sent["content"]

    def test_thread_fallback_without_reply_adds_no_mention(self, session):
        sent = {}

        async def fake_room_send(room_id, message_type, content, **kwargs):
            sent["content"] = content
            return SimpleNamespace(event_id="$new")

        session.client.room_send = fake_room_send
        asyncio.run(
            session.send("!a:hs", "hi", thread_root="$root", thread_latest="$last")
        )
        assert "m.mentions" not in sent["content"]

    def test_thread_follows_pagination_across_pages(self, session, monkeypatch):
        def reply(eid, ts):
            return {
                "type": "m.room.message",
                "event_id": eid,
                "sender": BOB,
                "origin_server_ts": ts,
                "content": {
                    "msgtype": "m.text",
                    "body": "hi",
                    "m.relates_to": {"rel_type": "m.thread", "event_id": "$root"},
                },
            }

        pages = {
            "": {"chunk": [reply("$r1", 200)], "next_batch": "tok2"},
            "tok2": {"chunk": [reply("$r2", 300)]},
        }
        fake = PagingHttp(pages)
        monkeypatch.setattr(
            "matrixcli.client.aiohttp.ClientSession", lambda **kw: fake
        )
        msgs = asyncio.run(session.load_thread("!a:hs", self._root()))
        assert [m.event_id for m in msgs] == ["$root", "$r1", "$r2"]
        assert len(fake.urls) == 2  # both pages fetched

    def test_non_string_next_batch_does_not_raise(self, session, monkeypatch):
        # A hostile/buggy server sends next_batch as an int; quote() would then
        # raise TypeError uncaught out of a bare worker. The guard stops cleanly
        # after the first page instead.
        pages = {"": {"chunk": [{"n": 1}], "next_batch": 123}}
        fake = PagingHttp(pages)
        monkeypatch.setattr(
            "matrixcli.client.aiohttp.ClientSession", lambda **kw: fake
        )
        out = asyncio.run(
            session._fetch_relations("!a:hs", "$e", "m.thread", 50)
        )
        assert out == [{"n": 1}]
        assert len(fake.urls) == 1

    def test_pagination_stops_at_the_overall_deadline(self, session, monkeypatch):
        # next_batch never runs out, so without the deadline the walk would run
        # the full max_pages; the budget cuts it off after the first page.
        now = {"t": 0.0}
        monkeypatch.setattr(
            "matrixcli.client.time.monotonic", lambda: now["t"]
        )
        urls = []

        class Http:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def get(self, url, headers=None, **kw):
                urls.append(url)
                now["t"] = 100.0  # past the ~18s deadline after one page

                async def _json():
                    return {"chunk": [{"n": len(urls)}], "next_batch": "loop"}

                class Ctx:
                    async def __aenter__(c):
                        return SimpleNamespace(status=200, json=_json)

                    async def __aexit__(c, *a):
                        return False

                return Ctx()

        monkeypatch.setattr(
            "matrixcli.client.aiohttp.ClientSession", lambda **kw: Http()
        )
        out = asyncio.run(
            session._fetch_relations("!a:hs", "$e", "m.thread", 50)
        )
        assert len(urls) == 1
        assert out == [{"n": 1}]

    def test_load_thread_falls_back_to_cache_when_offline(
        self, session, monkeypatch
    ):
        class Boom:
            def __init__(self, *args, **kwargs):
                raise aiohttp.ClientError("no network")

        monkeypatch.setattr("matrixcli.client.aiohttp.ClientSession", Boom)
        root = Message(
            sender=ALICE, sender_name="A", body="root", ts=100, event_id="$root"
        )
        for i, (eid, troot) in enumerate(
            [("$r1", "$root"), ("$other", "$elsewhere"), ("$r2", "$root")]
        ):
            session.timelines["!a:hs"].append(
                Message(
                    sender=BOB,
                    sender_name="B",
                    body=f"m{i}",
                    ts=200 + i,
                    event_id=eid,
                    thread_root=troot,
                )
            )
        msgs = asyncio.run(session.load_thread("!a:hs", root))
        assert [m.event_id for m in msgs] == ["$root", "$r1", "$r2"]

    def _root(self):
        return Message(
            sender=ALICE, sender_name="A", body="root", ts=100, event_id="$root"
        )

    def test_thread_merge_takes_the_servers_edit_fold_over_a_stale_cache(
        self, session, monkeypatch
    ):
        # Cached wins on identity but must not revert the folded edit text.
        reply_source = {
            "type": "m.room.message",
            "event_id": "$r1",
            "sender": BOB,
            "origin_server_ts": 200,
            "content": {
                "msgtype": "m.text",
                "body": "old text",
                "m.relates_to": {"rel_type": "m.thread", "event_id": "$root"},
            },
            "unsigned": {
                "m.relations": {
                    "m.replace": edit_source("$e", BOB, 300, "new text", "$r1")
                }
            },
        }
        fake = TestRefreshSpaceChildren.FakeHttp({"chunk": [reply_source]})
        monkeypatch.setattr(
            "matrixcli.client.aiohttp.ClientSession", lambda **kw: fake
        )
        session.timelines["!a:hs"].append(
            Message(
                sender=BOB, sender_name="B", body="old text", ts=200,
                event_id="$r1", thread_root="$root",
            )
        )
        msgs = asyncio.run(session.load_thread("!a:hs", self._root()))
        (reply,) = [m for m in msgs if m.event_id == "$r1"]
        assert reply.body == "new text"
        assert reply.edited_ts == 300
        assert reply.original_body == "old text"

    def test_thread_includes_cached_live_edits_so_the_screen_can_fold_them(
        self, session, monkeypatch
    ):
        # /relations never returns live edits; they must ride along from cache.
        class Boom:
            def __init__(self, *args, **kwargs):
                raise aiohttp.ClientError("no network")

        monkeypatch.setattr("matrixcli.client.aiohttp.ClientSession", Boom)
        session.timelines["!a:hs"].extend(
            [
                Message(
                    sender=BOB, sender_name="B", body="old", ts=200,
                    event_id="$r1", thread_root="$root",
                ),
                Message(
                    sender=BOB, sender_name="B", body="new", ts=300,
                    event_id="$e", replaces="$r1",
                ),
            ]
        )
        msgs = asyncio.run(session.load_thread("!a:hs", self._root()))
        assert [m.event_id for m in msgs] == ["$root", "$r1", "$e"]
        folded = fold_edits(msgs)
        assert [(m.event_id, m.body) for m in folded] == [
            ("$root", "root"),
            ("$r1", "new"),
        ]

    def test_thread_merge_carries_a_deletion_the_cache_missed(
        self, session, monkeypatch
    ):
        reply_source = {
            "type": "m.room.message",
            "event_id": "$r1",
            "sender": BOB,
            "origin_server_ts": 200,
            "content": {},
            "unsigned": {
                "redacted_because": {
                    "type": "m.room.redaction",
                    "event_id": "$del",
                    "sender": BOB,
                    "origin_server_ts": 400,
                    "redacts": "$r1",
                    "content": {},
                }
            },
        }
        fake = TestRefreshSpaceChildren.FakeHttp({"chunk": [reply_source]})
        monkeypatch.setattr(
            "matrixcli.client.aiohttp.ClientSession", lambda **kw: fake
        )
        session.timelines["!a:hs"].append(
            Message(
                sender=BOB, sender_name="B", body="kept text", ts=200,
                event_id="$r1", thread_root="$root",
            )
        )
        msgs = asyncio.run(session.load_thread("!a:hs", self._root()))
        (reply,) = [m for m in msgs if m.event_id == "$r1"]
        # Deletion learned from the server, text kept from the cache.
        assert reply.redacted_ts == 400
        assert reply.body == "kept text"


class TestToMessageEncrypted:
    def test_wrapper_thread_info_survives_failed_decrypt(self, session):
        # Thread info lives on the wrapper and must survive a failed decrypt.

        ev = Event.parse_event(
            {
                "type": "m.room.encrypted",
                "event_id": "$enc",
                "sender": ALICE,
                "origin_server_ts": 100,
                "room_id": "!a:hs",
                "content": {
                    "algorithm": "m.megolm.v1.aes-sha2",
                    "ciphertext": "xxx",
                    "device_id": "DEV",
                    "sender_key": "k",
                    "session_id": "s",
                    "m.relates_to": {"rel_type": "m.thread", "event_id": "$root"},
                },
                "unsigned": {"m.relations": {"m.thread": {"count": 5}}},
            }
        )
        m = session._to_message(None, ev)
        assert m is not None
        assert m.thread_root == "$root"
        assert m.thread_count == 5
        assert "encrypted" in m.body

    def test_messages_fetch_grafts_wrapper_unsigned_onto_decrypted(self, session):
        # nio drops the wrapper's unsigned on decrypt; the wrap grafts it back.

        wrapper = Event.parse_event(
            {
                "type": "m.room.encrypted",
                "event_id": "$enc",
                "sender": ALICE,
                "origin_server_ts": 100,
                "room_id": "!a:hs",
                "content": {
                    "algorithm": "m.megolm.v1.aes-sha2",
                    "ciphertext": "xxx",
                    "device_id": "DEV",
                    "sender_key": "k",
                    "session_id": "s",
                },
                "unsigned": {"m.relations": {"m.thread": {"count": 7}}},
            }
        )
        decrypted = text_event(
            "$enc", ALICE, 100, "hi", unsigned={"transaction_id": "t1"}
        )
        session.client.olm = SimpleNamespace(
            _decrypt_megolm_no_error=lambda e: decrypted
        )
        resp = SimpleNamespace(chunk=[wrapper])
        session.client._handle_messages_response(resp)
        assert resp.chunk[0] is decrypted
        unsigned = decrypted.source["unsigned"]
        assert unsigned["m.relations"]["m.thread"]["count"] == 7
        # Only the decrypted event's transaction_id is grafted in.
        assert unsigned["transaction_id"] == "t1"

    def test_server_m_relations_beats_a_forged_copy_in_the_ciphertext(self, session):
        # The sender's self-reported m.relations inside the ciphertext must
        # never override the server's authoritative aggregation on the wrapper.
        wrapper = Event.parse_event(
            {
                "type": "m.room.encrypted",
                "event_id": "$enc",
                "sender": ALICE,
                "origin_server_ts": 100,
                "room_id": "!a:hs",
                "content": {
                    "algorithm": "m.megolm.v1.aes-sha2",
                    "ciphertext": "xxx",
                    "device_id": "DEV",
                    "sender_key": "k",
                    "session_id": "s",
                },
                "unsigned": {"m.relations": {"m.thread": {"count": 7}}},
            }
        )
        decrypted = text_event(
            "$enc",
            ALICE,
            100,
            "hi",
            unsigned={
                "transaction_id": "t1",
                "m.relations": {"m.thread": {"count": 999}},
            },
        )
        session.client.olm = SimpleNamespace(
            _decrypt_megolm_no_error=lambda e: decrypted
        )
        session.client._handle_messages_response(SimpleNamespace(chunk=[wrapper]))
        unsigned = decrypted.source["unsigned"]
        assert unsigned["m.relations"]["m.thread"]["count"] == 7
        assert unsigned["transaction_id"] == "t1"

    def test_string_m_relations_does_not_raise(self, session):
        # A sender can set unsigned to any JSON; a str m.relations must not
        # raise out of _to_message, and the thread count reads as 0.
        ev = text_event("$x", ALICE, 100, "hi", unsigned={"m.relations": "nope"})
        m = session._to_message(None, ev)
        assert m is not None
        assert m.thread_count == 0

    def test_no_wrapper_unsigned_strips_a_forged_m_relations(self, session):
        # The wrapper carried NO unsigned, so there is no server aggregation to
        # trust. nio leaves the decrypted event's OWN plaintext unsigned in
        # place; a forged m.relations there must be stripped, not kept.
        wrapper = Event.parse_event(
            {
                "type": "m.room.encrypted",
                "event_id": "$enc",
                "sender": ALICE,
                "origin_server_ts": 100,
                "room_id": "!a:hs",
                "content": {
                    "algorithm": "m.megolm.v1.aes-sha2",
                    "ciphertext": "xxx",
                    "device_id": "DEV",
                    "sender_key": "k",
                    "session_id": "s",
                },
            }
        )
        decrypted = text_event(
            "$enc", ALICE, 100, "hi",
            unsigned={"m.relations": {"m.thread": {"count": 999}}},
        )
        session.client.olm = SimpleNamespace(
            _decrypt_megolm_no_error=lambda e: decrypted
        )
        session.client._handle_messages_response(SimpleNamespace(chunk=[wrapper]))
        # Forged aggregation gone; nothing to graft, so unsigned is bare.
        assert decrypted.source["unsigned"] == {}

    def test_plaintext_event_keeps_its_server_unsigned(self, session):
        # An event that was never encrypted is not in the wrapper map; its
        # unsigned is the server's and must not be touched.
        plain = text_event(
            "$p", ALICE, 100, "hi",
            unsigned={"m.relations": {"m.thread": {"count": 3}}},
        )
        session.client._handle_messages_response(SimpleNamespace(chunk=[plain]))
        assert plain.source["unsigned"]["m.relations"]["m.thread"]["count"] == 3

    def test_forged_thread_count_in_the_ciphertext_never_wins(self, session):
        # _to_message reads the authoritative count off the wrapper before
        # decrypting; the decrypted event's own plaintext unsigned can carry a
        # forged, higher count, which must be ignored (no max()).
        wrapper = Event.parse_event(
            {
                "type": "m.room.encrypted",
                "event_id": "$enc",
                "sender": ALICE,
                "origin_server_ts": 100,
                "room_id": "!a:hs",
                "content": {
                    "algorithm": "m.megolm.v1.aes-sha2",
                    "ciphertext": "xxx",
                    "device_id": "DEV",
                    "sender_key": "k",
                    "session_id": "s",
                },
                "unsigned": {"m.relations": {"m.thread": {"count": 7}}},
            }
        )
        decrypted = text_event(
            "$enc", ALICE, 100, "hi",
            unsigned={"m.relations": {"m.thread": {"count": 999}}},
        )
        session.client.decrypt_event = lambda e: decrypted
        m = session._to_message(None, wrapper)
        assert m is not None
        assert m.thread_count == 7  # the wrapper's count, never the forged 999

    def test_unknown_msgtype_int_body_with_reply_does_not_raise(self, session):
        # An unknown msgtype carries a non-string body; the reply-fallback
        # helper calls body.startswith, so the body must be coerced first.
        ev = Event.parse_event(
            {
                "type": "m.room.message",
                "event_id": "$x",
                "sender": ALICE,
                "origin_server_ts": 100,
                "room_id": "!a:hs",
                "content": {
                    "msgtype": "m.weird",
                    "body": 42,
                    "m.relates_to": {"m.in_reply_to": {"event_id": "$target"}},
                },
            }
        )
        m = session._to_message(None, ev)
        assert m is not None
        assert m.reply_to == "$target"
        assert m.body == "42"

    def test_list_relation_event_id_cannot_crash_fold_edits(self, session):
        # A member who sends m.relates_to.event_id as a list must not poison
        # the cache: the helper drops the bad id, and fold_edits stays safe
        # even if a raw list id reaches it directly.
        ev = Event.parse_event(
            {
                "type": "m.room.message",
                "event_id": "$bad",
                "sender": ALICE,
                "origin_server_ts": 200,
                "room_id": "!a:hs",
                "content": {
                    "msgtype": "m.text",
                    "body": "* edited",
                    "m.new_content": {"msgtype": "m.text", "body": "edited"},
                    "m.relates_to": {"rel_type": "m.replace", "event_id": ["x"]},
                },
            }
        )
        m = session._to_message(None, ev)
        assert m is not None
        assert m.replaces == ""  # the list id was dropped
        folded = fold_edits(
            [
                Message(sender=ALICE, sender_name="A", body="orig", ts=1, event_id="$o"),
                Message(sender=ALICE, sender_name="A", body="bad", ts=2, replaces=["x"]),
            ]
        )
        # No exception; the poisoned edit row is not folded and survives as its
        # own row rather than taking anything down with it.
        assert [x.body for x in folded] == ["orig", "bad"]


class TestLiveThreadCount:
    """The live sync path (_on_message) must not trust a thread count from a
    decrypted event: nio leaves the sender's plaintext unsigned in place, so a
    forged m.thread.count would otherwise be cached as the badge count."""

    def test_decrypted_live_event_forged_thread_count_is_zeroed(
        self, session, fake_room
    ):
        room = fake_room("!a:hs", names={ALICE: "Alice"})
        session.client.rooms["!a:hs"] = room
        ev = text_event(
            "$root", ALICE, 100, "root",
            unsigned={"m.relations": {"m.thread": {"count": 999}}},
        )
        ev.decrypted = True  # arrived decrypted from the Megolm wrapper
        asyncio.run(session._on_message(room, ev))
        cached = session.timelines["!a:hs"][-1]
        assert cached.event_id == "$root"
        assert cached.thread_count == 0  # the forged count never reaches the cache

    def test_plaintext_live_event_keeps_its_server_thread_count(
        self, session, fake_room
    ):
        # An unencrypted room's event is never decrypted, so its unsigned
        # m.relations is the server's own aggregation and is trusted.
        room = fake_room("!a:hs", names={ALICE: "Alice"})
        session.client.rooms["!a:hs"] = room
        ev = text_event(
            "$root", ALICE, 100, "root",
            unsigned={"m.relations": {"m.thread": {"count": 4}}},
        )
        assert ev.decrypted is False
        asyncio.run(session._on_message(room, ev))
        cached = session.timelines["!a:hs"][-1]
        assert cached.thread_count == 4


class TestEdits:
    """m.replace edits: parsed out of the event, folded into the message they
    rewrite, and never trusted from anyone but the original sender."""

    def msg(self, event_id, sender, ts, body, **kw):
        return Message(
            sender=sender, sender_name=sender, body=body, ts=ts,
            event_id=event_id, **kw,
        )

    def test_new_content_is_preferred_over_the_star_fallback(self, session):
        ev = RoomMessageText.from_dict(edit_source("$e", ALICE, 200, "fixed", "$o"))
        m = session._to_message(None, ev)
        assert m.replaces == "$o"
        assert m.body == "fixed"

    def test_star_fallback_is_stripped_when_new_content_is_missing(self, session):
        ev = text_event(
            "$e", ALICE, 200, "* fixed",
            relates={"rel_type": "m.replace", "event_id": "$o"},
        )
        assert session._to_message(None, ev).body == "fixed"

    def test_fold_rewrites_the_target_and_drops_the_edit(self):
        folded = fold_edits([
            self.msg("$o", ALICE, 100, "typo"),
            self.msg("$e", ALICE, 200, "fixed", replaces="$o"),
        ])
        assert [m.event_id for m in folded] == ["$o"]
        assert folded[0].body == "fixed"
        assert folded[0].original_body == "typo"
        assert folded[0].edited_ts == 200

    def test_fold_applies_only_the_newest_edit(self):
        folded = fold_edits([
            self.msg("$o", ALICE, 100, "v1"),
            self.msg("$e1", ALICE, 200, "v2", replaces="$o"),
            self.msg("$e2", ALICE, 300, "v3", replaces="$o"),
        ])
        assert [m.body for m in folded] == ["v3"]
        assert folded[0].original_body == "v1"

    def test_another_users_replace_is_not_folded_in(self):
        # Anyone may send an m.replace pointing at anyone's event; folding one
        # in would let a stranger rewrite what someone else said.
        folded = fold_edits([
            self.msg("$o", ALICE, 100, "as written"),
            self.msg("$e", BOB, 200, "as forged", replaces="$o"),
        ])
        assert [m.body for m in folded] == ["as written", "as forged"]
        assert folded[0].edited_ts == 0

    def test_edit_of_a_message_outside_the_window_stays_visible(self):
        folded = fold_edits([self.msg("$e", ALICE, 200, "fixed", replaces="$gone")])
        assert [m.body for m in folded] == ["fixed"]

    def test_a_deleted_edit_stops_applying(self):
        # A redacted edit is retracted; the retracted body must not stay shown.
        folded = fold_edits([
            self.msg("$o", ALICE, 100, "as written"),
            self.msg("$e", ALICE, 200, "pasted secret", replaces="$o",
                     redacted_ts=300),
        ])
        assert [(m.event_id, m.body) for m in folded] == [("$o", "as written")]
        assert folded[0].edited_ts == 0

    def test_a_deleted_edit_falls_back_to_the_previous_edit(self):
        folded = fold_edits([
            self.msg("$o", ALICE, 100, "v1"),
            self.msg("$e1", ALICE, 200, "v2", replaces="$o"),
            self.msg("$e2", ALICE, 300, "v3", replaces="$o", redacted_ts=400),
        ])
        assert [m.body for m in folded] == ["v2"]
        assert folded[0].edited_ts == 200

    def test_a_retracted_bundled_fold_is_undone(self):
        # Deleting an edit that was baked in must revert to the original text.
        baked = Message(
            sender=ALICE, sender_name=ALICE, body="pasted secret", ts=100,
            event_id="$o", edited_ts=200, original_body="as written",
        )
        folded = fold_edits([
            baked,
            self.msg("$e", ALICE, 200, "pasted secret", replaces="$o",
                     redacted_ts=300),
        ])
        assert [(m.event_id, m.body) for m in folded] == [("$o", "as written")]
        assert folded[0].edited_ts == 0

    def test_undecryptable_edit_marks_but_does_not_replace(self):
        folded = fold_edits([
            self.msg("$o", ALICE, 100, "readable"),
            self.msg("$e", ALICE, 200, "[encrypted: no key]", replaces="$o",
                     undecryptable=True),
        ])
        assert folded[0].body == "readable"
        assert folded[0].edited_ts == 200

    def test_bundled_edit_applies_without_the_edit_event(self, session):
        # The server aggregates the newest edit onto the event it rewrites.
        ev = text_event(
            "$o", ALICE, 100, "typo",
            unsigned={"m.relations": {"m.replace": edit_source("$e", ALICE, 200, "fixed", "$o")}},
        )
        m = session._to_message(None, ev)
        assert (m.body, m.original_body, m.edited_ts) == ("fixed", "typo", 200)
        # Folding the same edit in again from the window must not lose the
        # original text it already replaced.
        folded = fold_edits([m, self.msg("$e", ALICE, 200, "fixed", replaces="$o")])
        assert [m.event_id for m in folded] == ["$o"]
        assert (folded[0].body, folded[0].original_body) == ("fixed", "typo")

    def test_bundled_edit_from_another_sender_is_ignored(self, session):
        ev = text_event(
            "$o", ALICE, 100, "as written",
            unsigned={"m.relations": {"m.replace": edit_source("$e", BOB, 200, "as forged", "$o")}},
        )
        m = session._to_message(None, ev)
        assert (m.body, m.edited_ts) == ("as written", 0)


class TestRedactions:
    """A deleted message keeps its place as a tombstone, and any text we
    received before the deletion stays available locally."""

    def redacted_source(self, event_id, sender, ts, redacted_ts, type="m.room.message"):
        return {
            "type": type,
            "event_id": event_id,
            "sender": sender,
            "origin_server_ts": ts,
            "content": {},
            "unsigned": {
                "redacted_because": {
                    "type": "m.room.redaction",
                    "event_id": "$r",
                    "sender": sender,
                    "origin_server_ts": redacted_ts,
                    "redacts": event_id,
                    "content": {},
                }
            },
        }

    def test_fetched_deletion_becomes_an_empty_tombstone(self, session):
        ev = Event.parse_event(self.redacted_source("$d", ALICE, 100, 400))
        m = session._to_message(None, ev)
        assert (m.event_id, m.body, m.ts, m.redacted_ts) == ("$d", "", 100, 400)

    def test_a_removed_reaction_is_not_a_deleted_message(self, session):
        # Taking back a reaction must not become a deleted-message line.

        ev = Event.parse_event(
            self.redacted_source("$x", ALICE, 100, 400, type="m.reaction")
        )
        assert session._to_message(None, ev) is None

    def test_live_redaction_flags_the_cached_copy_and_keeps_its_text(self, session):
        from nio import RedactionEvent

        session.timelines["!a:hs"].append(
            Message(sender=ALICE, sender_name="Alice", body="secret", ts=100,
                    event_id="$d")
        )
        event = RedactionEvent.from_dict(
            {
                "type": "m.room.redaction",
                "event_id": "$r",
                "sender": ALICE,
                "origin_server_ts": 400,
                "redacts": "$d",
                "content": {},
            }
        )
        room = SimpleNamespace(room_id="!a:hs")
        asyncio.run(session._on_redaction(room, event))
        cached = session.timelines["!a:hs"][0]
        assert (cached.body, cached.redacted_ts) == ("secret", 400)
        # Nothing was appended, so the open room view needs another cue to
        # redraw: the latest-event id it watches.
        assert session.last_event_id["!a:hs"] == "$r"

    def test_history_merge_marks_a_cached_message_the_server_lost(self, session):
        # Deleted while we were away: the fetch brings back an empty
        # tombstone, the cache still holds the text. Keep both facts.

        session.timelines["!a:hs"].append(
            Message(sender=ALICE, sender_name="Alice", body="secret", ts=100,
                    event_id="$d")
        )

        async def fake_room_messages(*args, **kwargs):
            return SimpleNamespace(
                chunk=[Event.parse_event(self.redacted_source("$d", ALICE, 100, 400))]
            )

        session.client.room_messages = fake_room_messages
        msgs = asyncio.run(session.load_history("!a:hs", limit=10))
        assert [(m.body, m.redacted_ts) for m in msgs] == [("secret", 400)]


class TestLoadEdits:
    def run(self, session, chunk, message, monkeypatch, status=200):
        fake = TestRefreshSpaceChildren.FakeHttp({"chunk": chunk}, status=status)
        # **kw: this call passes a ClientTimeout to the session constructor.
        monkeypatch.setattr(
            "matrixcli.client.aiohttp.ClientSession", lambda **kw: fake
        )
        return asyncio.run(session.load_edits("!a:hs", message))

    def folded(self):
        return Message(
            sender=ALICE, sender_name="Alice", body="v3", ts=100,
            event_id="$o", edited_ts=300, original_body="v1",
        )

    def test_versions_come_back_oldest_first(self, session, monkeypatch):
        chunk = [
            edit_source("$e2", ALICE, 300, "v3", "$o"),
            edit_source("$e1", ALICE, 200, "v2", "$o"),
        ]
        versions = self.run(session, chunk, self.folded(), monkeypatch)
        assert [v.body for v in versions] == ["v1", "v2", "v3"]

    def test_edits_follow_pagination_across_pages(self, session, monkeypatch):
        pages = {
            "": {
                "chunk": [edit_source("$e2", ALICE, 300, "v3", "$o")],
                "next_batch": "tok2",
            },
            "tok2": {"chunk": [edit_source("$e1", ALICE, 200, "v2", "$o")]},
        }
        fake = PagingHttp(pages)
        monkeypatch.setattr(
            "matrixcli.client.aiohttp.ClientSession", lambda **kw: fake
        )
        versions = asyncio.run(session.load_edits("!a:hs", self.folded()))
        assert [v.body for v in versions] == ["v1", "v2", "v3"]
        assert len(fake.urls) == 2  # both pages fetched

    def test_replaces_from_other_senders_are_dropped(self, session, monkeypatch):
        chunk = [edit_source("$e", BOB, 200, "as forged", "$o")]
        versions = self.run(session, chunk, self.folded(), monkeypatch)
        assert [v.body for v in versions] == ["v1", "v3"]

    def test_falls_back_to_the_folded_versions_when_offline(
        self, session, monkeypatch
    ):
        versions = self.run(session, [], self.folded(), monkeypatch, status=500)
        assert [(v.ts, v.body) for v in versions] == [(100, "v1"), (300, "v3")]

    def test_a_deleted_message_is_never_fetched_for(self, session, monkeypatch):
        # Only the local copy is left; /relations would be a pointless trip.
        fake = TestRefreshSpaceChildren.FakeHttp({"chunk": []})
        monkeypatch.setattr(
            "matrixcli.client.aiohttp.ClientSession", lambda **kw: fake
        )
        message = Message(
            sender=ALICE, sender_name="Alice", body="secret", ts=100,
            event_id="$d", redacted_ts=400,
        )
        versions = asyncio.run(session.load_edits("!a:hs", message))
        assert [v.body for v in versions] == ["secret"]
        assert fake.urls == []

    def test_cached_edit_versions_of_a_deleted_message_are_included(
        self, session, monkeypatch
    ):
        # A deleted target is never fetched, but its edit chain survives in the
        # cache (timeline + archive) and must still populate the popup.
        fake = TestRefreshSpaceChildren.FakeHttp({"chunk": []})
        monkeypatch.setattr(
            "matrixcli.client.aiohttp.ClientSession", lambda **kw: fake
        )
        message = Message(
            sender=ALICE, sender_name="Alice", body="", ts=100,
            event_id="$d", redacted_ts=400, original_body="v1",
        )
        session.timelines["!a:hs"].extend(
            [
                message,
                Message(
                    sender=ALICE, sender_name="Alice", body="v2", ts=200,
                    event_id="$e1", replaces="$d",
                ),
            ]
        )
        session.archives["!a:hs"] = {
            "$e2": Message(
                sender=ALICE, sender_name="Alice", body="v3", ts=300,
                event_id="$e2", replaces="$d",
            ),
        }
        versions = asyncio.run(session.load_edits("!a:hs", message))
        assert [v.body for v in versions] == ["v1", "v2", "v3"]
        assert fake.urls == []  # still no network trip for a deleted target

    def test_a_readable_cached_version_beats_a_placeholder_from_the_server(
        self, session, monkeypatch
    ):
        # After a store reset the /relations fetch can return an edit we can no
        # longer decrypt, while the cache still holds the readable text. The
        # [encrypted... placeholder must not displace the readable version.
        def boom(e):
            raise Exception("no key")

        session.client.decrypt_event = boom
        session.timelines["!a:hs"].append(
            Message(sender=ALICE, sender_name="Alice", body="v2", ts=200,
                    event_id="$e1", replaces="$o")
        )
        enc_edit = {
            "type": "m.room.encrypted",
            "event_id": "$e1",
            "sender": ALICE,
            "origin_server_ts": 200,
            "room_id": "!a:hs",
            "content": {
                "algorithm": "m.megolm.v1.aes-sha2",
                "ciphertext": "xxx",
                "device_id": "DEV",
                "sender_key": "k",
                "session_id": "s",
                "m.relates_to": {"rel_type": "m.replace", "event_id": "$o"},
            },
        }
        versions = self.run(session, [enc_edit], self.folded(), monkeypatch)
        assert [v.body for v in versions] == ["v1", "v2"]  # readable kept


class TestRefreshDirectMap:
    def run(self, session, payload, monkeypatch, status=200):
        fake = TestRefreshSpaceChildren.FakeHttp(payload, status=status)
        monkeypatch.setattr(
            "matrixcli.client.aiohttp.ClientSession", lambda **kw: fake
        )
        asyncio.run(session._refresh_direct_map())

    def test_maps_rooms_to_users(self, session, monkeypatch):
        self.run(session, {ALICE: ["!a:hs"], BOB: ["!b1:hs", "!b2:hs"]}, monkeypatch)
        assert session.direct_by_room == {
            "!a:hs": ALICE,
            "!b1:hs": BOB,
            "!b2:hs": BOB,
        }

    def test_malformed_values_are_skipped(self, session, monkeypatch):
        # A string value would be iterated character by character; non-string
        # room ids and null values must be dropped, not crash or pollute.
        payload = {
            ALICE: ["!good:hs", 7],
            BOB: "!oops:hs",
            "@c:hs": None,
        }
        self.run(session, payload, monkeypatch)
        assert session.direct_by_room == {"!good:hs": ALICE}

    def test_non_dict_body_is_ignored(self, session, monkeypatch):
        self.run(session, ["!a:hs"], monkeypatch)
        assert session.direct_by_room == {}


class TestInitialSync:
    """A homeserver that drops the connection mid-response makes nio raise the
    raw aiohttp error instead of returning a SyncError; initial_sync must ride
    that out rather than let it kill the startup worker."""

    def run(self, session, monkeypatch, syncs, get_displayname=None, refresh=None):
        calls = []

        async def noop(*a, **kw):
            return None

        async def fake_sync(**kw):
            outcome = syncs[len(calls)]
            calls.append(kw)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr(session, "_refresh_direct_map", noop)
        monkeypatch.setattr(session, "refresh_space_children", refresh or noop)
        monkeypatch.setattr(
            session.client, "get_displayname", get_displayname or noop
        )
        monkeypatch.setattr(session.client, "sync", fake_sync)
        monkeypatch.setattr(asyncio, "sleep", noop)
        steps = []
        asyncio.run(session.initial_sync(progress=steps.append))
        return calls, steps

    def test_transport_error_is_retried_then_succeeds(self, session, monkeypatch):
        good = SimpleNamespace(rooms=SimpleNamespace(join={}))
        calls, steps = self.run(
            session,
            monkeypatch,
            [aiohttp.ClientPayloadError("payload not completed"), good],
        )
        assert len(calls) == 2
        assert any("retrying" in s for s in steps)

    def test_transport_error_every_time_does_not_raise(self, session, monkeypatch):
        boom = ConnectionResetError(54, "Connection reset by peer")
        calls, steps = self.run(session, monkeypatch, [boom, boom, boom])
        assert len(calls) == 3
        assert any("showing cached data" in s for s in steps)

    def test_displayname_transport_error_is_not_fatal(self, session, monkeypatch):
        async def boom(*a, **kw):
            raise aiohttp.ClientPayloadError("payload not completed")

        good = SimpleNamespace(rooms=SimpleNamespace(join={}))
        calls, steps = self.run(
            session, monkeypatch, [good], get_displayname=boom
        )
        assert len(calls) == 1
        assert not any("retrying" in s for s in steps)

    def test_first_run_syncs_from_scratch(self, session, monkeypatch):
        # No stored token and no persisted snapshot: the one big seeding sync,
        # from position zero, with full state.
        good = SimpleNamespace(rooms=SimpleNamespace(join={}))
        calls, steps = self.run(session, monkeypatch, [good])
        assert calls[0]["full_state"] is True
        assert calls[0]["timeout"] == 30000
        assert session.client.next_batch == ""

    def test_later_runs_resume_from_the_stored_token(self, session, monkeypatch):
        # With a token and snapshot, sync incrementally and keep the position.
        session.client.loaded_sync_token = "s123"
        session.state["room_meta"] = {"!a:hs": {"title": "A"}}
        good = SimpleNamespace(rooms=SimpleNamespace(join={}))
        calls, steps = self.run(session, monkeypatch, [good])
        assert calls[0]["full_state"] is False
        assert calls[0]["timeout"] == 0
        assert session.client.loaded_sync_token == "s123"
        assert any("syncing new messages" in s for s in steps)

    def test_cached_space_hierarchy_refreshes_in_the_background(
        self, session, monkeypatch
    ):
        # A refresh that never finishes must not block startup.
        session.space_children = {"!s:hs": {"!c:hs"}}
        started = []

        async def never_finishes(space_id=None):
            started.append(True)
            await asyncio.Event().wait()

        good = SimpleNamespace(rooms=SimpleNamespace(join={}))
        self.run(session, monkeypatch, [good], refresh=never_finishes)

    def test_empty_space_map_still_blocks_on_the_first_fetch(
        self, session, monkeypatch
    ):
        # First run: nothing cached, so the space columns would be empty
        # without waiting for the fetch.
        done = []

        async def refresh(space_id=None):
            done.append(True)

        good = SimpleNamespace(rooms=SimpleNamespace(join={}))
        self.run(session, monkeypatch, [good], refresh=refresh)
        assert done == [True]


class TestRoomMetaSnapshot:
    """A resumed (incremental) launch never delivers quiet rooms, so the
    dashboard serves them from the room_meta snapshot persisted in state.json
    and refreshed from every live dashboard build."""

    def test_dashboard_lists_snapshot_rooms_missing_from_client(self, session):
        session.state["room_meta"] = {
            "!quiet:hs": {
                "title": "Quiet room",
                "is_space": False,
                "person": "",
                "is_favourite": True,
                "unread": 2,
                "highlights": 1,
            },
            "!dm:hs": {"title": "Alice", "person": ALICE},
        }
        session.state["last_event_ts"]["!quiet:hs"] = 1234
        dash = session.dashboard()
        fav = next(e for e in dash["favourites"] if e.room_id == "!quiet:hs")
        assert fav.title == "Quiet room"
        assert fav.unread == 2
        assert fav.highlights == 1
        assert fav.last_ts == 1234
        assert [e.room_id for e in dash["dms"]] == ["!dm:hs"]

    def test_live_rooms_win_over_and_refresh_the_snapshot(self, session, fake_room):
        session.state["room_meta"] = {"!a:hs": {"title": "Stale name"}}
        session.client.rooms["!a:hs"] = fake_room("!a:hs", display_name="Fresh name")
        dash = session.dashboard()
        entries = [e for e in dash["all"] if e.room_id == "!a:hs"]
        assert [e.title for e in entries] == ["Fresh name"]
        assert session.state["room_meta"]["!a:hs"]["title"] == "Fresh name"

    def test_stateless_live_room_backfills_from_snapshot(self, session, fake_room):
        # A stateless resumed room must inherit from the snapshot, not poison it.
        session.state["room_meta"] = {
            "!a:hs": {"title": "IOI 2026", "is_space": True, "is_favourite": True}
        }
        room = fake_room("!a:hs", display_name="Empty Room")
        room.named_room_name = lambda: None
        session.client.rooms["!a:hs"] = room
        dash = session.dashboard()
        e = next(x for x in dash["all"] if x.room_id == "!a:hs")
        assert e.title == "IOI 2026"
        assert e.is_space
        assert e.is_favourite
        assert session.state["room_meta"]["!a:hs"]["title"] == "IOI 2026"

    def test_heroes_blob_title_never_beats_the_snapshot(self, session, fake_room):
        # A heroes-based name blob must not displace the snapshot's real name.
        session.state["room_meta"] = {"!d:hs": {"title": "ioi.discuss"}}
        room = fake_room(
            "!d:hs",
            display_name="ALB-DL-Emanuel, ALB-TL-Erida and 316 others",
            users={"@alb:hs": None, "@arg:hs": None},
        )
        room.named_room_name = lambda: None
        session.client.rooms["!d:hs"] = room
        dash = session.dashboard()
        e = next(x for x in dash["all"] if x.room_id == "!d:hs")
        assert e.title == "ioi.discuss"
        assert session.state["room_meta"]["!d:hs"]["title"] == "ioi.discuss"

    def test_real_room_name_beats_the_snapshot(self, session, fake_room):
        session.state["room_meta"] = {"!d:hs": {"title": "old name"}}
        room = fake_room("!d:hs", display_name="new name")
        room.named_room_name = lambda: "new name"
        session.client.rooms["!d:hs"] = room
        dash = session.dashboard()
        e = next(x for x in dash["all"] if x.room_id == "!d:hs")
        assert e.title == "new name"
        assert session.state["room_meta"]["!d:hs"]["title"] == "new name"

    def test_dm_mxid_title_rescued_from_snapshot_without_poisoning_it(
        self, session, fake_room
    ):
        # A quiet DM degrades to the bare user id; the snapshot's name wins.
        session.state["room_meta"] = {
            "!dm:hs": {"title": "Alice Liddell", "person": ALICE}
        }
        room = fake_room("!dm:hs", users={ME: {}, ALICE: {}}, names={ALICE: None})
        session.client.rooms["!dm:hs"] = room
        dash = session.dashboard()
        e = next(x for x in dash["dms"] if x.room_id == "!dm:hs")
        assert e.title == "Alice Liddell"
        assert session.state["room_meta"]["!dm:hs"]["title"] == "Alice Liddell"

    def test_dm_title_resolves_from_profile_cache(self, session, fake_room):
        room = fake_room("!dm:hs", users={ME: {}, ALICE: {}}, names={ALICE: None})
        session.profile_names[ALICE] = "Alice Liddell"
        e = session._entry(room)
        assert e.title == "Alice Liddell"

    def test_poisoned_snapshot_dm_title_repaired_from_profile_cache(self, session):
        # Snapshots written before the DM rescue existed can hold the bare
        # user id as the title; the profile cache repairs those too.
        session.state["room_meta"] = {"!dm:hs": {"title": ALICE, "person": ALICE}}
        session.profile_names[ALICE] = "Alice Liddell"
        dash = session.dashboard()
        e = next(x for x in dash["dms"] if x.room_id == "!dm:hs")
        assert e.title == "Alice Liddell"

    def test_profile_fetch_heals_snapshot_and_repaints(self, session):
        session.state["room_meta"] = {"!dm:hs": {"title": ALICE, "person": ALICE}}
        repaints = []
        session.on_names_loaded = lambda: repaints.append(True)

        async def get_displayname(user_id=None):
            return SimpleNamespace(displayname="Alice Liddell")

        session.client.get_displayname = get_displayname

        async def run():
            session._fetch_profile(ALICE)
            await asyncio.gather(*session._profile_fetches.values())

        asyncio.run(run())
        assert session.profile_names[ALICE] == "Alice Liddell"
        assert session.state["room_meta"]["!dm:hs"]["title"] == "Alice Liddell"
        assert repaints == [True]

    def test_named_room_never_becomes_dm_via_fallback(self, session, fake_room):
        # Lazy sync can show two users; a real room name means group room.
        room = fake_room("!ga:hs", users={ME: {}, ALICE: {}})
        room.name = "ioi.ga"
        e = session._entry(room)
        assert not e.is_direct and e.person is None

    def test_snapshot_group_record_blocks_dm_misdetection(
        self, session, fake_room
    ):
        # A not-a-DM snapshot outranks the incomplete two-member heuristic.
        session.state["room_meta"] = {"!ga:hs": {"title": "ioi.ga", "person": ""}}
        room = fake_room(
            "!ga:hs",
            display_name="PHL-TL-Cisco Ortega",
            users={ME: {}, ALICE: {}},
            names={ALICE: "PHL-TL-Cisco Ortega"},
        )
        room.named_room_name = lambda: None
        room.members_synced = False
        session.client.rooms["!ga:hs"] = room
        dash = session.dashboard()
        e = next(x for x in dash["all"] if x.room_id == "!ga:hs")
        assert not e.is_direct and e.person is None
        assert e.title == "ioi.ga"
        assert session.state["room_meta"]["!ga:hs"]["person"] == ""
        assert session.state["room_meta"]["!ga:hs"]["title"] == "ioi.ga"

    def test_synced_two_member_room_still_becomes_dm(self, session, fake_room):
        # With the full member list fetched, two members really is a DM,
        # whatever a stale snapshot says.
        session.state["room_meta"] = {"!dm:hs": {"title": "old group", "person": ""}}
        room = fake_room("!dm:hs", users={ME: {}, ALICE: {}}, names={ALICE: "Alice"})
        e = session._entry(room)
        assert e.is_direct and e.person == ALICE and e.title == "Alice"

    def test_room_name_fetch_heals_poisoned_snapshot(self, session, fake_room):
        # The m.room.name fetch repairs a snapshot poisoned by DM misdetection.
        session.state["room_meta"] = {
            "!ga:hs": {"title": "PHL-TL-Cisco Ortega", "person": ALICE}
        }
        room = fake_room("!ga:hs", users={ME: {}, ALICE: {}})
        session.client.rooms["!ga:hs"] = room
        repaints = []
        session.on_names_loaded = lambda: repaints.append(True)

        async def room_get_state_event(room_id, event_type, state_key=""):
            return SimpleNamespace(content={"name": "ioi.ga"})

        session.client.room_get_state_event = room_get_state_event

        async def run():
            session._fetch_room_name("!ga:hs")
            await asyncio.gather(*session._name_fetches.values())

        asyncio.run(run())
        assert room.name == "ioi.ga"
        assert session.state["room_meta"]["!ga:hs"]["title"] == "ioi.ga"
        assert session.state["room_meta"]["!ga:hs"]["person"] == ""
        assert repaints == [True]

    def test_room_name_fetch_runs_once_per_room(self, session):
        calls = []

        async def room_get_state_event(room_id, event_type, state_key=""):
            calls.append(room_id)
            return SimpleNamespace()

        session.client.room_get_state_event = room_get_state_event

        async def run():
            session._fetch_room_name("!unnamed:hs")
            await asyncio.gather(*session._name_fetches.values())
            session._fetch_room_name("!unnamed:hs")
            await asyncio.gather(*session._name_fetches.values())

        asyncio.run(run())
        assert calls == ["!unnamed:hs"]

    def test_failed_profile_fetch_is_cached_and_not_retried(self, session):
        calls = []

        async def get_displayname(user_id=None):
            calls.append(user_id)
            return SimpleNamespace()

        session.client.get_displayname = get_displayname

        async def run():
            session._fetch_profile(ALICE)
            await asyncio.gather(*session._profile_fetches.values())
            session._fetch_profile(ALICE)
            await asyncio.gather(*session._profile_fetches.values())

        asyncio.run(run())
        assert calls == [ALICE]
        assert session.profile_names[ALICE] == ""

    def test_left_room_is_dropped_from_the_snapshot(self, session):
        session.state["room_meta"] = {"!gone:hs": {"title": "Left"}}
        response = SimpleNamespace(
            rooms=SimpleNamespace(join={}, leave={"!gone:hs": SimpleNamespace()})
        )
        session._record_room_timestamps(response)
        assert "!gone:hs" not in session.state["room_meta"]

    def test_one_bad_room_does_not_skip_the_rest(self, session):
        # A raise while processing one joined room must not drop the limited
        # gap bumps for the rooms after it in the same response.
        class BadTimeline:
            @property
            def limited(self):
                raise ValueError("boom")

        response = SimpleNamespace(
            rooms=SimpleNamespace(
                join={
                    "!bad:hs": SimpleNamespace(timeline=BadTimeline()),
                    "!good:hs": SimpleNamespace(
                        timeline=SimpleNamespace(events=[], limited=True)
                    ),
                },
                leave={},
            )
        )
        session.archives["!good:hs"] = {}
        session.history_loaded.add("!good:hs")
        session._record_room_timestamps(response)
        assert session.gap_gen.get("!good:hs", 0) > 0
        assert "!good:hs" in session.archive_stale
        assert "!good:hs" not in session.history_loaded  # the limited path ran

    def test_mark_read_zeroes_the_snapshot_badge(self, session):
        session.state["room_meta"] = {
            "!a:hs": {"title": "A", "unread": 5, "highlights": 2}
        }
        asyncio.run(session.mark_read("!a:hs"))
        assert session.state["room_meta"]["!a:hs"]["unread"] == 0
        assert session.state["room_meta"]["!a:hs"]["highlights"] == 0

    def test_mark_read_debounces_the_marker_post(self, session, monkeypatch):
        # A burst folds into one trailing POST carrying the newest event id.
        # No cached rows here, so the send is the raw receipt path.
        import matrixcli.client as client_mod

        monkeypatch.setattr(client_mod, "MARK_READ_INTERVAL", 0.05)
        posts = []

        async def fake_get_json(method, path, body=None):
            posts.append(body["m.read"])
            return {}

        session._get_json = fake_get_json

        async def main():
            session.last_event_id["!a:hs"] = "$1"
            await session.mark_read("!a:hs")
            for _ in range(5):
                await asyncio.sleep(0)
            session.last_event_id["!a:hs"] = "$2"
            await session.mark_read("!a:hs")
            session.last_event_id["!a:hs"] = "$3"
            await session.mark_read("!a:hs")
            task = session._marker_tasks.get("!a:hs")
            if task is not None:
                await task

        asyncio.run(main())
        assert posts == ["$1", "$3"]

    def test_marker_post_names_a_message_not_the_latest_reaction(self, session):
        # m.fully_read must name a timeline row, or the next open's divider
        # cannot find it; the receipt still carries the true latest event.
        posts = []

        async def fake_markers(room_id, fully_read_event=None, read_event=None):
            posts.append((fully_read_event, read_event))

        session.client.room_read_markers = fake_markers
        session.timelines["!a:hs"].extend(
            [
                Message(
                    sender=ALICE, sender_name="A", body="hi", ts=1, event_id="$m1"
                ),
                Message(
                    sender=ALICE,
                    sender_name="A",
                    body="hi!",
                    ts=2,
                    event_id="$edit",
                    replaces="$m1",
                ),
                Message(
                    sender=ALICE,
                    sender_name="A",
                    body="echo",
                    ts=3,
                    event_id="~local.1",
                    pending=True,
                ),
            ]
        )

        async def main():
            session.last_event_id["!a:hs"] = "$react"
            await session.mark_read("!a:hs")
            task = session._marker_tasks.get("!a:hs")
            if task is not None:
                await task

        asyncio.run(main())
        assert posts == [("$m1", "$react")]

    def test_marker_post_falls_back_to_a_raw_receipt(self, session):
        # No cached timeline (e.g. an encrypted room we lack keys for):
        # last_event_id is not known to be a main-timeline event, so it must
        # not anchor m.fully_read. Only an untracked raw m.read receipt goes
        # out; the fully_read endpoint is never touched.
        markers = []
        posts = []

        async def fake_markers(room_id, fully_read_event=None, read_event=None):
            markers.append((fully_read_event, read_event))

        async def fake_get_json(method, path, body=None):
            posts.append((method, path, body))
            return {}

        session.client.room_read_markers = fake_markers
        session._get_json = fake_get_json

        async def main():
            session.last_event_id["!a:hs"] = "$only"
            await session.mark_read("!a:hs")
            task = session._marker_tasks.get("!a:hs")
            if task is not None:
                await task

        asyncio.run(main())
        assert markers == []
        assert posts == [
            ("POST", "/_matrix/client/v3/rooms/%21a%3Ahs/read_markers", {"m.read": "$only"})
        ]

    def test_ensure_room_registers_with_persisted_encryption_flag(self, session):
        # The encrypted flag decides plaintext vs megolm; never default to False.
        session.client.encrypted_rooms = {"!enc:hs"}
        session._ensure_room("!enc:hs")
        session._ensure_room("!plain:hs")
        assert session.client.rooms["!enc:hs"].encrypted is True
        assert session.client.rooms["!plain:hs"].encrypted is False

    def test_ensure_room_leaves_known_rooms_alone(self, session, fake_room):
        room = fake_room("!a:hs")
        session.client.rooms["!a:hs"] = room
        session._ensure_room("!a:hs")
        assert session.client.rooms["!a:hs"] is room


class TestEventTimestamp:
    def test_returns_the_server_timestamp(self, session):
        async def fake_get(room_id, event_id):
            return SimpleNamespace(event=SimpleNamespace(server_timestamp=123))

        session.client.room_get_event = fake_get
        assert asyncio.run(session.event_timestamp("!a:hs", "$e")) == 123

    def test_error_response_yields_none(self, session):
        async def fake_get(room_id, event_id):
            return SimpleNamespace(message="not found")

        session.client.room_get_event = fake_get
        assert asyncio.run(session.event_timestamp("!a:hs", "$e")) is None

    def test_transport_exception_yields_none(self, session):
        async def fake_get(room_id, event_id):
            raise RuntimeError("network down")

        session.client.room_get_event = fake_get
        assert asyncio.run(session.event_timestamp("!a:hs", "$e")) is None


class TestInvites:
    def test_dashboard_lists_invites(self, session):
        session.client.invited_rooms["!inv:hs"] = SimpleNamespace(
            display_name="Secret Club", inviter=ALICE
        )
        invites = session.dashboard()["invites"]
        assert [e.room_id for e in invites] == ["!inv:hs"]
        entry = invites[0]
        assert entry.is_invite
        assert entry.title == "Secret Club"
        assert entry.person == ALICE

    def test_accept_invite_joins_and_drops_the_invite(self, session):
        session.client.invited_rooms["!inv:hs"] = SimpleNamespace(
            display_name="x", inviter=ALICE
        )

        async def fake_join(room_id):
            return SimpleNamespace(room_id=room_id)

        session.client.join = fake_join
        ok, msg = asyncio.run(session.accept_invite("!inv:hs"))
        assert ok
        assert "!inv:hs" not in session.client.invited_rooms

    def test_accept_invite_failure_keeps_the_invite(self, session):
        from nio import JoinError

        session.client.invited_rooms["!inv:hs"] = SimpleNamespace(
            display_name="x", inviter=ALICE
        )

        async def fake_join(room_id):
            return JoinError.from_dict({"errcode": "M_FORBIDDEN", "error": "nope"})

        session.client.join = fake_join
        ok, msg = asyncio.run(session.accept_invite("!inv:hs"))
        assert not ok and "nope" in msg
        assert "!inv:hs" in session.client.invited_rooms

    def test_accepting_a_direct_invite_updates_m_direct(self, session, monkeypatch):
        session.client.invited_rooms["!dm:hs"] = SimpleNamespace(
            display_name="x", inviter=ALICE
        )
        session._direct_invites["!dm:hs"] = ALICE

        async def fake_join(room_id):
            return SimpleNamespace(room_id=room_id)

        session.client.join = fake_join
        put_bodies = []

        class Resp:
            def __init__(self, status, payload=None):
                self.status = status
                self._payload = payload

            async def json(self):
                return self._payload

        def ctx(resp):
            class Ctx:
                async def __aenter__(c):
                    return resp

                async def __aexit__(c, *a):
                    return False

            return Ctx()

        class FakeHttp:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def get(self, url, headers=None, **kw):
                return ctx(Resp(200, {"@other:hs": ["!old:hs"]}))

            def put(self, url, headers=None, json=None, **kw):
                put_bodies.append(json)
                return ctx(Resp(200))

        monkeypatch.setattr(
            "matrixcli.client.aiohttp.ClientSession", lambda **kw: FakeHttp()
        )

        async def go():
            # _add_direct now runs in the background so the toast is not held
            # up; drain it before asserting the m.direct write landed.
            ok, _ = await session.accept_invite("!dm:hs")
            for t in list(session._direct_tasks):
                await t
            return ok

        assert asyncio.run(go())
        # Merged into the existing map, not clobbering the other DM.
        assert put_bodies and put_bodies[0][ALICE] == ["!dm:hs"]
        assert put_bodies[0]["@other:hs"] == ["!old:hs"]
        assert session.direct_by_room["!dm:hs"] == ALICE

    def test_add_direct_skips_the_put_on_a_server_error(self, session, monkeypatch):
        # A 500 (or 502/429) must NOT PUT: the fetched map is not trustworthy,
        # and PUTting an empty one would erase every DM on the account.
        http = FakeAccountDataHttp(500)
        monkeypatch.setattr(
            "matrixcli.client.aiohttp.ClientSession", lambda **kw: http
        )
        asyncio.run(session._add_direct("!dm:hs", ALICE))
        assert http.put_bodies == []
        assert "!dm:hs" not in session.direct_by_room

    def test_add_direct_skips_the_put_on_a_non_dict_body(self, session, monkeypatch):
        http = FakeAccountDataHttp(200, ["not", "a", "map"])
        monkeypatch.setattr(
            "matrixcli.client.aiohttp.ClientSession", lambda **kw: http
        )
        asyncio.run(session._add_direct("!dm:hs", ALICE))
        assert http.put_bodies == []
        assert "!dm:hs" not in session.direct_by_room

    def test_add_direct_creates_the_map_on_404(self, session, monkeypatch):
        # No m.direct yet: an empty base is safe to create.
        http = FakeAccountDataHttp(404)
        monkeypatch.setattr(
            "matrixcli.client.aiohttp.ClientSession", lambda **kw: http
        )
        asyncio.run(session._add_direct("!dm:hs", ALICE))
        assert http.put_bodies == [{ALICE: ["!dm:hs"]}]
        assert session.direct_by_room["!dm:hs"] == ALICE

    def test_add_direct_merges_existing_entries(self, session, monkeypatch):
        http = FakeAccountDataHttp(
            200, {"@other:hs": ["!old:hs"], ALICE: ["!prev:hs"]}
        )
        monkeypatch.setattr(
            "matrixcli.client.aiohttp.ClientSession", lambda **kw: http
        )
        asyncio.run(session._add_direct("!dm:hs", ALICE))
        body = http.put_bodies[0]
        assert body["@other:hs"] == ["!old:hs"]
        assert body[ALICE] == ["!prev:hs", "!dm:hs"]

    def test_on_invite_member_records_a_direct_invite(self, session):
        ev = InviteMemberEvent.from_dict(
            {
                "type": "m.room.member",
                "event_id": "$m",
                "sender": ALICE,
                "state_key": ME,
                "origin_server_ts": 100,
                "content": {"membership": "invite", "is_direct": True},
            }
        )
        room = SimpleNamespace(room_id="!dm:hs")
        asyncio.run(session._on_invite_member(room, ev))
        assert session._direct_invites == {"!dm:hs": ALICE}

    def test_reject_invite_leaves_the_invited_room(self, session):
        session.client.invited_rooms["!inv:hs"] = SimpleNamespace(
            display_name="x", inviter=ALICE
        )
        session.state["invites"] = {"!inv:hs": {"title": "x", "inviter": ALICE}}
        left = []

        async def fake_leave(room_id):
            left.append(room_id)
            return SimpleNamespace()

        session.client.room_leave = fake_leave
        ok, _ = asyncio.run(session.reject_invite("!inv:hs"))
        assert ok and left == ["!inv:hs"]
        assert "!inv:hs" not in session.client.invited_rooms
        assert session.state["invites"] == {}

    def test_leave_room_calls_room_leave_and_drops_it(self, session, fake_room):
        session.client.rooms["!a:hs"] = fake_room("!a:hs")
        session.state["room_meta"]["!a:hs"] = {"title": "x"}
        left = []

        async def fake_leave(room_id):
            left.append(room_id)
            return SimpleNamespace()

        session.client.room_leave = fake_leave
        ok, _ = asyncio.run(session.leave_room("!a:hs"))
        assert ok and left == ["!a:hs"]
        assert "!a:hs" not in session.client.rooms

    def test_leave_room_failure_keeps_the_room(self, session, fake_room):
        session.client.rooms["!a:hs"] = fake_room("!a:hs")

        async def fake_leave(room_id):
            return RoomLeaveError.from_dict({"errcode": "M_FORBIDDEN", "error": "no"})

        session.client.room_leave = fake_leave
        ok, msg = asyncio.run(session.leave_room("!a:hs"))
        assert not ok and "no" in msg
        assert "!a:hs" in session.client.rooms


class TestInvitesPersist:
    """An invite has to outlive the sync that delivered it: the server sends
    it once, and every launch after the first resumes from a token."""

    def test_a_live_invite_is_written_to_the_snapshot(self, session):
        session.client.invited_rooms["!inv:hs"] = SimpleNamespace(
            display_name="Secret Club", inviter=ALICE
        )
        session.dashboard()
        assert session.state["invites"] == {
            "!inv:hs": {"title": "Secret Club", "inviter": ALICE}
        }

    def test_the_snapshot_carries_the_invite_when_the_sync_does_not(self, session):
        # What a resumed launch sees: nothing in invited_rooms, everything in
        # state.json.
        session.state["invites"] = {"!inv:hs": {"title": "Secret Club", "inviter": ALICE}}
        invites = session.dashboard()["invites"]
        assert [(e.room_id, e.title, e.person) for e in invites] == [
            ("!inv:hs", "Secret Club", ALICE)
        ]
        assert invites[0].is_invite

    def test_a_joined_room_drops_its_stored_invite(self, session):
        session.state["invites"] = {"!inv:hs": {"title": "x", "inviter": ALICE}}
        session.state["room_meta"]["!inv:hs"] = {"title": "x"}
        assert session.dashboard()["invites"] == []
        assert session.state["invites"] == {}

    def test_accepting_clears_the_stored_invite(self, session):
        session.client.invited_rooms["!inv:hs"] = SimpleNamespace(
            display_name="x", inviter=ALICE
        )
        session.state["invites"] = {"!inv:hs": {"title": "x", "inviter": ALICE}}

        async def fake_join(room_id):
            return SimpleNamespace(room_id=room_id)

        session.client.join = fake_join
        assert asyncio.run(session.accept_invite("!inv:hs"))[0]
        assert session.state["invites"] == {}

    def test_the_snapshot_persists_the_direct_peer(self, session):
        # The is_direct peer, learned live, has to ride into the snapshot so a
        # DM invite accepted after a relaunch can still update m.direct.
        session.client.invited_rooms["!dm:hs"] = SimpleNamespace(
            display_name="DM", inviter=ALICE
        )
        session._direct_invites["!dm:hs"] = ALICE
        session.dashboard()
        assert session.state["invites"]["!dm:hs"]["direct_peer"] == ALICE

    def test_persisted_direct_peer_updates_m_direct_after_relaunch(
        self, session, monkeypatch
    ):
        # A resumed launch has an empty _direct_invites, but the snapshot kept
        # the peer, so accepting still files the room in m.direct.
        session.client.invited_rooms["!dm:hs"] = SimpleNamespace(
            display_name="x", inviter=ALICE
        )
        session.state["invites"] = {
            "!dm:hs": {"title": "x", "inviter": ALICE, "direct_peer": ALICE}
        }
        assert session._direct_invites == {}

        async def fake_join(room_id):
            return SimpleNamespace(room_id=room_id)

        session.client.join = fake_join
        http = FakeAccountDataHttp(404)
        monkeypatch.setattr(
            "matrixcli.client.aiohttp.ClientSession", lambda **kw: http
        )

        async def go():
            ok, _ = await session.accept_invite("!dm:hs")
            for t in list(session._direct_tasks):
                await t
            return ok

        assert asyncio.run(go())
        assert http.put_bodies == [{ALICE: ["!dm:hs"]}]
        assert session.direct_by_room["!dm:hs"] == ALICE

    def test_a_leave_pops_a_pending_direct_invite(self, session):
        # A declined (or left) room must not stay filed under the old peer.
        session._direct_invites["!dm:hs"] = ALICE
        response = SimpleNamespace(
            rooms=SimpleNamespace(join={}, leave={"!dm:hs": SimpleNamespace()})
        )
        session._record_room_timestamps(response)
        assert "!dm:hs" not in session._direct_invites

    def test_rejecting_elsewhere_arrives_as_a_leave_and_clears_it(self, session):
        session.state["invites"] = {"!inv:hs": {"title": "x", "inviter": ALICE}}
        response = SimpleNamespace(
            rooms=SimpleNamespace(join={}, leave={"!inv:hs": SimpleNamespace()})
        )
        session._record_room_timestamps(response)
        assert session.state["invites"] == {}


class TestUnreadSummary:
    """The reading behind 'matrix --check', taken from the state snapshot."""

    def state(self):
        return {
            "room_meta": {
                "!a:hs": {"title": "Committee", "unread": 3, "highlights": 1},
                "!b:hs": {"title": "Alice", "unread": 1, "person": ALICE},
                "!quiet:hs": {"title": "Quiet", "unread": 0},
                "!s:hs": {"title": "Space", "unread": 9, "is_space": True},
            },
            "invites": {"!i:hs": {"title": "General", "inviter": BOB}},
        }

    def test_counts_rooms_and_invites(self):
        summary = unread_summary(self.state())
        assert summary["unread"] == 4  # the space's 9 are not messages
        assert summary["highlights"] == 1
        assert summary["invites"] == 1
        assert summary["total"] == 5  # one invite counts as one thing waiting
        assert summary["new"] is True
        assert [r["title"] for r in summary["rooms"]] == ["Committee", "Alice"]
        assert summary["rooms"][1]["is_direct"] is True
        assert summary["invited"] == [
            {"room_id": "!i:hs", "title": "General", "inviter": BOB}
        ]

    def test_an_empty_state_is_nothing_new(self):
        summary = unread_summary({})
        assert summary["new"] is False
        assert (summary["total"], summary["rooms"], summary["invited"]) == (0, [], [])

    def test_an_invite_alone_is_something_new(self):
        summary = unread_summary({"invites": {"!i:hs": {"title": "General"}}})
        assert summary["new"] is True and summary["total"] == 1

    def test_a_session_summary_refreshes_the_snapshot_first(self, session, fake_room):
        session.client.rooms["!a:hs"] = fake_room("!a:hs", display_name="Live", unread=2)
        session.client.invited_rooms["!inv:hs"] = SimpleNamespace(
            display_name="Invited", inviter=ALICE
        )
        summary = session.check_summary()
        assert summary["unread"] == 2
        assert [r["title"] for r in summary["rooms"]] == ["Live"]
        assert [i["title"] for i in summary["invited"]] == ["Invited"]


class TestLoadOlder:
    def test_paginates_and_stops_at_the_beginning(self, session):
        calls = []
        batches = {
            "": SimpleNamespace(chunk=[text_event("$3", ALICE, 300, "c")], end="tok1"),
            "tok1": SimpleNamespace(chunk=[text_event("$2", ALICE, 200, "b")], end="tok2"),
            "tok2": SimpleNamespace(chunk=[], end=None),
        }

        async def fake_room_messages(room_id, start, direction, limit):
            calls.append(start)
            return batches[start]

        session.client.room_messages = fake_room_messages
        first = asyncio.run(session.load_older("!a:hs"))
        assert [m.event_id for m in first] == ["$3"]
        second = asyncio.run(session.load_older("!a:hs"))
        assert [m.event_id for m in second] == ["$2"]
        assert asyncio.run(session.load_older("!a:hs")) == []
        assert asyncio.run(session.load_older("!a:hs")) == []
        assert calls == ["", "tok1", "tok2"]

    def test_oldest_first_within_a_batch(self, session):
        async def fake_room_messages(room_id, start, direction, limit):
            return SimpleNamespace(
                chunk=[
                    text_event("$new", ALICE, 300, "newer"),
                    text_event("$old", BOB, 100, "older"),
                ],
                end="tok",
            )

        session.client.room_messages = fake_room_messages
        msgs = asyncio.run(session.load_older("!a:hs"))
        assert [m.event_id for m in msgs] == ["$old", "$new"]

    def test_reset_pagination_forgets_position_and_done_flag(self, session):
        # The screen that owned the back-paginated messages is gone; a token
        # resuming from its depth would skip everything in between on reopen.
        session.pagination_tokens["!a:hs"] = "deep-token"
        session.pagination_done["!a:hs"] = True
        session.reset_pagination("!a:hs")

        async def fake_room_messages(room_id, start, direction, limit):
            return SimpleNamespace(
                chunk=[text_event("$1", ALICE, 100, "hi")], end="tok"
            )

        session.client.room_messages = fake_room_messages
        # Pagination works again (done flag cleared) and starts from the
        # sync position, not the dead screen's depth.
        session.client.next_batch = "now"
        msgs = asyncio.run(session.load_older("!a:hs"))
        assert [m.event_id for m in msgs] == ["$1"]

    def test_reset_pagination_on_an_unvisited_room_is_a_noop(self, session):
        session.reset_pagination("!never:hs")
        assert session.pagination_tokens == {}
        assert session.pagination_done == {}


class TestEchoTimestamp:
    """A send() echo carries this machine's wall clock; the server's
    origin_server_ts must displace it wherever the real event shows up."""

    def test_sync_echo_corrects_the_cached_timestamp(self, session, fake_room):
        session.timelines["!a:hs"].append(
            Message(sender=ME, sender_name="Me", body="hi", ts=99_999_999,
                    event_id="$sent")
        )
        room = fake_room("!a:hs")
        asyncio.run(session._on_message(room, text_event("$sent", ME, 1000, "hi")))
        (cached,) = session.timelines["!a:hs"]
        assert cached.ts == 1000
        assert cached.body == "hi"  # everything else untouched

    def test_history_merge_adopts_the_server_timestamp(self, session):
        session.timelines["!a:hs"].append(
            Message(sender=ME, sender_name="Me", body="hi", ts=99_999_999,
                    event_id="$sent")
        )

        async def fake_room_messages(*args, **kwargs):
            return SimpleNamespace(chunk=[text_event("$sent", ME, 1000, "hi")])

        session.client.room_messages = fake_room_messages
        msgs = asyncio.run(session.load_history("!a:hs", limit=10))
        assert [(m.event_id, m.ts) for m in msgs] == [("$sent", 1000)]


class TestLoadOlderErrors:
    def test_error_is_none_not_beginning(self, session):
        from nio import RoomMessagesError

        async def failing(*args, **kwargs):
            return RoomMessagesError.from_dict(
                {"errcode": "M_UNKNOWN", "error": "boom"}, "!a:hs"
            )

        session.client.room_messages = failing
        assert asyncio.run(session.load_older("!a:hs")) is None
        # And the room is NOT marked done: the next attempt retries.
        assert not session.pagination_done.get("!a:hs")


class TestReactions:
    def react(self, event_id, sender, target, key="👍", ts=100):
        return Event.parse_event(
            {
                "type": "m.reaction",
                "event_id": event_id,
                "sender": sender,
                "origin_server_ts": ts,
                "content": {
                    "m.relates_to": {
                        "rel_type": "m.annotation",
                        "event_id": target,
                        "key": key,
                    }
                },
            }
        )

    def test_reactions_aggregate_per_key(self, session, fake_room):
        room = fake_room("!a:hs")
        for eid, sender, key in (
            ("$r1", ALICE, "👍"),
            ("$r2", BOB, "👍"),
            ("$r3", ALICE, "🎉"),
        ):
            asyncio.run(session._on_reaction(room, self.react(eid, sender, "$m", key)))
        assert session.reaction_summary("!a:hs", "$m") == [("👍", 2), ("🎉", 1)]
        # The room view is nudged to redraw.
        assert session.last_event_id["!a:hs"] == "$r3"

    def test_reaction_detail_names_the_senders(self, session, fake_room):
        # Keys in badge (summary) order, names resolved through the member
        # map and sorted; an unknown sender falls back to the bare id.
        room = fake_room("!a:hs", names={ALICE: "Alice", BOB: "Bob"})
        session.client.rooms["!a:hs"] = room
        for eid, sender, key in (
            ("$r1", BOB, "👍"),
            ("$r2", ALICE, "👍"),
            ("$r3", "@stranger:hs", "🎉"),
        ):
            asyncio.run(session._on_reaction(room, self.react(eid, sender, "$m", key)))
        assert session.reaction_detail("!a:hs", "$m") == [
            ("👍", [(ALICE, "Alice"), (BOB, "Bob")]),
            ("🎉", [("@stranger:hs", "@stranger:hs")]),
        ]

    def test_variation_selector_variants_count_as_one_key(self, session, fake_room):
        # "👍" and "👍️" are the same vote; clients disagree on which
        # form they send.
        room = fake_room("!a:hs")
        asyncio.run(session._on_reaction(room, self.react("$r1", ALICE, "$m", "👍")))
        asyncio.run(
            session._on_reaction(room, self.react("$r2", BOB, "$m", "👍️"))
        )
        assert session.reaction_summary("!a:hs", "$m") == [("👍", 2)]

    def test_redelivered_reaction_does_not_double_count(self, session, fake_room):
        room = fake_room("!a:hs")
        asyncio.run(session._on_reaction(room, self.react("$r1", ALICE, "$m")))
        asyncio.run(session._on_reaction(room, self.react("$r1", ALICE, "$m")))
        assert session.reaction_summary("!a:hs", "$m") == [("👍", 1)]

    def test_refetched_reaction_tombstone_subtracts_that_sender(
        self, session, fake_room
    ):
        # A gappy sync can skip the redaction; the tombstone subtracts the vote.

        room = fake_room("!a:hs")
        session.client.rooms["!a:hs"] = room
        asyncio.run(session._on_reaction(room, self.react("$r1", ALICE, "$m")))
        assert session.reaction_summary("!a:hs", "$m") == [("👍", 1)]
        tombstone = Event.parse_event(
            {
                "type": "m.reaction",
                "event_id": "$r1",
                "sender": ALICE,
                "origin_server_ts": 100,
                "content": {},
                "unsigned": {
                    "redacted_because": {
                        "type": "m.room.redaction",
                        "event_id": "$rx",
                        "sender": ALICE,
                        "origin_server_ts": 300,
                        "content": {},
                        "redacts": "$r1",
                    }
                },
            }
        )
        assert session._to_message(room, tombstone) is None
        assert session.reaction_summary("!a:hs", "$m") == []

    def test_redacting_a_reaction_subtracts_that_sender(self, session, fake_room):
        from nio import RedactionEvent

        room = fake_room("!a:hs")
        asyncio.run(session._on_reaction(room, self.react("$r1", ALICE, "$m")))
        asyncio.run(session._on_reaction(room, self.react("$r2", BOB, "$m")))
        redaction = RedactionEvent.from_dict(
            {
                "type": "m.room.redaction",
                "event_id": "$del",
                "sender": ALICE,
                "origin_server_ts": 400,
                "redacts": "$r1",
                "content": {},
            }
        )
        asyncio.run(session._on_redaction(SimpleNamespace(room_id="!a:hs"), redaction))
        assert session.reaction_summary("!a:hs", "$m") == [("👍", 1)]

    def test_fetched_reaction_is_recorded_not_rendered(self, session, fake_room):
        room = fake_room("!a:hs")
        assert session._to_message(room, self.react("$r1", ALICE, "$m")) is None
        assert session.reaction_summary("!a:hs", "$m") == [("👍", 1)]

    def test_undecryptable_encrypted_reaction_is_still_counted(
        self, session, fake_room
    ):
        # The relation is cleartext on the wrapper; no decrypt-failure row.

        ev = Event.parse_event(
            {
                "type": "m.room.encrypted",
                "event_id": "$enc",
                "sender": ALICE,
                "origin_server_ts": 100,
                "room_id": "!a:hs",
                "content": {
                    "algorithm": "m.megolm.v1.aes-sha2",
                    "ciphertext": "xxx",
                    "device_id": "DEV",
                    "sender_key": "k",
                    "session_id": "s",
                    "m.relates_to": {
                        "rel_type": "m.annotation",
                        "event_id": "$m",
                        "key": "👍",
                    },
                },
            }
        )
        room = fake_room("!a:hs")
        assert session._to_message(room, ev) is None
        assert session.reaction_summary("!a:hs", "$m") == [("👍", 1)]

    def test_undecryptable_reaction_with_a_list_target_does_not_raise(
        self, session, fake_room
    ):
        # A sender can put a LIST where the target event id belongs. It must
        # not ride into _note_reaction and crash setdefault on an unhashable
        # key (the F1 crash); the row is simply dropped.
        ev = Event.parse_event(
            {
                "type": "m.room.encrypted",
                "event_id": "$enc",
                "sender": ALICE,
                "origin_server_ts": 100,
                "room_id": "!a:hs",
                "content": {
                    "algorithm": "m.megolm.v1.aes-sha2",
                    "ciphertext": "xxx",
                    "device_id": "DEV",
                    "sender_key": "k",
                    "session_id": "s",
                    "m.relates_to": {
                        "rel_type": "m.annotation",
                        "event_id": ["x"],
                        "key": "x",
                    },
                },
            }
        )
        room = fake_room("!a:hs")
        assert session._to_message(room, ev) is None  # no TypeError
        assert session.reactions.get("!a:hs") in (None, {})


class TestMentions:
    def test_structured_mention_flags_the_message(self, session):
        ev = text_event("$1", ALICE, 100, "please check this")
        ev.source["content"]["m.mentions"] = {"user_ids": [ME]}
        assert session._to_message(None, ev).mentions_me is True

    def test_display_name_in_body_flags_the_message(self, session):
        session.my_name = "Treasurer"
        ev = text_event("$1", ALICE, 100, "ask treasurer about invoices")
        assert session._to_message(None, ev).mentions_me is True

    def test_plain_chatter_is_not_flagged(self, session):
        session.my_name = "Treasurer"
        ev = text_event("$1", ALICE, 100, "lunch is at noon")
        assert session._to_message(None, ev).mentions_me is False

    def test_own_message_is_never_a_ping(self, session):
        ev = text_event("$1", ME, 100, f"I am {ME}")
        assert session._to_message(None, ev).mentions_me is False

    def test_intentional_mentions_are_authoritative(self, session):
        # m.mentions is set but does not name us: the body must not ping.
        session.my_name = "Treasurer"
        ev = text_event("$1", ALICE, 100, "hey treasurer, look here")
        ev.source["content"]["m.mentions"] = {"user_ids": [BOB]}
        assert session._to_message(None, ev).mentions_me is False

    def test_room_mention_pings_everyone(self, session):
        ev = text_event("$1", ALICE, 100, "heads up")
        ev.source["content"]["m.mentions"] = {"room": True}
        assert session._to_message(None, ev).mentions_me is True

    def test_legacy_name_matches_at_word_boundaries_only(self, session):
        session.my_name = "sam"
        inside = text_event("$1", ALICE, 100, "here is a sample file")
        assert session._to_message(None, inside).mentions_me is False
        named = text_event("$2", ALICE, 100, "hi sam")
        assert session._to_message(None, named).mentions_me is True

    def test_entry_carries_the_highlight_count(self, session, fake_room):
        room = fake_room("!a:hs", unread=5, highlights=2)
        e = session._entry(room)
        assert (e.unread, e.highlights) == (5, 2)

    def test_edit_keeps_the_ping_from_new_content(self, session):
        # An m.replace edit lists only newly added mentions at the top level
        # (Element sends {}); the full set is in m.new_content, so a typo-fix of
        # a message that pinged us must still read as a ping.
        src = edit_source("$e", ALICE, 200, "fixed typo", "$orig")
        src["content"]["m.mentions"] = {}
        src["content"]["m.new_content"]["m.mentions"] = {"user_ids": [ME]}
        ev = Event.parse_event(src)
        assert session._to_message(None, ev).mentions_me is True

    def test_edit_dropping_the_mention_clears_the_ping(self, session):
        # The authoritative set lives in new_content: if the edit drops us from
        # it, the ping is gone even though the top level still names us.
        src = edit_source("$e", ALICE, 200, "no more ping", "$orig")
        src["content"]["m.mentions"] = {"user_ids": [ME]}
        src["content"]["m.new_content"]["m.mentions"] = {"user_ids": [BOB]}
        ev = Event.parse_event(src)
        assert session._to_message(None, ev).mentions_me is False


class TestStickersAndEmotes:
    def test_sticker_becomes_a_visible_media_row(self, session):
        ev = Event.parse_event(
            {
                "type": "m.sticker",
                "event_id": "$s",
                "sender": ALICE,
                "origin_server_ts": 100,
                "room_id": "!a:hs",
                "content": {
                    "body": "party",
                    "url": "mxc://hs/sticker",
                    "info": {"mimetype": "image/png", "size": 1234},
                },
            }
        )
        m = session._to_message(None, ev)
        assert m is not None
        assert m.sticker is True
        assert m.body == "party"
        assert m.media_url == "mxc://hs/sticker"
        assert m.media_mime == "image/png"

    def test_emote_is_flagged(self, session):
        ev = Event.parse_event(
            {
                "type": "m.room.message",
                "event_id": "$e",
                "sender": ALICE,
                "origin_server_ts": 100,
                "content": {"msgtype": "m.emote", "body": "waves"},
            }
        )
        m = session._to_message(None, ev)
        assert m is not None and m.emote is True

    def test_thread_sticker_keeps_its_thread_root(self, session):
        # A sticker sent in a thread must carry thread_root, or it renders in
        # the main timeline and can wrongly anchor m.fully_read.
        ev = Event.parse_event(
            {
                "type": "m.sticker",
                "event_id": "$s",
                "sender": ALICE,
                "origin_server_ts": 100,
                "room_id": "!a:hs",
                "content": {
                    "body": "party",
                    "url": "mxc://hs/sticker",
                    "m.relates_to": {"rel_type": "m.thread", "event_id": "$root"},
                },
            }
        )
        m = session._to_message(None, ev)
        assert m is not None and m.sticker is True
        assert m.thread_root == "$root"

    def test_redacted_sticker_is_tombstoned_on_refetch(self, session):
        # A sticker deleted while away comes back redacted; it must tombstone,
        # not vanish (preserve-invariant).
        ev = Event.parse_event(
            {
                "type": "m.sticker",
                "event_id": "$s",
                "sender": ALICE,
                "origin_server_ts": 100,
                "room_id": "!a:hs",
                "content": {},
                "unsigned": {
                    "redacted_because": {
                        "type": "m.room.redaction",
                        "event_id": "$rx",
                        "sender": BOB,
                        "origin_server_ts": 150,
                        "content": {},
                        "redacts": "$s",
                    }
                },
            }
        )
        m = session._to_message(None, ev)
        assert m is not None
        assert m.event_id == "$s"
        assert m.redacted_ts == 150

    def test_encrypted_sticker_decrypted_in_to_message_yields_a_row(self, session):
        # An encrypted sticker fetched via /relations arrives as a MegolmEvent
        # and is decrypted here; the sticker handling runs after the decrypt, so
        # the just-decrypted StickerEvent is not dropped.
        wrapper = Event.parse_event(
            {
                "type": "m.room.encrypted",
                "event_id": "$enc",
                "sender": ALICE,
                "origin_server_ts": 100,
                "room_id": "!a:hs",
                "content": {
                    "algorithm": "m.megolm.v1.aes-sha2",
                    "ciphertext": "xxx",
                    "device_id": "DEV",
                    "sender_key": "k",
                    "session_id": "s",
                },
            }
        )
        sticker = Event.parse_event(
            {
                "type": "m.sticker",
                "event_id": "$enc",
                "sender": ALICE,
                "origin_server_ts": 100,
                "room_id": "!a:hs",
                "content": {
                    "body": "party",
                    "url": "mxc://hs/sticker",
                    "info": {"mimetype": "image/png", "size": 10},
                },
            }
        )
        session.client.decrypt_event = lambda e: sticker
        m = session._to_message(None, wrapper)
        assert m is not None and m.sticker is True
        assert m.media_url == "mxc://hs/sticker"


class TestOwnEdits:
    def test_send_edit_wire_format_and_local_cache(self, session):
        target = Message(sender=ME, sender_name="Me", body="typo", ts=100,
                         event_id="$o")
        sent = {}

        async def room_send(room_id, message_type, content, **kwargs):
            sent.update(room_id=room_id, type=message_type, content=content)
            return SimpleNamespace(event_id="$new")

        session.client.room_send = room_send
        ok, info = asyncio.run(session.send_edit("!a:hs", target, "fixed"))
        assert ok and info == "$new"
        content = sent["content"]
        assert content["body"] == "* fixed"
        assert content["m.new_content"]["body"] == "fixed"
        assert content["m.relates_to"] == {
            "rel_type": "m.replace",
            "event_id": "$o",
        }
        # Cached at once, so the next redraw folds without waiting for sync.
        cached = list(session.timelines["!a:hs"])
        assert [(m.event_id, m.replaces, m.body) for m in cached] == [
            ("$new", "$o", "fixed")
        ]
        folded = fold_edits([target, *cached])
        assert [(m.event_id, m.body) for m in folded] == [("$o", "fixed")]

    def test_send_edit_does_not_duplicate_the_sync_echo(self, session):
        # The sync copy of the edit landed first; send_edit must not append a
        # second row for the same event id.
        target = Message(sender=ME, sender_name="Me", body="typo", ts=100,
                         event_id="$o")
        session.timelines["!a:hs"].append(
            Message(sender=ME, sender_name="Me", body="fixed", ts=150,
                    event_id="$new", replaces="$o")
        )

        async def room_send(room_id, message_type, content, **kwargs):
            return SimpleNamespace(event_id="$new")

        session.client.room_send = room_send
        asyncio.run(session.send_edit("!a:hs", target, "fixed"))
        ids = [m.event_id for m in session.timelines["!a:hs"]]
        assert ids.count("$new") == 1

    def test_redact_flags_the_cached_copy(self, session):
        session.timelines["!a:hs"].append(
            Message(sender=ME, sender_name="Me", body="oops", ts=100,
                    event_id="$o")
        )

        async def room_redact(room_id, event_id, reason=None):
            return SimpleNamespace(event_id="$del")

        session.client.room_redact = room_redact
        ok, info = asyncio.run(session.redact("!a:hs", "$o"))
        assert ok
        (cached,) = session.timelines["!a:hs"]
        assert cached.redacted_ts > 0
        assert cached.body == "oops"  # kept for the history popup


class TestConnect:
    def _prep(self, session, monkeypatch, whoami, password=None):
        from nio import AsyncClient

        monkeypatch.setattr(
            session.cfg,
            "load_token",
            lambda: {"access_token": "tok", "device_id": "DEV"},
            raising=False,
        )
        cleared = []
        monkeypatch.setattr(
            session.cfg, "clear_token", lambda: cleared.append(True), raising=False
        )
        saved = {}
        monkeypatch.setattr(
            session.cfg,
            "save_token",
            lambda token, device: saved.update(token=token, device=device),
            raising=False,
        )
        monkeypatch.setattr(
            session.cfg, "get_password", lambda: password, raising=False
        )
        monkeypatch.setattr(session.client, "load_store", lambda: None)
        monkeypatch.setattr(AsyncClient, "should_upload_keys", False)

        async def fake_whoami():
            return whoami

        monkeypatch.setattr(session.client, "whoami", fake_whoami)
        return cleared, saved

    def test_valid_token_restores_session(self, session, monkeypatch):
        cleared, saved = self._prep(session, monkeypatch, SimpleNamespace(user_id=ME))
        ok, msg = asyncio.run(session.connect())
        assert ok
        assert not cleared and not saved

    def test_transient_whoami_error_keeps_token(self, session, monkeypatch):
        whoami = SimpleNamespace(message="Gateway timeout", status_code="M_UNKNOWN")
        cleared, saved = self._prep(session, monkeypatch, whoami, password="hunter2")
        login_calls = []

        async def fake_login(*args, **kwargs):
            login_calls.append(True)

        monkeypatch.setattr(session.client, "login", fake_login)
        ok, msg = asyncio.run(session.connect())
        assert not ok
        assert not cleared, "a transient error must not discard the token"
        assert not login_calls, "must not mint a new device via password login"
        assert "kept" in msg

    def test_offline_whoami_starts_from_cache(self, session, monkeypatch):
        cleared, saved = self._prep(
            session, monkeypatch, SimpleNamespace(user_id=ME), password="hunter2"
        )

        async def dead_network():
            raise aiohttp.ClientError("no route to host")

        monkeypatch.setattr(session.client, "whoami", dead_network)
        login_calls = []

        async def fake_login(*args, **kwargs):
            login_calls.append(True)

        monkeypatch.setattr(session.client, "login", fake_login)
        ok, msg = asyncio.run(session.connect())
        # A dead network is not a fatal launch error: the token, crypto
        # store, and message cache are enough to read everything offline.
        assert ok
        assert not cleared, "the cached token must survive an offline launch"
        assert not login_calls, "must not mint a new device via password login"
        assert "offline" in msg

    def test_rejected_token_clears_and_relogins(self, session, monkeypatch):
        whoami = SimpleNamespace(status_code="M_UNKNOWN_TOKEN", message="bad token")
        cleared, saved = self._prep(session, monkeypatch, whoami, password="hunter2")

        async def fake_login(password, device_name=None):
            assert password == "hunter2"
            return SimpleNamespace(access_token="new-tok", device_id="NEWDEV")

        monkeypatch.setattr(session.client, "login", fake_login)
        ok, msg = asyncio.run(session.connect())
        assert ok
        assert cleared
        assert saved == {"token": "new-tok", "device": "NEWDEV"}

    def test_relogin_with_new_device_id_rebuilds_the_client(
        self, session, monkeypatch
    ):
        # A new device id needs a rebuilt client, or we sign as the old device.
        whoami = SimpleNamespace(status_code="M_UNKNOWN_TOKEN", message="bad")
        cleared, saved = self._prep(session, monkeypatch, whoami, password="hunter2")
        original = session.client
        monkeypatch.setattr(session.client, "store", object(), raising=False)

        async def fake_login(password, device_name=None):
            return SimpleNamespace(access_token="new-tok", device_id="OTHERDEV")

        monkeypatch.setattr(session.client, "login", fake_login)
        ok, msg = asyncio.run(session.connect())
        assert ok
        assert session.client is not original
        assert session.client.device_id == "OTHERDEV"
        assert saved == {"token": "new-tok", "device": "OTHERDEV"}

    def test_relogin_with_same_device_id_keeps_the_client(
        self, session, monkeypatch
    ):
        whoami = SimpleNamespace(status_code="M_UNKNOWN_TOKEN", message="bad")
        cleared, saved = self._prep(session, monkeypatch, whoami, password="hunter2")
        original = session.client
        monkeypatch.setattr(session.client, "store", object(), raising=False)

        async def fake_login(password, device_name=None):
            return SimpleNamespace(access_token="new-tok", device_id="DEV")

        monkeypatch.setattr(session.client, "login", fake_login)
        ok, msg = asyncio.run(session.connect())
        assert ok
        assert session.client is original
        assert saved == {"token": "new-tok", "device": "DEV"}

    def test_rejected_token_without_password_asks_for_one(
        self, session, monkeypatch
    ):
        whoami = SimpleNamespace(status_code="M_UNKNOWN_TOKEN", message="bad")
        cleared, saved = self._prep(session, monkeypatch, whoami, password=None)
        # Missing credentials are not a fatal launch error: the app answers
        # this by showing the setup screen.
        with pytest.raises(NeedsPassword):
            asyncio.run(session.connect())
        assert cleared

    def test_unreadable_store_resets_and_relogins(self, session, monkeypatch):
        # restore_login (not a later load_store) is what raises when the store
        # was written under the previous pickle key; connect must catch it there.
        whoami = SimpleNamespace(user_id=ME)
        cleared, saved = self._prep(session, monkeypatch, whoami, password="hunter2")

        def boom(**kwargs):
            raise Exception("MAC tag mismatch")

        reset_called = []
        monkeypatch.setattr(session.client, "restore_login", boom)
        monkeypatch.setattr(
            session, "_reset_store", lambda: reset_called.append(True)
        )

        async def fake_login(password, device_name=None):
            return SimpleNamespace(access_token="new-tok", device_id="NEWDEV")

        monkeypatch.setattr(session.client, "login", fake_login)
        ok, msg = asyncio.run(session.connect())
        assert ok
        assert reset_called and cleared
        assert saved == {"token": "new-tok", "device": "NEWDEV"}
        assert "reset" in msg and "verify" in msg
        # The clean message must not echo the store key or any token.
        assert "pickle" not in msg.lower()

    def test_unreadable_store_on_no_token_login_resets_and_retries(
        self, session, monkeypatch
    ):
        # With no token, the store raise comes out of login, not restore_login.
        from nio import AsyncClient

        monkeypatch.setattr(
            session.cfg, "get_password", lambda: "hunter2", raising=False
        )
        saved = {}
        monkeypatch.setattr(
            session.cfg,
            "save_token",
            lambda token, device: saved.update(token=token, device=device),
            raising=False,
        )
        monkeypatch.setattr(AsyncClient, "should_upload_keys", False)

        calls = []
        logged_out = []
        reset_called = []

        async def bad_login(password, device_name=None):
            calls.append("first")
            session.client.access_token = "half-tok"
            raise Exception("MAC tag mismatch")

        async def fake_logout(*args, **kwargs):
            logged_out.append(True)

        def fake_reset():
            reset_called.append(True)

            async def good_login(password, device_name=None):
                calls.append("retry")
                return SimpleNamespace(access_token="new-tok", device_id="NEWDEV")

            monkeypatch.setattr(session.client, "login", good_login)
            monkeypatch.setattr(session.client, "load_store", lambda: None)

        monkeypatch.setattr(session.client, "login", bad_login)
        monkeypatch.setattr(session.client, "logout", fake_logout)
        monkeypatch.setattr(session, "_reset_store", fake_reset)

        ok, msg = asyncio.run(session.connect())
        assert ok
        assert calls == ["first", "retry"]
        assert reset_called
        # The half-created session from the first login was signed out.
        assert logged_out
        assert saved == {"token": "new-tok", "device": "NEWDEV"}
        assert "reset" in msg and "verify" in msg

    def test_login_transport_raise_does_not_wipe_the_store(
        self, session, monkeypatch
    ):
        # A raise WITHOUT an access token means the request itself failed
        # (network), not the store load; resetting would destroy a good store.
        monkeypatch.setattr(
            session.cfg, "get_password", lambda: "hunter2", raising=False
        )
        reset_called = []
        monkeypatch.setattr(
            session, "_reset_store", lambda: reset_called.append(True)
        )

        async def bad_login(password, device_name=None):
            raise Exception("Cannot connect to host")

        monkeypatch.setattr(session.client, "login", bad_login)
        ok, msg = asyncio.run(session.connect())
        assert not ok
        assert not reset_called
        assert "login failed" in msg

    def test_wrong_password_asks_again(self, session, monkeypatch):
        from nio import LoginError

        monkeypatch.setattr(
            session.cfg, "get_password", lambda: "wrong", raising=False
        )
        error = LoginError("Invalid password")
        error.status_code = "M_FORBIDDEN"

        async def fake_login(password, device_name=None):
            return error

        monkeypatch.setattr(session.client, "login", fake_login)
        with pytest.raises(NeedsPassword, match="Invalid password"):
            asyncio.run(session.connect())

    def test_other_login_errors_stay_fatal(self, session, monkeypatch):
        from nio import LoginError

        monkeypatch.setattr(
            session.cfg, "get_password", lambda: "hunter2", raising=False
        )
        # Rate limiting is not something a new password fixes, so it must not
        # send the user back to the setup screen.
        error = LoginError("Too Many Requests")
        error.status_code = "M_LIMIT_EXCEEDED"

        async def fake_login(password, device_name=None):
            return error

        monkeypatch.setattr(session.client, "login", fake_login)
        ok, msg = asyncio.run(session.connect())
        assert not ok
        assert "Too Many Requests" in msg

    def test_unreadable_store_without_password_asks_for_one(
        self, session, monkeypatch
    ):
        cleared, saved = self._prep(
            session, monkeypatch, SimpleNamespace(), password=None
        )
        monkeypatch.setattr(
            session.client, "restore_login", lambda **kw: (_ for _ in ()).throw(Exception("MAC"))
        )
        monkeypatch.setattr(session, "_reset_store", lambda: None)
        with pytest.raises(NeedsPassword, match="reset"):
            asyncio.run(session.connect())


class TestDiscoverHomeserver:
    """Setup asks only for a user id; the homeserver comes from the domain's
    .well-known, which is how @you:example.org lives on matrix.example.org."""

    class FakeGet:
        def __init__(self, payload, status=200, boom=None):
            self.payload, self.status, self.boom = payload, status, boom
            self.urls = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def get(self, url, **kwargs):
            self.urls.append(url)
            outer = self

            class Ctx:
                async def __aenter__(ctx):
                    if outer.boom:
                        raise outer.boom
                    return SimpleNamespace(status=outer.status, json=outer._json)

                async def __aexit__(ctx, *args):
                    return False

            return Ctx()

        async def _json(self, content_type=None):
            return self.payload

    def run(self, monkeypatch, fake, user_id="@me:example.org"):
        from matrixcli.client import discover_homeserver

        monkeypatch.setattr(
            "matrixcli.client.aiohttp.ClientSession", lambda **kw: fake
        )
        return asyncio.run(discover_homeserver(user_id))

    def test_uses_the_published_base_url(self, monkeypatch):
        fake = self.FakeGet({"m.homeserver": {"base_url": "https://matrix.example.org/"}})
        assert self.run(monkeypatch, fake) == "https://matrix.example.org"
        assert fake.urls == ["https://example.org/.well-known/matrix/client"]

    def test_no_well_known_falls_back_to_the_domain(self, monkeypatch):
        assert self.run(monkeypatch, self.FakeGet(None, status=404)) == (
            "https://example.org"
        )

    def test_unreachable_domain_falls_back(self, monkeypatch):
        fake = self.FakeGet(None, boom=aiohttp.ClientError("dns"))
        assert self.run(monkeypatch, fake) == "https://example.org"

    def test_http_base_url_is_refused(self, monkeypatch):
        # A well-known that downgrades to http would put the access token on
        # the wire in the clear.
        fake = self.FakeGet({"m.homeserver": {"base_url": "http://matrix.example.org"}})
        assert self.run(monkeypatch, fake) == "https://example.org"

    def test_junk_payload_falls_back(self, monkeypatch):
        fake = self.FakeGet({"m.homeserver": "not-a-dict"})
        assert self.run(monkeypatch, fake) == "https://example.org"

    def test_user_id_without_a_domain(self, monkeypatch):
        assert self.run(monkeypatch, self.FakeGet({}), user_id="@me") == ""


class TestRefreshSpaceChildren:
    class FakeHttp:
        def __init__(self, payload, status=200):
            self.payload = payload
            self.status = status
            self.urls = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def get(self, url, headers=None, **kwargs):
            self.urls.append(url)
            outer = self

            class Ctx:
                async def __aenter__(ctx):
                    return SimpleNamespace(
                        status=outer.status, json=outer._json
                    )

                async def __aexit__(ctx, *args):
                    return False

            return Ctx()

        async def _json(self):
            return self.payload

    def test_lenient_parse_of_child_state(self, session, fake_room, monkeypatch):
        session.client.rooms["!s:hs"] = fake_room("!s:hs", room_type="m.space")
        payload = [
            {"type": "m.space.child", "state_key": "!good:hs", "content": {"via": ["hs"]}},
            {"type": "m.space.child", "state_key": "!badvia:hs", "content": {"via": "hs"}},
            {"type": "m.space.child", "state_key": "!removed:hs", "content": {}},
            {"type": "m.space.child", "content": {"via": ["hs"]}},
            {"type": "m.room.member", "state_key": "@u:hs", "content": {"membership": "join"}},
        ]
        fake = self.FakeHttp(payload)
        monkeypatch.setattr(
            "matrixcli.client.aiohttp.ClientSession", lambda **kw: fake
        )
        asyncio.run(session.refresh_space_children())
        # A malformed via (plain string) still counts as a live link; an
        # emptied content or missing state_key does not.
        assert session.space_children["!s:hs"] == {"!good:hs", "!badvia:hs"}
        # The space id is percent-encoded into the path so a hostile id
        # containing "/../" or "?" cannot re-target the request.
        assert "/rooms/%21s%3Ahs/state" in fake.urls[0]
        # Mirrored into state.json, so the next launch can paint the space
        # columns without waiting for this fetch.
        assert session.state["space_children"]["!s:hs"] == ["!badvia:hs", "!good:hs"]

    def test_error_response_leaves_existing_map_alone(
        self, session, fake_room, monkeypatch
    ):
        session.client.rooms["!s:hs"] = fake_room("!s:hs", room_type="m.space")
        session.space_children["!s:hs"] = {"!kept:hs"}
        fake = self.FakeHttp([], status=403)
        monkeypatch.setattr(
            "matrixcli.client.aiohttp.ClientSession", lambda **kw: fake
        )
        asyncio.run(session.refresh_space_children())
        assert session.space_children["!s:hs"] == {"!kept:hs"}


class TestSpacesWithChildChanges:
    def resp(self, join):
        return SimpleNamespace(rooms=SimpleNamespace(join=join))

    def room(self, timeline=(), state=()):
        return SimpleNamespace(
            timeline=SimpleNamespace(events=list(timeline)), state=list(state)
        )

    def test_detects_child_events_in_timeline_and_state(self, session):
        child = SimpleNamespace(
            source={"type": "m.space.child", "state_key": "!r:hs", "content": {}}
        )
        message = SimpleNamespace(source={"type": "m.room.message", "content": {}})
        resp = self.resp(
            {
                "!s1:hs": self.room(timeline=[message, child]),
                "!s2:hs": self.room(state=[child]),
                "!plain:hs": self.room(timeline=[message]),
            }
        )
        assert session.spaces_with_child_changes(resp) == {"!s1:hs", "!s2:hs"}

    def test_matches_bad_events_without_typed_fields(self, session):
        # The malformed child events this whole path exists for arrive as
        # BadEvent, which keeps only the source dict.

        bad = Event.parse_event(
            {
                "type": "m.space.child",
                "event_id": "$c",
                "sender": ALICE,
                "origin_server_ts": 100,
                "room_id": "!s:hs",
                "state_key": "!r:hs",
                "content": {"via": "hs"},
            }
        )
        assert not isinstance(bad, RoomSpaceChildEvent)
        resp = self.resp({"!s:hs": self.room(timeline=[bad])})
        assert session.spaces_with_child_changes(resp) == {"!s:hs"}

    def test_empty_response_is_handled(self, session):
        assert session.spaces_with_child_changes(SimpleNamespace()) == set()
        assert session.spaces_with_child_changes(self.resp({})) == set()


class TestDownloadMedia:
    def media_msg(self, **kw):
        defaults = dict(
            sender=ALICE,
            sender_name="A",
            body="caption",
            ts=1,
            event_id="$1",
            media_url="mxc://hs/abc",
            media_name="report.pdf",
        )
        defaults.update(kw)
        return Message(**defaults)

    def test_saves_dedups_and_sanitizes(self, session, tmp_path):
        async def fake_download(mxc=None, **kwargs):
            assert mxc == "mxc://hs/abc"
            return SimpleNamespace(body=b"data")

        session.client.download = fake_download
        m = self.media_msg(media_name="../report.pdf")
        ok, first = asyncio.run(session.download_media(m, tmp_path))
        assert ok
        assert first == str(tmp_path / "report.pdf")
        assert Path(first).read_bytes() == b"data"
        ok, second = asyncio.run(session.download_media(m, tmp_path))
        assert ok and second == str(tmp_path / "report (1).pdf")

    def test_error_response_reports_reason(self, session, tmp_path):
        async def fake_download(**kwargs):
            return SimpleNamespace(message="not found", status_code="M_NOT_FOUND")

        session.client.download = fake_download
        ok, err = asyncio.run(
            session.download_media(self.media_msg(), tmp_path)
        )
        assert not ok and "not found" in err

    def test_rejects_oversize_advertised(self, session, tmp_path):
        from matrixcli.client import MAX_DOWNLOAD_BYTES

        m = self.media_msg(media_size=MAX_DOWNLOAD_BYTES + 1)
        ok, err = asyncio.run(session.download_media(m, tmp_path))
        assert not ok and "too large" in err

    def test_rejects_oversize_body(self, session, tmp_path):
        from matrixcli.client import MAX_DOWNLOAD_BYTES

        async def fake_download(mxc=None, **kwargs):
            return SimpleNamespace(body=b"x" * (MAX_DOWNLOAD_BYTES + 1))

        session.client.download = fake_download
        ok, err = asyncio.run(session.download_media(self.media_msg(), tmp_path))
        assert not ok and "too large" in err

    def test_written_file_is_owner_only(self, session, tmp_path):
        import stat

        async def fake_download(mxc=None, **kwargs):
            return SimpleNamespace(body=b"data")

        session.client.download = fake_download
        ok, path = asyncio.run(session.download_media(self.media_msg(), tmp_path))
        assert ok
        mode = stat.S_IMODE(__import__("os").stat(path).st_mode)
        assert mode == 0o600

    def test_strips_control_chars_from_filename(self, session, tmp_path):
        async def fake_download(mxc=None, **kwargs):
            return SimpleNamespace(body=b"data")

        session.client.download = fake_download
        m = self.media_msg(media_name="a\x1b[31mb\x07.pdf")
        ok, path = asyncio.run(session.download_media(m, tmp_path))
        assert ok
        # Control bytes (ESC, BEL) are gone; the residual printable text is inert.
        name = Path(path).name
        assert "\x1b" not in name and "\x07" not in name
        assert name == "a[31mb.pdf"

    def test_dotdot_only_name_does_not_escape_directory(self, session, tmp_path):
        async def fake_download(mxc=None, **kwargs):
            return SimpleNamespace(body=b"data")

        session.client.download = fake_download
        m = self.media_msg(media_name="..")
        ok, path = asyncio.run(session.download_media(m, tmp_path))
        assert ok
        assert Path(path).parent == tmp_path
        assert Path(path).name == "download"

    def test_does_not_follow_symlink_at_target(self, session, tmp_path):
        import os

        async def fake_download(mxc=None, **kwargs):
            return SimpleNamespace(body=b"data")

        session.client.download = fake_download
        victim = tmp_path / "victim"
        victim.write_text("precious")
        (tmp_path / "report.pdf").symlink_to(victim)
        ok, path = asyncio.run(
            session.download_media(self.media_msg(media_name="report.pdf"), tmp_path)
        )
        assert ok
        assert Path(path).name == "report (1).pdf"  # skipped the symlink name
        assert victim.read_text() == "precious"  # not written through


class TestInsecureHomeserver:
    def test_http_rejected(self, session):
        session.cfg.homeserver = "http://evil.example"
        assert session._insecure_homeserver() is True

    def test_https_ok(self, session):
        session.cfg.homeserver = "https://matrix.example"
        assert session._insecure_homeserver() is False

    def test_localhost_http_allowed(self, session):
        session.cfg.homeserver = "http://localhost:8008"
        assert session._insecure_homeserver() is False

    def test_ipv6_loopback_http_allowed(self, session):
        # The old first-colon split parsed "[::1]" as host "[" and refused it.
        for hs in ("http://[::1]:8008", "http://[::1]", "http://127.0.0.1"):
            session.cfg.homeserver = hs
            assert session._insecure_homeserver() is False, hs

    def test_connect_refuses_insecure(self, session):
        session.cfg.homeserver = "http://evil.example"
        ok, msg = asyncio.run(session.connect())
        assert not ok and "insecure" in msg


class TestToggleReaction:
    def wire(self, session):
        """Record sends and redactions; each returns a fresh event id."""
        calls = {"sent": [], "redacted": []}

        async def fake_room_send(room_id, message_type, content, **kwargs):
            calls["sent"].append((room_id, message_type, content))
            return SimpleNamespace(event_id=f"$sent{len(calls['sent'])}")

        async def fake_room_redact(room_id, event_id):
            calls["redacted"].append((room_id, event_id))
            return SimpleNamespace(event_id=f"$redact{len(calls['redacted'])}")

        session.client.room_send = fake_room_send
        session.client.room_redact = fake_room_redact
        return calls

    def test_first_toggle_sends_an_annotation_and_shows_at_once(self, session):
        calls = self.wire(session)
        ok, event_id, added = asyncio.run(
            session.toggle_reaction("!a:hs", "$msg", "👍")
        )
        assert (ok, added, event_id) == (True, True, "$sent1")
        room_id, message_type, content = calls["sent"][0]
        assert message_type == "m.reaction"
        assert content["m.relates_to"] == {
            "rel_type": "m.annotation",
            "event_id": "$msg",
            "key": "👍",
        }
        # Noted locally right away: the badge and the my-reaction check must
        # not wait for the sync echo.
        assert session.reaction_summary("!a:hs", "$msg") == [("👍", 1)]
        assert session.my_reaction("!a:hs", "$msg", "👍") == "$sent1"
        assert session.last_event_id["!a:hs"] == "$sent1"

    def test_second_toggle_redacts_and_subtracts(self, session):
        calls = self.wire(session)
        asyncio.run(session.toggle_reaction("!a:hs", "$msg", "👍"))
        ok, event_id, added = asyncio.run(
            session.toggle_reaction("!a:hs", "$msg", "👍")
        )
        assert (ok, added) == (True, False)
        assert calls["redacted"] == [("!a:hs", "$sent1")]
        assert session.reaction_summary("!a:hs", "$msg") == []
        assert session.my_reaction("!a:hs", "$msg", "👍") is None

    def test_variation_selector_does_not_split_the_toggle(self, session):
        # Sending "👍️" (with the invisible variation selector) and toggling
        # with the bare "👍" must land in the same bucket and remove it.
        calls = self.wire(session)
        asyncio.run(session.toggle_reaction("!a:hs", "$msg", "👍️"))
        ok, _event_id, added = asyncio.run(
            session.toggle_reaction("!a:hs", "$msg", "👍")
        )
        assert (ok, added) == (True, False)
        assert len(calls["sent"]) == 1 and len(calls["redacted"]) == 1
        assert session.reaction_summary("!a:hs", "$msg") == []

    def test_someone_elses_reaction_is_not_ours_to_remove(self, session):
        calls = self.wire(session)
        session._note_reaction("!a:hs", "$their", ALICE, "$msg", "👍")
        ok, _event_id, added = asyncio.run(
            session.toggle_reaction("!a:hs", "$msg", "👍")
        )
        # Alice's vote stands; ours is added next to it, nothing redacted.
        assert (ok, added) == (True, True)
        assert calls["redacted"] == []
        assert session.reaction_summary("!a:hs", "$msg") == [("👍", 2)]


class TestTimelineCachePersistence:
    """The encrypted on-disk timeline cache: what a restart gets back."""

    def seed(self, session):
        session.timelines["!a:hs"].extend(
            [
                Message(
                    sender=ALICE,
                    sender_name="Alice",
                    body="hello",
                    ts=1000,
                    event_id="$1",
                ),
                Message(
                    sender=ME,
                    sender_name="Me",
                    body="a picture",
                    ts=2000,
                    event_id="$2",
                    media_url="mxc://hs/xyz",
                    media_name="pic.png",
                    media_crypt={"key": "k", "iv": "i", "sha256": "h"},
                ),
            ]
        )
        session.reactions["!a:hs"] = {"$1": {"👍": {ALICE, BOB}}}
        session._reaction_events["$r1"] = ("!a:hs", "$1", "👍", ALICE)
        session.last_event_id["!a:hs"] = "$2"
        session.client.next_batch = "tok"

    def restored(self, cfg, resume=True, token="tok"):
        fresh = MatrixSession(cfg)
        fresh.client.loaded_sync_token = token
        fresh._restore_timelines(resume)
        return fresh

    def test_roundtrip_across_sessions(self, cfg, session):
        self.seed(session)
        session._save_timelines()
        fresh = self.restored(cfg)
        assert list(fresh.timelines["!a:hs"]) == list(session.timelines["!a:hs"])
        assert fresh.reactions == {"!a:hs": {"$1": {"👍": {ALICE, BOB}}}}
        assert fresh._reaction_events["$r1"] == ("!a:hs", "$1", "👍", ALICE)
        assert fresh.last_event_id["!a:hs"] == "$2"
        # Token matched: the cache is gapless, rooms may serve without a fetch.
        assert fresh.gap_gen == {}

    def test_pending_local_echoes_are_not_persisted(self, cfg, session):
        self.seed(session)
        session.timelines["!a:hs"].append(
            Message(sender=ME, sender_name="Me", body="unsent", ts=3000, pending=True)
        )
        session._save_timelines()
        fresh = self.restored(cfg)
        assert [m.event_id for m in fresh.timelines["!a:hs"]] == ["$1", "$2"]

    def test_token_mismatch_marks_every_seeded_room_gapped(self, cfg, session):
        self.seed(session)
        session._save_timelines()
        fresh = self.restored(cfg, token="newer-tok")
        # Content is still seeded (decrypted bodies survive the next merge)...
        assert len(fresh.timelines["!a:hs"]) == 2
        # ...but the first open must refetch: events may hide in the gap.
        assert fresh.gap_gen == {"!a:hs": 1}

    def test_non_resume_launch_marks_rooms_gapped(self, cfg, session):
        self.seed(session)
        session._save_timelines()
        fresh = self.restored(cfg, resume=False)
        assert fresh.gap_gen == {"!a:hs": 1}

    def test_limited_sync_gap_persists_across_a_matching_token_relaunch(
        self, cfg, session
    ):
        # A limited sync punched a hole in a quiet room; the cache is then saved
        # aligned to the new token. Without the persisted gap, the next launch
        # (token matching) serves the holed cache with zero fetches. The gap
        # must re-force a refetch regardless of the token match.
        session.timelines["!a:hs"].append(
            Message(sender=ALICE, sender_name="Alice", body="old", ts=1, event_id="$a1")
        )
        # A second room whose sync is NOT limited: it must not be gap-flagged.
        session.timelines["!b:hs"].append(
            Message(sender=ALICE, sender_name="Alice", body="clean", ts=1, event_id="$b1")
        )
        session.client.next_batch = "tok"
        resp = SimpleNamespace(
            rooms=SimpleNamespace(
                join={
                    "!a:hs": SimpleNamespace(
                        timeline=SimpleNamespace(
                            limited=True,
                            events=[SimpleNamespace(server_timestamp=50, event_id="$a2")],
                        )
                    ),
                    "!b:hs": SimpleNamespace(
                        timeline=SimpleNamespace(
                            limited=False,
                            events=[SimpleNamespace(server_timestamp=50, event_id="$b2")],
                        )
                    ),
                },
                leave={},
            )
        )
        session._record_room_timestamps(resp)
        assert "!a:hs" in session._gapped_rooms
        assert "!b:hs" not in session._gapped_rooms
        session._save_timelines(force=True)
        assert cfg.load_timeline_cache()["gapped"] == ["!a:hs"]

        # Relaunch at the MATCHING token: the token-mismatch gap bump does not
        # fire, so the persisted gap must bump the flagged room itself.
        fresh = self.restored(cfg, token="tok")
        assert fresh.gap_gen.get("!a:hs", 0) > 0      # will refetch, not serve
        assert "!a:hs" in fresh.archive_stale
        assert "!a:hs" in fresh._gapped_rooms
        assert fresh.gap_gen.get("!b:hs", 0) == 0     # non-limited room untouched
        assert "!b:hs" not in fresh._gapped_rooms

        # A successful load_history covers the gap: the room drops out of the
        # set and off disk on the next save.
        async def fake_room_messages(*args, **kwargs):
            return SimpleNamespace(chunk=[text_event("$a2", ALICE, 50, "filled")])

        fresh.client.room_messages = fake_room_messages
        asyncio.run(fresh.load_history("!a:hs", limit=10))
        assert "!a:hs" not in fresh._gapped_rooms
        fresh._save_timelines(force=True)
        assert cfg.load_timeline_cache().get("gapped") == []

    def test_load_historys_own_save_persists_the_cleared_gap(self, cfg, session):
        # The save load_history kicks off must capture the gap AFTER it is
        # cleared, not before: snapshotting first re-bumped the covered room
        # for one extra launch. No explicit save follows here; the debounced
        # threaded save inside load_history is the only writer.
        session.timelines["!a:hs"].append(
            Message(sender=ALICE, sender_name="Alice", body="old", ts=1, event_id="$a1")
        )
        session.client.next_batch = "tok"
        resp = SimpleNamespace(
            rooms=SimpleNamespace(
                join={
                    "!a:hs": SimpleNamespace(
                        timeline=SimpleNamespace(
                            limited=True,
                            events=[SimpleNamespace(server_timestamp=50, event_id="$a2")],
                        )
                    ),
                },
                leave={},
            )
        )
        session._record_room_timestamps(resp)
        session._save_timelines(force=True)
        assert cfg.load_timeline_cache()["gapped"] == ["!a:hs"]

        fresh = self.restored(cfg, token="tok")
        assert "!a:hs" in fresh._gapped_rooms
        assert fresh.gap_gen.get("!a:hs", 0) > 0

        async def fake_room_messages(*args, **kwargs):
            return SimpleNamespace(chunk=[text_event("$a2", ALICE, 50, "filled")])

        fresh.client.room_messages = fake_room_messages
        fresh._cache_saved_at = 0.0  # make sure the debounce lets the save run

        async def main():
            await fresh.load_history("!a:hs", limit=10)
            # Let the threaded save started inside load_history finish.
            if fresh._cache_save_task is not None:
                await fresh._cache_save_task

        asyncio.run(main())
        assert "!a:hs" not in fresh._gapped_rooms
        # The in-load_history save persisted the cleared set, no explicit save.
        assert cfg.load_timeline_cache().get("gapped") == []
        # So a relaunch at the matching token does NOT re-bump the room.
        relaunched = self.restored(cfg, token="tok")
        assert "!a:hs" not in relaunched._gapped_rooms
        assert relaunched.gap_gen.get("!a:hs", 0) == 0

    def test_a_session_that_never_restored_writes_nothing(self, cfg, session, monkeypatch):
        # --check, --verify and --export-keys connect without a dashboard, so
        # their timelines are empty by definition. Saving that would rewrite
        # the file as empty and lose every room's window, reactions and
        # archive bookkeeping.
        self.seed(session)
        session._save_timelines()
        before = cfg.load_timeline_cache()

        headless = MatrixSession(cfg)
        headless._cache_loaded = False
        headless.client.next_batch = "much-newer-tok"
        headless._cache_dirty = True

        async def fake_close():
            return None

        monkeypatch.setattr(headless.client, "close", fake_close)
        asyncio.run(headless.close())
        assert cfg.load_timeline_cache() == before

    def test_cache_of_another_account_is_ignored(self, cfg, session):
        cfg.save_timeline_cache(
            {
                "user_id": "@other:example.org",
                "next_batch": "tok",
                "timelines": {"!a:hs": [{"sender": ALICE, "sender_name": "Alice", "body": "x", "ts": 1}]},
            }
        )
        fresh = self.restored(cfg)
        assert not fresh.timelines

    def test_unknown_message_fields_are_dropped_not_fatal(self, cfg, session):
        cfg.save_timeline_cache(
            {
                "user_id": ME,
                "next_batch": "tok",
                "timelines": {
                    "!a:hs": [
                        {
                            "sender": ALICE,
                            "sender_name": "Alice",
                            "body": "old cache",
                            "ts": 1,
                            "field_from_the_future": True,
                        }
                    ]
                },
            }
        )
        fresh = self.restored(cfg)
        assert [m.body for m in fresh.timelines["!a:hs"]] == ["old cache"]

    def test_pre_flag_cache_rows_migrate_the_undecryptable_field(self, cfg, session):
        # Rows written before the undecryptable field existed carry no such
        # key. Only a row with the EXACT generated placeholder shape (and not
        # redacted) migrates to True (still healable): the no-key body, or a
        # "could not decrypt (...)" body. A redacted row (body="") migrates to
        # False and stays protected; a real "[encrypted"-prefixed message
        # migrates to False too, so a later redaction refetch cannot destroy it.
        # A row saved AFTER the field exists keeps its explicit False.
        cfg.save_timeline_cache({
            "user_id": ME,
            "next_batch": "tok",
            "timelines": {"!a:hs": [
                {"sender": ALICE, "sender_name": "Alice",
                 "body": "[encrypted: no key for this message]", "ts": 1,
                 "event_id": "$nokey"},
                {"sender": ALICE, "sender_name": "Alice",
                 "body": "[encrypted: could not decrypt (bad MAC)]", "ts": 2,
                 "event_id": "$baddec"},
                {"sender": ALICE, "sender_name": "Alice", "body": "", "ts": 3,
                 "event_id": "$gone", "redacted_ts": 400},
                {"sender": ALICE, "sender_name": "Alice",
                 "body": "[encrypted] the launch code is 1234", "ts": 4,
                 "event_id": "$real"},
                {"sender": ALICE, "sender_name": "Alice",
                 "body": "[encrypted] saved", "ts": 5, "event_id": "$saved",
                 "undecryptable": False},
            ]},
        })
        fresh = self.restored(cfg)
        rows = {m.event_id: m for m in fresh.timelines["!a:hs"]}
        assert rows["$nokey"].undecryptable is True
        assert rows["$baddec"].undecryptable is True
        assert rows["$gone"].undecryptable is False
        assert rows["$real"].undecryptable is False
        assert rows["$saved"].undecryptable is False

    def test_legacy_encrypted_prefixed_row_survives_a_redaction_refetch(
        self, cfg, session
    ):
        # End-to-end for the migration guard: a legacy row (no "undecryptable"
        # key) whose REAL text merely starts with "[encrypted" migrates to
        # False, so a later redaction-tombstone refetch keeps its text and only
        # marks the deletion. A genuine legacy placeholder alongside it migrates
        # to True and is healed by the readable server copy.
        cfg.save_timeline_cache({
            "user_id": ME,
            "next_batch": "tok",
            "timelines": {"!a:hs": [
                {"sender": ALICE, "sender_name": "Alice",
                 "body": "[encrypted] the launch code is 1234", "ts": 100,
                 "event_id": "$real"},
                {"sender": ALICE, "sender_name": "Alice",
                 "body": "[encrypted: no key for this message]", "ts": 200,
                 "event_id": "$ph"},
            ]},
        })
        fresh = self.restored(cfg, token="tok")
        pre = {m.event_id: m for m in fresh.timelines["!a:hs"]}
        assert pre["$real"].undecryptable is False  # migrated correctly
        assert pre["$ph"].undecryptable is True

        redacted = {
            "type": "m.room.message", "event_id": "$real", "sender": ALICE,
            "origin_server_ts": 100, "content": {},
            "unsigned": {"redacted_because": {
                "type": "m.room.redaction", "event_id": "$r", "sender": ALICE,
                "origin_server_ts": 400, "redacts": "$real", "content": {},
            }},
        }

        async def fake_room_messages(*args, **kwargs):
            return SimpleNamespace(chunk=[
                Event.parse_event(redacted),
                text_event("$ph", ALICE, 200, "now readable"),
            ])

        fresh.client.room_messages = fake_room_messages
        msgs = asyncio.run(fresh.load_history("!a:hs", limit=10))
        rows = {m.event_id: m for m in msgs}
        # Real "[encrypted"-prefixed text kept, deletion only marked.
        assert rows["$real"].body == "[encrypted] the launch code is 1234"
        assert rows["$real"].redacted_ts == 400
        # Genuine placeholder healed by the readable copy.
        assert rows["$ph"].body == "now readable"

    def test_import_keys_flags_placeholders_without_pruning_them(
        self, cfg, session, monkeypatch
    ):
        # The in-app import (after a sync, cache already loaded): it DELETES
        # nothing. The no-key placeholders stay, the redacted and edit rows
        # stay, and the room is flagged for a refetch in memory and on disk.
        session.timelines["!a:hs"].extend(
            [
                Message(
                    sender=ALICE, sender_name="Alice", body="kept", ts=1,
                    event_id="$live",
                ),
                Message(
                    sender=ALICE, sender_name="Alice", body="", ts=2,
                    event_id="$gone", redacted_ts=500,
                ),
                Message(
                    sender=ALICE, sender_name="Alice", body="v2", ts=3,
                    event_id="$edit", replaces="$live",
                ),
                Message(
                    sender=ALICE, sender_name="Alice",
                    body="[encrypted: no key for this message]", ts=4,
                    event_id="$nokey", undecryptable=True,
                ),
            ]
        )
        session.archives["!a:hs"] = {
            "$agone": Message(
                sender=ALICE, sender_name="Alice", body="", ts=5,
                event_id="$agone", redacted_ts=600,
            ),
            "$anokey": Message(
                sender=ALICE, sender_name="Alice",
                body="[encrypted: no key for this message]", ts=6,
                event_id="$anokey", undecryptable=True,
            ),
        }
        session.client.next_batch = "tok"
        session.archive_tokens["!a:hs"] = "deep"
        session.archive_done.add("!a:hs")
        session.history_loaded.add("!a:hs")
        session._save_timelines(force=True)
        assert cfg._timeline_cache_path.exists()

        async def fake_import(infile, passphrase):
            return None

        monkeypatch.setattr(session.client, "import_keys", fake_import)
        asyncio.run(session.import_keys("keys.txt", "pass"))

        # Nothing pruned: both placeholders survive, as do the redacted and
        # edit rows that live only in this cache.
        assert [m.event_id for m in session.timelines["!a:hs"]] == [
            "$live", "$gone", "$edit", "$nokey",
        ]
        arch = session.archives["!a:hs"]
        assert "$anokey" in arch
        assert {"$agone", "$gone", "$edit"} <= set(arch)
        # The live-window room is flagged for a refetch and gap-bumped; the
        # archive placeholder stales it and clears the done/token/history
        # bookkeeping that would otherwise stop a deep re-walk.
        assert "!a:hs" in session._refetch_rooms
        assert "!a:hs" in session.archive_stale
        assert "!a:hs" not in session.archive_done
        assert "!a:hs" not in session.archive_tokens
        assert "!a:hs" not in session.history_loaded
        assert session.gap_gen.get("!a:hs", 0) > 0
        # The flag reached disk, and the cache files are preserved.
        assert cfg.load_timeline_cache()["refetch"] == ["!a:hs"]
        assert cfg._timeline_cache_path.exists()

    def test_import_keys_on_the_unsynced_cli_path_persists_the_flag(
        self, cfg, session, monkeypatch
    ):
        # The real --import-keys path (_run_import_keys) connects and imports
        # but never syncs, so the cache starts UNLOADED and the in-memory
        # timelines are empty. import_keys must load the on-disk cache first,
        # flag the placeholder rooms and persist, without removing any row.
        session.timelines["!a:hs"].extend([
            Message(sender=ALICE, sender_name="Alice", body="kept", ts=1, event_id="$live"),
            Message(sender=ALICE, sender_name="Alice", body="", ts=2, event_id="$gone", redacted_ts=500),
            Message(sender=ALICE, sender_name="Alice", body="v2", ts=3, event_id="$edit", replaces="$live"),
            Message(sender=ALICE, sender_name="Alice", body="[encrypted: no key for this message]", ts=4, event_id="$nokey", undecryptable=True),
        ])
        session.archives["!a:hs"] = {
            "$agone": Message(sender=ALICE, sender_name="Alice", body="", ts=5, event_id="$agone", redacted_ts=600),
            "$anokey": Message(sender=ALICE, sender_name="Alice", body="[encrypted: no key for this message]", ts=6, event_id="$anokey", undecryptable=True),
        }
        session.client.next_batch = "tok"
        session.archive_tokens["!a:hs"] = "deep"
        session.archive_done.add("!a:hs")
        session._save_timelines(force=True)
        assert cfg._timeline_cache_path.exists()

        # A fresh session that has NOT synced: cache on disk, nothing in memory.
        fresh = MatrixSession(cfg)
        assert fresh._cache_loaded is False and not fresh.timelines

        async def fake_import(infile, passphrase):
            return None

        monkeypatch.setattr(fresh.client, "import_keys", fake_import)
        asyncio.run(fresh.import_keys("keys.txt", "pass"))

        # Flagged over the freshly loaded cache, with the deep-walk bookkeeping
        # cleared and nothing deleted.
        live_ids = [m.event_id for m in fresh.timelines["!a:hs"]]
        assert {"$live", "$gone", "$edit", "$nokey"} <= set(live_ids)
        assert "!a:hs" in fresh._refetch_rooms
        assert "!a:hs" in fresh.archive_stale
        assert "!a:hs" not in fresh.archive_done
        assert "!a:hs" not in fresh.archive_tokens
        assert fresh.gap_gen.get("!a:hs", 0) > 0

        # The flag and every row landed on disk: a reload keeps the placeholders
        # and the redacted + edit rows, with the refetch flag intact.
        reloaded = MatrixSession(cfg)
        reloaded.client.loaded_sync_token = "tok"
        reloaded._restore_timelines(resume=True)
        rlive = [m.event_id for m in reloaded.timelines["!a:hs"]]
        assert {"$live", "$gone", "$edit", "$nokey"} <= set(rlive)
        arch = reloaded.archives.get("!a:hs", {})
        assert "$anokey" in arch
        assert {"$agone", "$gone", "$edit"} <= set(arch)  # redacted + edit survive

    def test_import_keys_refetch_flag_refetches_on_a_matching_token_relaunch(
        self, cfg, session, monkeypatch
    ):
        # The regression: import_keys saves the cache at exactly nio's loaded
        # token, so the token-mismatch gap bump never fires on relaunch. Without
        # the persisted refetch flag, load_history would serve the cache (now
        # holding undecryptable placeholders) with zero network calls and the
        # messages would stay unreadable. The flag must re-force a refetch.
        session.timelines["!a:hs"].extend([
            Message(sender=ALICE, sender_name="Alice", body="hi", ts=1, event_id="$ok"),
            Message(sender=ALICE, sender_name="Alice", body="[encrypted: no key for this message]", ts=2, event_id="$nokey", undecryptable=True),
        ])
        # A second room with no placeholder at all: it must NOT be flagged.
        session.timelines["!b:hs"].append(
            Message(sender=ALICE, sender_name="Alice", body="clean", ts=1, event_id="$b1")
        )
        session.client.next_batch = "tok"

        async def fake_import(infile, passphrase):
            return None

        monkeypatch.setattr(session.client, "import_keys", fake_import)
        asyncio.run(session.import_keys("keys.txt", "pass"))
        # Persisted at the same token the relaunch will resume from.
        assert cfg.load_timeline_cache()["next_batch"] == "tok"
        assert cfg.load_timeline_cache()["refetch"] == ["!a:hs"]

        # Relaunch: the sync token MATCHES the cache, so the mismatch path does
        # not gap-bump. The refetch flag must gap-bump the flagged room anyway.
        fresh = self.restored(cfg, token="tok")
        assert fresh.gap_gen.get("!a:hs", 0) > 0        # will refetch, not serve
        assert "!a:hs" in fresh.archive_stale
        assert "!a:hs" in fresh._refetch_rooms
        assert fresh.gap_gen.get("!b:hs", 0) == 0       # clean room untouched
        assert "!b:hs" not in fresh._refetch_rooms

        # A refetch/merge delivers the readable copy: the placeholder is gone,
        # no holes, and the room drops out of the flag on the next save.
        timeline = fresh.timelines["!a:hs"]
        healed = [
            replace(m, body="plain text", undecryptable=False)
            if m.event_id == "$nokey" else m
            for m in timeline
        ]
        timeline.clear()
        timeline.extend(healed)
        assert all(not m.body.startswith("[encrypted") for m in fresh.timelines["!a:hs"])
        fresh._save_timelines(force=True)
        assert "!a:hs" not in fresh._refetch_rooms
        assert cfg.load_timeline_cache().get("refetch") == []

    def test_reset_store_preserves_the_separately_keyed_message_cache(
        self, cfg, session
    ):
        # The crypto store and the message cache use different keys, so a
        # pickle-key failure (the only reason _reset_store runs) leaves the
        # cache readable. It must survive: redacted and edit rows live only
        # there and cannot be refetched.
        (cfg.store_path / "matrixcli.db").write_bytes(b"crypto-store")
        cfg._timeline_cache_path.write_bytes(b"timelines")
        cfg._archive_dir.mkdir(mode=0o700, exist_ok=True)
        (cfg._archive_dir / "room.cache").write_bytes(b"archive")
        session._reset_store()
        assert not (cfg.store_path / "matrixcli.db").exists()  # crypto store wiped
        assert cfg._timeline_cache_path.exists()
        assert (cfg._archive_dir / "room.cache").exists()

    def test_close_rewrites_a_moved_sync_token(self, cfg, session, monkeypatch):
        self.seed(session)
        session.archives["!a:hs"] = {
            "$1": Message(
                sender=ALICE, sender_name="Alice", body="hello", ts=1000, event_id="$1"
            )
        }
        session.archive_done.add("!a:hs")
        session._save_timelines()
        # An empty sync advances nio's token without dirtying anything.
        session.client.next_batch = "later"
        session._cache_dirty = False
        session._archive_dirty.clear()

        async def fake_close():
            return None

        monkeypatch.setattr(session.client, "close", fake_close)
        asyncio.run(session.close())
        assert cfg.load_timeline_cache()["next_batch"] == "later"
        # So the next launch reads the cache as aligned: no gap bumps, and no
        # archive marked stale, which is what puts every room back in the
        # full-sync queue.
        fresh = self.restored(cfg, token="later")
        assert fresh.archives["!a:hs"]
        assert not fresh.archive_stale
        assert fresh.gap_gen == {}

    def test_close_leaves_a_matching_token_alone(self, cfg, session, monkeypatch):
        self.seed(session)
        session._save_timelines()
        session._cache_dirty = False
        session._archive_dirty.clear()
        written = []
        monkeypatch.setattr(
            cfg, "save_timeline_cache", lambda payload: written.append(payload)
        )

        async def fake_close():
            return None

        monkeypatch.setattr(session.client, "close", fake_close)
        asyncio.run(session.close())
        assert written == []

    def test_close_flushes_a_dirty_cache(self, cfg, session, monkeypatch):
        self.seed(session)
        session._cache_dirty = True

        async def fake_close():
            return None

        monkeypatch.setattr(session.client, "close", fake_close)
        asyncio.run(session.close())
        assert cfg.load_timeline_cache()["last_event_id"] == {"!a:hs": "$2"}


class TestBackfillArchive:
    """The background full-history download and the archive it fills."""

    def msg(self, event_id, ts, body="m"):
        return Message(
            sender=ALICE, sender_name="Alice", body=body, ts=ts, event_id=event_id
        )

    def wire_pages(self, session, fake_room, pages):
        """Serve /messages responses from a fixed list of (events, end)."""
        session.client.rooms["!a:hs"] = fake_room("!a:hs")
        calls = []

        async def fake_room_messages(room_id, start, direction, limit):
            calls.append(start)
            events, end = pages[len(calls) - 1]
            return SimpleNamespace(chunk=list(events), end=end)

        session.client.room_messages = fake_room_messages
        return calls

    def test_full_download_reaches_beginning(self, session, fake_room):
        self.wire_pages(
            session,
            fake_room,
            [
                ([text_event("$3", ALICE, 3000, "c"), text_event("$2", ALICE, 2000, "b")], "t1"),
                ([text_event("$1", ALICE, 1000, "a")], None),
            ],
        )
        asyncio.run(session._backfill("!a:hs"))
        assert set(session.archives["!a:hs"]) == {"$1", "$2", "$3"}
        assert "!a:hs" in session.archive_done
        assert "!a:hs" not in session.archive_stale
        assert session._cache_dirty

    def test_backfill_replaces_an_undecryptable_placeholder_with_a_refetch(
        self, session, fake_room
    ):
        # A preserved no-key placeholder (import_keys keeps it because it is
        # redacted) sits in the archive; after the keys arrive a refetch
        # decrypts it. The readable copy must replace the placeholder and carry
        # over the redaction the server copy no longer has.
        session.archives["!a:hs"] = {
            "$1": Message(
                sender=ALICE, sender_name="Alice",
                body="[encrypted: no key for this message]", ts=1000,
                event_id="$1", redacted_ts=1500, undecryptable=True,
            ),
        }
        self.wire_pages(
            session, fake_room,
            [([text_event("$1", ALICE, 1000, "secret")], None)],
        )
        asyncio.run(session._backfill("!a:hs"))
        row = session.archives["!a:hs"]["$1"]
        assert row.body == "secret"       # readable copy won
        assert row.redacted_ts == 1500    # redaction carried over
        # And the replacement was rewritten to the on-disk archive.
        disk = {
            m["event_id"]: m
            for p in session.cfg.load_room_archives()
            for m in p["messages"]
        }
        assert disk["$1"]["body"] == "secret"
        assert disk["$1"]["redacted_ts"] == 1500

    def test_backfill_heal_keeps_real_encrypted_prefixed_text(self, session, fake_room):
        # A REAL message whose text starts with "[encrypted" (undecryptable
        # False) sits in the archive; a refetch returns it as a deletion
        # tombstone (body=""). The heal branch must NOT clobber the real text.
        session.archives["!a:hs"] = {
            "$1": Message(
                sender=ALICE, sender_name="Alice",
                body="[encrypted] secret text", ts=1000, event_id="$1",
            ),
        }
        redacted = {
            "type": "m.room.message", "event_id": "$1", "sender": ALICE,
            "origin_server_ts": 1000, "content": {},
            "unsigned": {"redacted_because": {
                "type": "m.room.redaction", "event_id": "$r", "sender": ALICE,
                "origin_server_ts": 1500, "redacts": "$1", "content": {},
            }},
        }
        self.wire_pages(session, fake_room, [([Event.parse_event(redacted)], None)])
        asyncio.run(session._backfill("!a:hs"))
        assert session.archives["!a:hs"]["$1"].body == "[encrypted] secret text"

    def test_resumes_from_persisted_token(self, session, fake_room):
        session.archives["!a:hs"] = {"$9": self.msg("$9", 9000)}
        session.archive_tokens["!a:hs"] = "deep"
        calls = self.wire_pages(
            session, fake_room, [([text_event("$1", ALICE, 1000, "a")], None)]
        )
        asyncio.run(session._backfill("!a:hs"))
        assert calls == ["deep"]
        assert set(session.archives["!a:hs"]) == {"$1", "$9"}

    def test_recover_walk_stops_at_archived_territory(self, session, fake_room):
        session.archives["!a:hs"] = {
            "$1": self.msg("$1", 1000),
            "$2": self.msg("$2", 2000),
        }
        session.archive_done.add("!a:hs")
        session.archive_stale.add("!a:hs")
        calls = self.wire_pages(
            session,
            fake_room,
            [
                ([text_event("$5", ALICE, 5000, "e"), text_event("$4", ALICE, 4000, "d")], "t1"),
                ([text_event("$2", ALICE, 2000, "b"), text_event("$1", ALICE, 1000, "a")], "t2"),
                ([], None),  # must never be reached
            ],
        )
        asyncio.run(session._backfill("!a:hs"))
        # The hole ($4, $5) is filled; the walk stopped at known territory
        # instead of re-fetching the whole room.
        assert len(calls) == 2
        assert set(session.archives["!a:hs"]) == {"$1", "$2", "$4", "$5"}
        assert "!a:hs" in session.archive_done
        assert "!a:hs" not in session.archive_stale

    def test_recover_walk_descends_past_the_folded_post_gap_window(self, session, fake_room):
        # A done archive contiguous up to ts 2000, then a gappy sync added
        # post-gap events ($8, $9) that folded into the archive ABOVE a real
        # hole ($4, $5). Without the gap floor the recover walk stops at the
        # first all-known (folded) head chunk and the hole below stays forever.
        session.archives["!a:hs"] = {
            "$1": self.msg("$1", 1000),
            "$2": self.msg("$2", 2000),
            "$8": self.msg("$8", 8000),
            "$9": self.msg("$9", 9000),
        }
        session.archive_done.add("!a:hs")
        session.archive_stale.add("!a:hs")
        session.gap_floor["!a:hs"] = 2000  # the old contiguous head
        calls = self.wire_pages(
            session,
            fake_room,
            [
                ([text_event("$9", ALICE, 9000, "i"), text_event("$8", ALICE, 8000, "h")], "t1"),
                ([text_event("$5", ALICE, 5000, "e"), text_event("$4", ALICE, 4000, "d")], "t2"),
                ([text_event("$2", ALICE, 2000, "b"), text_event("$1", ALICE, 1000, "a")], "t3"),
                ([], None),  # must never be reached
            ],
        )
        asyncio.run(session._backfill("!a:hs"))
        # Crossed the folded post-gap chunk, filled the hole, stopped at the
        # old contiguous head (ts <= floor) instead of re-walking the room.
        assert len(calls) == 3
        assert set(session.archives["!a:hs"]) == {"$1", "$2", "$4", "$5", "$8", "$9"}
        assert "!a:hs" in session.archive_done
        assert "!a:hs" not in session.archive_stale
        # Floor cleared once re-covered, so a later walk cannot re-descend.
        assert "!a:hs" not in session.gap_floor

    def test_repeating_token_recover_walk_terminates(self, session, fake_room):
        # A broken/hostile server keeps returning the SAME end token with an
        # all-known chunk above the floor: the recover-descend would spin forever
        # holding the gate. The exhaustion guard (end == start) must stop it.
        session.archives["!a:hs"] = {
            "$8": self.msg("$8", 8000),
            "$9": self.msg("$9", 9000),
        }
        session.archive_done.add("!a:hs")
        session.archive_stale.add("!a:hs")
        session.gap_floor["!a:hs"] = 2000  # chunk stays above this floor
        session.client.rooms["!a:hs"] = fake_room("!a:hs")
        calls = []

        async def fake_room_messages(room_id, start, direction, limit):
            calls.append(start)
            # Always the same chunk (all known, above the floor) and token.
            return SimpleNamespace(
                chunk=[
                    text_event("$9", ALICE, 9000, "i"),
                    text_event("$8", ALICE, 8000, "h"),
                ],
                end="stuck",
            )

        session.client.room_messages = fake_room_messages
        asyncio.run(session._backfill("!a:hs"))
        # First call advances "" -> "stuck", second call sees end == start and
        # stops; the walk never exceeds a couple of pages.
        assert len(calls) <= 3
        assert "!a:hs" in session.archive_done

    def test_gap_arriving_mid_walk_leaves_the_room_stale(self, session, fake_room):
        # A new gap bumps gap_gen while the walk is running. On completion the
        # walk must NOT clear archive_stale / the floor, so the next
        # start_backfill re-walks and covers the new hole.
        session.archives["!a:hs"] = {"$1": self.msg("$1", 1000)}
        session.archive_done.add("!a:hs")
        session.archive_stale.add("!a:hs")
        session.gap_floor["!a:hs"] = 1000
        session.gap_gen["!a:hs"] = 0
        session.client.rooms["!a:hs"] = fake_room("!a:hs")
        calls = []

        async def fake_room_messages(room_id, start, direction, limit):
            calls.append(start)
            # A fresh gappy sync lands mid-walk, bumping the generation.
            session.gap_gen[room_id] = session.gap_gen.get(room_id, 0) + 1
            return SimpleNamespace(
                chunk=[text_event("$1", ALICE, 1000, "a")], end=None
            )

        session.client.room_messages = fake_room_messages
        asyncio.run(session._backfill("!a:hs"))
        # Done (reached the start) but still stale, with the floor kept, so the
        # next walk re-covers the new hole instead of serving a holed archive.
        assert "!a:hs" in session.archive_done
        assert "!a:hs" in session.archive_stale
        assert session.gap_floor["!a:hs"] == 1000

    def test_no_new_gap_mid_walk_clears_stale_as_before(self, session, fake_room):
        # The mirror of the test above: with gap_gen unchanged, the walk clears
        # stale and the floor on completion exactly as it always did.
        session.archives["!a:hs"] = {"$1": self.msg("$1", 1000)}
        session.archive_done.add("!a:hs")
        session.archive_stale.add("!a:hs")
        session.gap_floor["!a:hs"] = 1000
        session.gap_gen["!a:hs"] = 0
        self.wire_pages(
            session, fake_room, [([text_event("$1", ALICE, 1000, "a")], None)]
        )
        asyncio.run(session._backfill("!a:hs"))
        assert "!a:hs" in session.archive_done
        assert "!a:hs" not in session.archive_stale
        assert "!a:hs" not in session.gap_floor

    def test_stale_partial_walk_jumps_back_to_its_depth(self, session, fake_room):
        session.archives["!a:hs"] = {
            "$1": self.msg("$1", 1000),
            "$2": self.msg("$2", 2000),
        }
        session.archive_tokens["!a:hs"] = "deep"
        session.archive_stale.add("!a:hs")  # partial: stale but not done
        calls = self.wire_pages(
            session,
            fake_room,
            [
                ([text_event("$5", ALICE, 5000, "e"), text_event("$4", ALICE, 4000, "d")], "t1"),
                ([text_event("$2", ALICE, 2000, "b"), text_event("$1", ALICE, 1000, "a")], "t2"),
                ([text_event("$0", ALICE, 500, "z")], None),
            ],
        )
        asyncio.run(session._backfill("!a:hs"))
        # The hole above is covered, then the walk resumes at the depth the
        # earlier one reached instead of re-descending $2..$1 and below.
        assert calls[1:] == ["t1", "deep"]
        assert set(session.archives["!a:hs"]) == {"$0", "$1", "$2", "$4", "$5"}
        assert "!a:hs" in session.archive_done
        assert "!a:hs" not in session.archive_stale

    def test_interrupted_hole_walk_keeps_the_deep_token(self, session, fake_room):
        session.archives["!a:hs"] = {"$1": self.msg("$1", 1000)}
        session.archive_tokens["!a:hs"] = "deep"
        session.archive_stale.add("!a:hs")
        session.client.rooms["!a:hs"] = fake_room("!a:hs")
        calls = []

        async def fake_room_messages(room_id, start, direction, limit):
            calls.append(start)
            if len(calls) == 1:
                return SimpleNamespace(
                    chunk=[text_event("$5", ALICE, 5000, "e")], end="t1"
                )
            raise aiohttp.ClientError("dropped")

        session.client.room_messages = fake_room_messages
        asyncio.run(session._backfill("!a:hs"))
        # Interrupted above the archive: the resume depth must survive, and
        # the room must stay stale so the next walk covers the hole again.
        assert session.archive_tokens["!a:hs"] == "deep"
        assert "!a:hs" in session.archive_stale

    def test_load_older_serves_archive_without_network(self, session):
        session.archives["!a:hs"] = {
            f"${i}": self.msg(f"${i}", i * 1000) for i in range(1, 6)
        }
        session.archive_done.add("!a:hs")

        async def no_network(*a, **kw):
            raise AssertionError("archive-served pagination must not fetch")

        session.client.room_messages = no_network
        session.reset_pagination("!a:hs")
        assert [m.event_id for m in asyncio.run(session.load_older("!a:hs", limit=2))] == ["$4", "$5"]
        assert [m.event_id for m in asyncio.run(session.load_older("!a:hs", limit=2))] == ["$2", "$3"]
        assert [m.event_id for m in asyncio.run(session.load_older("!a:hs", limit=2))] == ["$1"]
        assert asyncio.run(session.load_older("!a:hs", limit=2)) == []
        assert session.pagination_done["!a:hs"]

    def test_load_older_before_ts_skips_the_live_window_overlap(self, session):
        # Every save folds the live window into the archive, so the newest
        # archived rows duplicate what is already on screen. With a 200-row
        # live window fully inside the archive, the first "k" must return rows
        # genuinely older than the screen, not the already-shown overlap.
        session.archives["!a:hs"] = {
            f"${i}": self.msg(f"${i}", i) for i in range(1, 251)
        }
        session.archive_done.add("!a:hs")

        async def no_network(*a, **kw):
            raise AssertionError("archive-served pagination must not fetch")

        session.client.room_messages = no_network

        # The on-screen window is the newest 200 rows (ts 51..250). The seed is
        # strict (ts > before_ts), so the oldest shown row itself (ts 51) is the
        # only overlap re-served; the _fetch_older known-filter dedupes it.
        session.reset_pagination("!a:hs")
        batch = asyncio.run(session.load_older("!a:hs", limit=50, before_ts=51))
        assert [m.event_id for m in batch] == [f"${i}" for i in range(2, 52)]
        assert all(m.ts <= 51 for m in batch)

        # Without before_ts the first batch is the overlap already on screen.
        session.reset_pagination("!a:hs")
        known = asyncio.run(session.load_older("!a:hs", limit=50))
        assert [m.event_id for m in known] == [f"${i}" for i in range(201, 251)]

    def test_load_older_before_ts_keeps_a_same_ms_off_screen_row(self, session):
        # Two archive rows share the oldest shown row's exact millisecond: one is
        # on screen, the other ($dup) is off screen. A strict seed (ts >
        # before_ts) must still serve the off-screen one instead of counting it
        # as overlap and dropping it (the pre-fix ts >= before_ts skipped both).
        rows = {f"${i}": self.msg(f"${i}", i) for i in range(1, 6)}
        rows["$dup"] = self.msg("$dup", 3)  # same ts as $3, sorts after it
        session.archives["!a:hs"] = rows
        session.archive_done.add("!a:hs")

        async def no_network(*a, **kw):
            raise AssertionError("archive-served pagination must not fetch")

        session.client.room_messages = no_network
        session.reset_pagination("!a:hs")
        # Oldest shown row is at ts 3; $4,$5 are the rest of the live window.
        batch = asyncio.run(session.load_older("!a:hs", limit=10, before_ts=3))
        assert "$dup" in [m.event_id for m in batch]

    def test_load_older_partial_archive_continues_from_its_token(self, session, fake_room):
        session.archives["!a:hs"] = {
            "$2": self.msg("$2", 2000),
            "$3": self.msg("$3", 3000),
        }
        session.archive_tokens["!a:hs"] = "deep"
        calls = self.wire_pages(
            session, fake_room, [([text_event("$1", ALICE, 1000, "a")], "deeper")]
        )
        session.reset_pagination("!a:hs")
        served = asyncio.run(session.load_older("!a:hs", limit=5))
        assert [m.event_id for m in served] == ["$2", "$3"]
        older = asyncio.run(session.load_older("!a:hs", limit=5))
        # The wire continuation starts exactly where the download stopped.
        assert calls == ["deep"]
        assert [m.event_id for m in older] == ["$1"]

    def test_archive_roundtrips_and_mismatch_marks_stale(self, cfg, session):
        session.archives["!a:hs"] = {"$1": self.msg("$1", 1000)}
        session._archive_dirty.add("!a:hs")
        session.archive_tokens["!a:hs"] = "deep"
        session.archive_done.add("!a:hs")
        session.client.next_batch = "tok"
        session._save_timelines()
        # The archive went to its own per-room file, not the main cache.
        assert "archives" not in cfg.load_timeline_cache()
        assert cfg._room_archive_path("!a:hs").exists()

        fresh = MatrixSession(cfg)
        fresh.client.loaded_sync_token = "tok"
        fresh._restore_timelines(resume=True)
        assert set(fresh.archives["!a:hs"]) == {"$1"}
        assert fresh.archive_tokens["!a:hs"] == "deep"
        assert "!a:hs" in fresh.archive_done
        assert "!a:hs" not in fresh.archive_stale

        stale = MatrixSession(cfg)
        stale.client.loaded_sync_token = "other-tok"
        stale._restore_timelines(resume=True)
        assert "!a:hs" in stale.archive_stale

    def test_gappy_sync_marks_an_archived_room_stale(self, session):
        session.archives["!a:hs"] = {"$1": self.msg("$1", 1000)}
        resp = SimpleNamespace(
            rooms=SimpleNamespace(
                join={
                    "!a:hs": SimpleNamespace(
                        timeline=SimpleNamespace(limited=True, events=[])
                    )
                },
                leave={},
            )
        )
        session._record_room_timestamps(resp)
        assert "!a:hs" in session.archive_stale

    def test_start_backfill_is_a_noop_when_archived(self, session):
        async def main():
            session.archive_done.add("!a:hs")
            session.start_backfill("!a:hs")
            return dict(session._backfill_tasks)

        assert asyncio.run(main()) == {}

    def test_window_edits_fold_into_the_archive_on_save(self, cfg, session):
        session.archives["!a:hs"] = {"$1": self.msg("$1", 1000)}
        session.timelines["!a:hs"].append(
            replace(self.msg("$1", 1000), redacted_ts=5000, body="deleted text")
        )
        session._save_timelines()
        # The archive's disk copy inherited the redaction mark AND the text.
        saved = [
            p for p in cfg.load_room_archives() if p["room_id"] == "!a:hs"
        ][0]["messages"]
        assert saved[0]["redacted_ts"] == 5000
        assert saved[0]["body"] == "deleted text"


class TestGapFloorLifecycle:
    """Recording, persistence, and clearing of the recover-walk gap floor."""

    def msg(self, event_id, ts):
        return Message(
            sender=ALICE, sender_name="Alice", body="m", ts=ts, event_id=event_id
        )

    def gappy(self, room_id, events=()):
        """A limited sync response for one room with the given timeline events."""
        return SimpleNamespace(
            rooms=SimpleNamespace(
                join={
                    room_id: SimpleNamespace(
                        timeline=SimpleNamespace(limited=True, events=list(events))
                    )
                },
                leave={},
            )
        )

    def test_floor_recorded_on_a_gappy_sync_once_per_run(self, session):
        session.archives["!a:hs"] = {
            "$1": self.msg("$1", 1000),
            "$2": self.msg("$2", 2000),
        }
        session.archive_done.add("!a:hs")
        session._record_room_timestamps(self.gappy("!a:hs"))
        assert session.gap_floor["!a:hs"] == 2000
        # A second gap before recovery must keep the deeper floor, not raise it
        # to a newer head that has since folded in.
        session.archives["!a:hs"]["$3"] = self.msg("$3", 3000)
        session._record_room_timestamps(self.gappy("!a:hs"))
        assert session.gap_floor["!a:hs"] == 2000

    def test_floor_recorded_for_a_partial_archive(self, session):
        # Not done: a partial-then-done room needs a floor for its later recover
        # walk, so the floor must be recorded even though archive_done is absent.
        session.archives["!a:hs"] = {
            "$1": self.msg("$1", 1000),
            "$2": self.msg("$2", 2000),
        }
        assert "!a:hs" not in session.archive_done
        session._record_room_timestamps(self.gappy("!a:hs"))
        assert session.gap_floor["!a:hs"] == 2000

    def test_floor_excludes_post_gap_events_already_folded_in(self, session):
        # A debounced save folded this sync's post-gap events ($8, $9) into the
        # archive before the floor is recorded; they must not inflate it.
        session.archives["!a:hs"] = {
            "$1": self.msg("$1", 1000),
            "$2": self.msg("$2", 2000),
            "$8": self.msg("$8", 8000),
            "$9": self.msg("$9", 9000),
        }
        session.archive_done.add("!a:hs")
        events = [
            SimpleNamespace(server_timestamp=8000, event_id="$8"),
            SimpleNamespace(server_timestamp=9000, event_id="$9"),
        ]
        session._record_room_timestamps(self.gappy("!a:hs", events))
        # The true pre-gap head, not the folded-in post-gap head.
        assert session.gap_floor["!a:hs"] == 2000

    def test_gap_floor_saves_and_restores(self, cfg, session):
        session.archives["!a:hs"] = {"$1": self.msg("$1", 1000)}
        session._archive_dirty.add("!a:hs")
        session.archive_done.add("!a:hs")
        session.gap_floor["!a:hs"] = 1500
        session.client.next_batch = "tok"
        session._save_timelines()
        assert cfg.load_timeline_cache()["gap_floor"] == {"!a:hs": 1500}

        fresh = MatrixSession(cfg)
        fresh.client.loaded_sync_token = "tok"  # matching: no mismatch floor
        fresh._restore_timelines(resume=True)
        assert fresh.gap_floor["!a:hs"] == 1500

    def test_token_mismatch_restore_floors_a_done_archive(self, cfg, session):
        # A crash hole (token mismatch) with no saved floor still needs one for
        # a later recover walk; the archive max at restore is a valid pre-gap
        # floor since no post-gap events have folded in yet.
        session.archives["!a:hs"] = {
            "$1": self.msg("$1", 1000),
            "$2": self.msg("$2", 2000),
        }
        session._archive_dirty.add("!a:hs")
        session.archive_done.add("!a:hs")
        session.client.next_batch = "tok"
        session._save_timelines()
        assert cfg.load_timeline_cache()["gap_floor"] == {}

        stale = MatrixSession(cfg)
        stale.client.loaded_sync_token = "other-tok"
        stale._restore_timelines(resume=True)
        assert "!a:hs" in stale.archive_stale
        assert stale.gap_floor["!a:hs"] == 2000

    def test_token_mismatch_restore_keeps_a_saved_floor(self, cfg, session):
        # A floor the cache already carried over wins over the restore-time max.
        session.archives["!a:hs"] = {
            "$1": self.msg("$1", 1000),
            "$2": self.msg("$2", 2000),
        }
        session._archive_dirty.add("!a:hs")
        session.archive_done.add("!a:hs")
        session.gap_floor["!a:hs"] = 1000
        session.client.next_batch = "tok"
        session._save_timelines()

        stale = MatrixSession(cfg)
        stale.client.loaded_sync_token = "other-tok"
        stale._restore_timelines(resume=True)
        assert stale.gap_floor["!a:hs"] == 1000

    def test_token_mismatch_restore_skips_a_partial_archive(self, cfg, session):
        # Only done archives are floored at restore; a partial one is re-walked
        # from its depth token and needs no floor.
        session.archives["!a:hs"] = {"$1": self.msg("$1", 1000)}
        session._archive_dirty.add("!a:hs")
        session.archive_tokens["!a:hs"] = "deep"
        session.client.next_batch = "tok"
        session._save_timelines()

        stale = MatrixSession(cfg)
        stale.client.loaded_sync_token = "other-tok"
        stale._restore_timelines(resume=True)
        assert "!a:hs" in stale.archive_stale
        assert "!a:hs" not in stale.gap_floor

    def test_room_left_clears_the_floor(self, session, fake_room):
        session.client.rooms["!gone:hs"] = fake_room("!gone:hs")
        session.archives["!gone:hs"] = {"$1": self.msg("$1", 1000)}
        session.gap_floor["!gone:hs"] = 1000
        resp = SimpleNamespace(
            rooms=SimpleNamespace(join={}, leave={"!gone:hs": SimpleNamespace()})
        )
        session._record_room_timestamps(resp)
        assert "!gone:hs" not in session.gap_floor

    def test_non_recover_walk_leaves_no_stale_floor(self, session, fake_room):
        # import_keys / _on_room_key stale a room AND discard archive_done so the
        # next walk re-downloads from the head (non-recover). A leftover floor
        # must not steer that walk, so _backfill drops it at the start.
        session.archives["!a:hs"] = {"$1": self.msg("$1", 1000)}
        session.archive_stale.add("!a:hs")  # staled, but done was discarded
        session.gap_floor["!a:hs"] = 1000
        session.client.rooms["!a:hs"] = fake_room("!a:hs")

        async def fake_room_messages(room_id, start, direction, limit):
            return SimpleNamespace(
                chunk=[text_event("$1", ALICE, 1000, "a")], end=None
            )

        session.client.room_messages = fake_room_messages
        asyncio.run(session._backfill("!a:hs"))
        assert "!a:hs" not in session.gap_floor
        assert "!a:hs" in session.archive_done


class TestCachePolicy:
    """The global and per-space switches governing what may touch disk."""

    def msg(self, event_id, ts):
        return Message(
            sender=ALICE, sender_name="Alice", body="m", ts=ts, event_id=event_id
        )

    def test_global_off_disallows_everything(self, session):
        session.cfg.cache_messages = False
        assert not session.cache_allowed("!a:hs")

    def test_space_opt_out_covers_its_rooms_and_itself(self, session):
        session.space_children["!s:hs"] = {"!a:hs", "!b:hs"}
        session.state["cache_spaces"] = {"!s:hs": False}
        assert not session.cache_allowed("!a:hs")
        assert not session.cache_allowed("!s:hs")
        assert session.cache_allowed("!elsewhere:hs")

    def test_any_opted_out_space_wins_for_multi_space_rooms(self, session):
        session.space_children["!on:hs"] = {"!a:hs"}
        session.space_children["!off:hs"] = {"!a:hs"}
        session.state["cache_spaces"] = {"!off:hs": False}
        assert not session.cache_allowed("!a:hs")

    def test_toggle_off_purges_disk_and_on_removes_the_override(
        self, cfg, session
    ):
        session.space_children["!s:hs"] = {"!a:hs"}
        session.archives["!a:hs"] = {"$1": self.msg("$1", 1000)}
        session._archive_dirty.add("!a:hs")
        session.timelines["!a:hs"].append(self.msg("$1", 1000))
        session._save_timelines()
        assert cfg._room_archive_path("!a:hs").exists()

        session.set_space_cache("!s:hs", False)
        assert not cfg._room_archive_path("!a:hs").exists()
        assert "!a:hs" not in cfg.load_timeline_cache()["timelines"]
        # In memory nothing is lost: the session cache is not the disk cache.
        assert len(session.timelines["!a:hs"]) == 1

        session.set_space_cache("!s:hs", True)
        assert session.state["cache_spaces"] == {}  # inherit, not True

    def test_restore_skips_and_purges_disallowed_rooms(self, cfg, session):
        session.space_children["!s:hs"] = {"!a:hs"}
        session.archives["!a:hs"] = {"$1": self.msg("$1", 1000)}
        session._archive_dirty.add("!a:hs")
        session.timelines["!a:hs"].append(self.msg("$1", 1000))
        session.client.next_batch = "tok"
        session._save_timelines()

        fresh = MatrixSession(cfg)
        fresh.space_children["!s:hs"] = {"!a:hs"}
        fresh.state["cache_spaces"] = {"!s:hs": False}
        fresh.client.loaded_sync_token = "tok"
        fresh._restore_timelines(resume=True)
        assert "!a:hs" not in fresh.timelines
        assert "!a:hs" not in fresh.archives
        assert not cfg._room_archive_path("!a:hs").exists()

    def test_global_off_never_writes_and_wipes_at_restore(self, cfg, session):
        session.timelines["!a:hs"].append(self.msg("$1", 1000))
        session._save_timelines()
        assert cfg._timeline_cache_path.exists()

        session.cfg.cache_messages = False
        session._cache_dirty = True
        session._save_timelines()  # must be a no-op now
        session._restore_timelines(resume=True)  # wipes the leftovers
        assert not cfg._timeline_cache_path.exists()
        assert cfg.load_room_archives() == []

    def test_backfill_refuses_disallowed_rooms(self, session):
        async def main():
            session.state["cache_spaces"] = {"!s:hs": False}
            session.space_children["!s:hs"] = {"!a:hs"}
            session.start_backfill("!a:hs")
            return dict(session._backfill_tasks)

        assert asyncio.run(main()) == {}

    def test_v1_inline_archives_migrate_to_room_files(self, cfg, session):
        cfg.save_timeline_cache(
            {
                "version": 1,
                "user_id": ME,
                "next_batch": "tok",
                "archives": {
                    "!a:hs": [
                        {
                            "sender": ALICE,
                            "sender_name": "Alice",
                            "body": "old",
                            "ts": 1,
                            "event_id": "$1",
                        }
                    ]
                },
                "archive_done": ["!a:hs"],
            }
        )
        fresh = MatrixSession(cfg)
        fresh.client.loaded_sync_token = "tok"
        fresh._restore_timelines(resume=True)
        assert set(fresh.archives["!a:hs"]) == {"$1"}
        fresh._save_timelines()
        saved = cfg.load_room_archives()
        assert [p["room_id"] for p in saved] == ["!a:hs"]
        assert "archives" not in cfg.load_timeline_cache()


class TestPreviewCache:
    def media_msg(self, **kw):
        defaults = dict(
            sender=ALICE,
            sender_name="A",
            body="pic.png",
            ts=1,
            event_id="$1",
            media_url="mxc://hs/pic",
            media_name="pic.png",
            media_mime="image/png",
        )
        defaults.update(kw)
        return Message(**defaults)

    def thumbnail_stub(self, session, calls):
        async def fake_thumbnail(server, media_id, w, h, **kwargs):
            calls.append((server, media_id, w, h))
            return SimpleNamespace(body=b"thumb-bytes")

        session.client.thumbnail = fake_thumbnail

    def test_memory_then_disk_then_network(self, session):
        calls = []
        self.thumbnail_stub(session, calls)
        m = self.media_msg()
        ok, body = asyncio.run(session.fetch_preview_bytes(m, 100, 100, "!r:hs"))
        assert ok and body == b"thumb-bytes" and len(calls) == 1

        ok, body = asyncio.run(session.fetch_preview_bytes(m, 100, 100, "!r:hs"))
        assert ok and body == b"thumb-bytes"
        assert len(calls) == 1  # second open: served from memory

        session._media_cache.clear()
        ok, body = asyncio.run(session.fetch_preview_bytes(m, 100, 100, "!r:hs"))
        assert ok and body == b"thumb-bytes"
        assert len(calls) == 1  # a fresh session: served from disk
        assert session.cfg.load_media_cache("mxc://hs/pic") == b"thumb-bytes"

    def test_cache_off_never_touches_disk(self, session):
        session.cfg.cache_messages = False
        calls = []
        self.thumbnail_stub(session, calls)
        m = self.media_msg()
        ok, body = asyncio.run(session.fetch_preview_bytes(m, 100, 100, "!r:hs"))
        assert ok and body == b"thumb-bytes"
        assert session.cfg.load_media_cache("mxc://hs/pic") is None
        assert not session.cfg._media_cache_dir.exists()

    def test_space_opt_out_skips_disk_but_memory_still_serves(self, session):
        session.state["cache_spaces"] = {"!space:hs": False}
        session.space_children["!space:hs"] = {"!r:hs"}
        calls = []
        self.thumbnail_stub(session, calls)
        m = self.media_msg()
        ok, _ = asyncio.run(session.fetch_preview_bytes(m, 100, 100, "!r:hs"))
        assert ok
        assert session.cfg.load_media_cache("mxc://hs/pic") is None
        ok, _ = asyncio.run(session.fetch_preview_bytes(m, 100, 100, "!r:hs"))
        assert ok and len(calls) == 1  # in-memory layer is room-agnostic


class TestSectionRows:
    def test_recent_and_favourites_honour_the_stored_budget(
        self, session, fake_room
    ):
        for i in range(12):
            rid = f"!r{i}:hs"
            session.client.rooms[rid] = fake_room(
                rid, display_name=f"R{i}", tags={"m.favourite": {}}
            )
            session.state["last_opened_ts"][rid] = i + 1
        data = session.dashboard()
        assert len(data["recent"]) == 5
        assert len(data["favourites"]) == 5
        session.state["recent_rows"] = 8
        session.state["favourites_rows"] = 7
        data = session.dashboard()
        assert len(data["recent"]) == 8
        assert len(data["favourites"]) == 7

    def test_budget_floor_beats_garbage_and_small_values(self, session):
        for value in (2, 0, -3, "nonsense", None, 4.9):
            session.state["recent_rows"] = value
            assert session.section_rows("recent") == 5
        session.state["recent_rows"] = 9
        assert session.section_rows("recent") == 9


class TestNoteOpening:
    def test_moves_room_to_top_and_clears_badges_eagerly(self, session, fake_room):
        a = fake_room("!a:hs", display_name="A", unread=3, highlights=1)
        b = fake_room("!b:hs", display_name="B")
        session.client.rooms.update({"!a:hs": a, "!b:hs": b})
        session.state["last_opened_ts"] = {"!a:hs": 100, "!b:hs": 200}
        session.state["room_meta"]["!a:hs"] = {
            "title": "A",
            "unread": 3,
            "highlights": 1,
        }
        assert [e.room_id for e in session.dashboard()["recent"]] == [
            "!b:hs",
            "!a:hs",
        ]
        session.note_opening("!a:hs")
        data = session.dashboard()
        assert [e.room_id for e in data["recent"]] == ["!a:hs", "!b:hs"]
        assert data["recent"][0].unread == 0
        assert data["recent"][0].highlights == 0
        assert session.state["room_meta"]["!a:hs"]["unread"] == 0
        # Persisted once the debounce flushes (close() does this on a clean
        # exit); the recency write itself is coalesced, see _save_state_soon.
        session._flush_state()
        assert session.cfg.load_state()["last_opened_ts"]["!a:hs"] > 200


class TestStateSaveDebounce:
    """The frequent recency/unread writes coalesce (see _save_state_soon); a
    clean exit flushes whatever the window was still holding."""

    def test_record_opened_burst_collapses_to_one_write(self, session, monkeypatch):
        now = {"t": 1000.0}
        monkeypatch.setattr("matrixcli.client.time.monotonic", lambda: now["t"])
        calls = []
        monkeypatch.setattr(session.cfg, "save_state", lambda state: calls.append(1))
        for _ in range(50):
            session.record_opened("!a:hs")
        # No time has passed, so the burst writes once and leaves the rest
        # pending instead of a full-file dump per call.
        assert len(calls) == 1
        # Past the window the next call flushes the latest state.
        now["t"] += STATE_SAVE_INTERVAL + 0.1
        session.record_opened("!a:hs")
        assert len(calls) == 2

    def test_close_flushes_a_pending_state_write(self, session, monkeypatch):
        now = {"t": 1000.0}
        monkeypatch.setattr("matrixcli.client.time.monotonic", lambda: now["t"])
        saved = []
        monkeypatch.setattr(
            session.cfg,
            "save_state",
            lambda state: saved.append(dict(state["last_opened_ts"])),
        )
        session.record_opened("!a:hs")  # first call flushes immediately
        session.record_opened("!b:hs")  # same window: suppressed, left pending
        assert len(saved) == 1 and session._state_dirty

        async def fake_close():
            return None

        monkeypatch.setattr(session.client, "close", fake_close)
        asyncio.run(session.close())
        assert not session._state_dirty
        assert "!b:hs" in saved[-1]  # the pending recency landed on close

    def test_idle_sync_drains_a_suppressed_state_write(self, session, monkeypatch):
        now = {"t": 1000.0}
        monkeypatch.setattr("matrixcli.client.time.monotonic", lambda: now["t"])
        saved = []
        monkeypatch.setattr(
            session.cfg,
            "save_state",
            lambda state: saved.append(dict(state["last_opened_ts"])),
        )
        session.record_opened("!a:hs")  # first call flushes immediately
        session.record_opened("!b:hs")  # same window: suppressed, left pending
        assert len(saved) == 1 and session._state_dirty
        # A later sync whose _record_room_timestamps changes nothing must still
        # drain the pending write, so a quiet open's zeroed badge does not sit
        # stale in memory indefinitely (no clean-exit path runs on a crash).
        now["t"] += STATE_SAVE_INTERVAL + 0.1
        empty = SimpleNamespace(rooms=SimpleNamespace(join={}, leave={}))
        session._record_room_timestamps(empty)
        assert len(saved) == 2 and not session._state_dirty
        assert "!b:hs" in saved[-1]


class TestEvictedRowFolding:
    """More than TIMELINE_CAP messages between saves used to evict the oldest
    live rows before they were archived, losing them (and any preserved
    redacted/undecryptable text) from both the window and disk."""

    def fill_to_cap(self, session, room_id, oldest=None):
        from matrixcli.client import TIMELINE_CAP

        tl = session.timelines[room_id]
        tl.append(
            oldest
            or Message(sender=ALICE, sender_name="A", body="m0", ts=1000,
                       event_id="$0")
        )
        for i in range(1, TIMELINE_CAP):
            tl.append(Message(sender=ALICE, sender_name="A", body=f"m{i}",
                              ts=1000 + i, event_id=f"${i}"))
        return tl

    def append_one(self, session, room_id, message):
        ev = SimpleNamespace(event_id=message.event_id, server_timestamp=message.ts)
        session._append_live(SimpleNamespace(room_id=room_id), ev, message)

    def test_evicted_oldest_row_is_folded_into_the_archive(self, session):
        from matrixcli.client import TIMELINE_CAP

        session.archives["!a:hs"] = {}  # an opened room: fold target exists
        tl = self.fill_to_cap(session, "!a:hs")
        oldest = tl[0]
        new = Message(sender=BOB, sender_name="B", body="new", ts=9999,
                      event_id="$new")
        self.append_one(session, "!a:hs", new)
        # The row the deque dropped survives in the archive.
        assert session.archives["!a:hs"]["$0"] is oldest
        assert "!a:hs" in session._archive_dirty
        # The window stays capped and now ends with the new row.
        assert len(tl) == TIMELINE_CAP
        assert tl[-1].event_id == "$new"
        assert all(m.event_id != "$0" for m in tl)

    def test_evicted_redacted_row_keeps_its_preserved_text(self, session):
        session.archives["!a:hs"] = {}  # an opened room: fold target exists
        redacted = Message(sender=ALICE, sender_name="A", body="the secret",
                           ts=1000, event_id="$0", redacted_ts=5)
        self.fill_to_cap(session, "!a:hs", oldest=redacted)
        self.append_one(
            session, "!a:hs",
            Message(sender=BOB, sender_name="B", body="new", ts=9999,
                    event_id="$new"),
        )
        kept = session.archives["!a:hs"]["$0"]
        assert kept.body == "the secret" and kept.redacted_ts == 5

    def test_pending_local_echo_is_not_folded(self, session):
        echo = Message(sender=ME, sender_name="Me", body="echo", ts=1000,
                       event_id="~local.1", pending=True)
        self.fill_to_cap(session, "!a:hs", oldest=echo)
        self.append_one(
            session, "!a:hs",
            Message(sender=BOB, sender_name="B", body="new", ts=9999,
                    event_id="$new"),
        )
        # No server id to key on: the echo is dropped, not archived.
        assert "!a:hs" not in session.archives

    def test_cache_disallowed_room_does_not_archive(self, session, monkeypatch):
        monkeypatch.setattr(session, "cache_allowed", lambda room_id: False)
        self.fill_to_cap(session, "!a:hs")
        self.append_one(
            session, "!a:hs",
            Message(sender=BOB, sender_name="B", body="new", ts=9999,
                    event_id="$new"),
        )
        assert "!a:hs" not in session.archives
        assert "!a:hs" not in session._archive_dirty

    def test_fold_never_clobbers_a_readable_archive_copy(self, session):
        good = Message(sender=ALICE, sender_name="A", body="readable", ts=1000,
                       event_id="$0")
        session.archives["!a:hs"] = {"$0": good}
        placeholder = Message(sender=ALICE, sender_name="A", body="", ts=1000,
                              event_id="$0", undecryptable=True)
        self.fill_to_cap(session, "!a:hs", oldest=placeholder)
        self.append_one(
            session, "!a:hs",
            Message(sender=BOB, sender_name="B", body="new", ts=9999,
                    event_id="$new"),
        )
        # setdefault: the readable copy stays, the placeholder does not win.
        assert session.archives["!a:hs"]["$0"] is good

    def test_never_opened_room_with_no_archive_is_not_folded(self, session):
        # A busy never-opened room has no archive; folding its evictions would
        # grow one _timeline_payload never persists. Leave it unfolded (and do
        # not create the archive), matching _timeline_payload's live-fold.
        self.fill_to_cap(session, "!a:hs")
        self.append_one(
            session, "!a:hs",
            Message(sender=BOB, sender_name="B", body="new", ts=9999,
                    event_id="$new"),
        )
        assert "!a:hs" not in session.archives
        assert "!a:hs" not in session._archive_dirty


class TestLeftRoomPurge:
    """A leave synced from another client must purge every trace of the room:
    nio keeps left rooms in client.rooms, and the same-tick dashboard rebuild
    must not write the popped room_meta snapshot back."""

    def test_leave_purges_state_and_live_room(self, session, fake_room):
        session.client.rooms["!gone:hs"] = fake_room("!gone:hs", display_name="Gone")
        session.state["room_meta"]["!gone:hs"] = {"title": "Gone"}
        session.state["last_event_ts"]["!gone:hs"] = 100
        session.state["last_opened_ts"]["!gone:hs"] = 100
        resp = SimpleNamespace(
            rooms=SimpleNamespace(join={}, leave={"!gone:hs": SimpleNamespace()})
        )
        session._record_room_timestamps(resp)
        assert "!gone:hs" not in session.client.rooms
        for key in ("room_meta", "last_event_ts", "last_opened_ts"):
            assert "!gone:hs" not in session.state[key]
        # The same-tick dashboard rebuild must not resurrect it, in memory
        # or in the persisted snapshot.
        assert all(e.room_id != "!gone:hs" for e in session.dashboard()["all"])
        assert "!gone:hs" not in session.cfg.load_state()["room_meta"]


class TestFavouriteTagSync:
    def test_unfavourite_echo_heals_snapshot_and_sticks(self, session, fake_room):
        room = fake_room("!r:hs", display_name="R")
        session.client.rooms["!r:hs"] = room
        session.state["room_meta"]["!r:hs"] = {
            "title": "R",
            "is_space": False,
            "person": "",
            "is_favourite": True,
            "unread": 0,
            "highlights": 0,
        }
        # Tags never synced this session: the snapshot rescue must hold.
        assert [e.room_id for e in session.dashboard()["favourites"]] == ["!r:hs"]
        # An empty tags echo looks like "never synced" to room.tags alone;
        # the rescue must not re-favourite the room.
        session._on_tags(room, SimpleNamespace(tags={}))
        assert session.state["room_meta"]["!r:hs"]["is_favourite"] is False
        assert session.dashboard()["favourites"] == []
        assert session.cfg.load_state()["room_meta"]["!r:hs"]["is_favourite"] is False

    def test_favourite_added_elsewhere_updates_snapshot(self, session, fake_room):
        room = fake_room("!r:hs", tags={"m.favourite": {"order": 0.5}})
        session.client.rooms["!r:hs"] = room
        session.state["room_meta"]["!r:hs"] = {"title": "R", "is_favourite": False}
        session._on_tags(room, SimpleNamespace(tags={"m.favourite": {"order": 0.5}}))
        assert session.state["room_meta"]["!r:hs"]["is_favourite"] is True


class TestCacheSaveRecheck:
    def test_dirtiness_during_threaded_write_chains_followup(
        self, session, monkeypatch
    ):
        import threading

        calls = []
        gate = threading.Event()

        def fake_write(payload, writes):
            calls.append(1)
            if len(calls) == 1:
                gate.wait(10)

        monkeypatch.setattr(session, "_write_cache_files", fake_write)
        session._cache_dirty = True
        session._cache_saved_at = 0.0

        async def main():
            session._maybe_save_timelines()
            assert session._cache_saving
            # Re-dirtying while a write is in flight must chain a follow-up.
            session._cache_dirty = True
            session._cache_saved_at = 0.0
            session._maybe_save_timelines()
            gate.set()
            # Await the chain the way close() does.
            while (
                session._cache_save_task is not None
                and not session._cache_save_task.done()
            ):
                await session._cache_save_task

        asyncio.run(main())
        assert len(calls) == 2
        assert not session._cache_dirty


class TestDownloadWriteFailure:
    def test_partial_file_is_removed_and_name_stays_free(
        self, session, monkeypatch, tmp_path
    ):
        import os

        async def fetched(message):
            return True, b"payload"

        monkeypatch.setattr(session, "fetch_media_bytes", fetched)
        message = SimpleNamespace(media_name="file.bin", body="file.bin")

        class Exploding:
            def __init__(self, fd, mode):
                os.close(fd)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def write(self, data):
                raise OSError(28, "No space left on device")

        with monkeypatch.context() as m:
            m.setattr("os.fdopen", Exploding)
            ok, err = asyncio.run(session.download_media(message, tmp_path))
        assert ok is False and "write failed" in err
        # The truncated file must not survive wearing the real name...
        assert not (tmp_path / "file.bin").exists()
        # ...so the retry lands on the real name, not on "file (1).bin".
        ok, saved = asyncio.run(session.download_media(message, tmp_path))
        assert ok and saved == str(tmp_path / "file.bin")
        assert (tmp_path / "file.bin").read_bytes() == b"payload"


class TestArchivePreservation:
    def test_fold_never_clobbers_readable_archive_text(self, session):
        # A no-key placeholder or an emptied redaction tombstone in the live
        # window must not displace text the archive preserved; a refetch
        # cannot reproduce it.
        good = Message(sender="@a:hs", sender_name="A", body="secret text",
                       ts=100, event_id="$e")
        session.archives["!a:hs"] = {"$e": good}
        session.timelines["!a:hs"].append(
            replace(good, body="[encrypted: no key for this message]",
                    undecryptable=True)
        )
        session._timeline_payload()
        assert session.archives["!a:hs"]["$e"].body == "secret text"
        session.timelines["!a:hs"].clear()
        session.timelines["!a:hs"].append(
            replace(good, body="", redacted_ts=555)
        )
        session._timeline_payload()
        kept = session.archives["!a:hs"]["$e"]
        assert kept.body == "secret text"
        assert kept.redacted_ts == 555  # the deletion mark itself is adopted

    def test_fold_keeps_real_encrypted_prefixed_text_under_a_tombstone(self, session):
        # A REAL archived message whose text starts with "[encrypted"
        # (undecryptable=False) must keep its text when a live deletion
        # tombstone for the same event is folded over it.
        good = Message(sender="@a:hs", sender_name="A",
                       body="[encrypted] secret text", ts=100, event_id="$e")
        session.archives["!a:hs"] = {"$e": good}
        session.timelines["!a:hs"].append(replace(good, body="", redacted_ts=555))
        session._timeline_payload()
        kept = session.archives["!a:hs"]["$e"]
        assert kept.body == "[encrypted] secret text"
        assert kept.redacted_ts == 555  # deletion mark adopted, text preserved

    def test_redaction_flags_the_archived_copy(self, session):
        m = Message(sender="@a:hs", sender_name="A", body="text",
                    ts=100, event_id="$e")
        session.archives["!a:hs"] = {"$e": m}
        session._flag_archived_redaction("!a:hs", "$e", 999)
        flagged = session.archives["!a:hs"]["$e"]
        assert flagged.redacted_ts == 999
        assert flagged.body == "text"  # deleted text is preserved
        assert "!a:hs" in session._archive_dirty



class TestAccountSettings:
    def test_total_unread_sums_every_room(self, session, fake_room):
        session.client.rooms.update(
            {
                "!a:hs": fake_room("!a:hs", unread=2),
                "!b:hs": fake_room("!b:hs", unread=3),
                "!quiet:hs": fake_room("!quiet:hs"),
            }
        )
        assert session.total_unread() == 5

    def test_total_unread_counts_snapshot_only_rooms_and_skips_spaces(
        self, session, fake_room
    ):
        # On a resumed launch a quiet unread room lives only in room_meta; the
        # titlebar must count it like the dashboard, skip spaces, and not
        # double-count a room that is also live.
        session.client.rooms["!live:hs"] = fake_room("!live:hs", unread=2)
        session.state["room_meta"] = {
            "!quiet:hs": {"title": "Q", "unread": 4},
            "!spc:hs": {"title": "S", "unread": 9, "is_space": True},
            "!live:hs": {"title": "L", "unread": 99},  # already counted live
        }
        assert session.total_unread() == 6

    def test_total_unread_matches_the_dashboard_for_placeholders_and_spaces(
        self, session, fake_room
    ):
        # Two live rooms in client.rooms that the dashboard treats specially:
        # a placeholder (registered by _ensure_room, so its live 0 is a
        # stand-in for the snapshot badge), and a live room the snapshot knows
        # is a space (room_type None, so the m.space check alone misses it).
        session.client.rooms["!ph:hs"] = fake_room("!ph:hs", unread=0)
        session._placeholder_rooms.add("!ph:hs")
        session.client.rooms["!livespace:hs"] = fake_room("!livespace:hs", unread=7)
        session.client.rooms["!real:hs"] = fake_room("!real:hs", unread=1)
        session.state["room_meta"] = {
            "!ph:hs": {"title": "P", "unread": 5},  # real badge lives here
            "!livespace:hs": {"title": "LS", "unread": 0, "is_space": True},
        }
        # 5 (placeholder snapshot) + 1 (real live) + 0 (space skipped) = 6.
        assert session.total_unread() == 6

    def test_settings_roundtrip_persists_to_state(self, session, cfg):
        assert session.get_setting("titlebar_unread", True) is True
        session.set_setting("titlebar_unread", False)
        session.set_setting("timezone", "UTC")
        assert session.get_setting("titlebar_unread") is False
        assert cfg.load_state()["settings"] == {
            "titlebar_unread": False,
            "timezone": "UTC",
        }

    def test_fetch_email_addresses_keeps_only_emails(self, session, monkeypatch):
        fake = TestRefreshSpaceChildren.FakeHttp(
            {
                "threepids": [
                    {"medium": "email", "address": "a@x.org"},
                    {"medium": "msisdn", "address": "+31600000000"},
                    {"medium": "email", "address": "b@y.org"},
                    "junk",
                ]
            }
        )
        monkeypatch.setattr(
            "matrixcli.client.aiohttp.ClientSession", lambda **kw: fake
        )
        assert asyncio.run(session.fetch_email_addresses()) == [
            "a@x.org",
            "b@y.org",
        ]
        assert fake.urls == [
            "https://example.org/_matrix/client/v3/account/3pid"
        ]

    def test_fetch_email_addresses_offline_returns_none(
        self, session, monkeypatch
    ):
        class Boom:
            def __init__(self, **kw):
                raise aiohttp.ClientError("no network")

        monkeypatch.setattr("matrixcli.client.aiohttp.ClientSession", Boom)
        assert asyncio.run(session.fetch_email_addresses()) is None


def _signed(obj, user, key_id, account):
    """obj with a real ed25519 signature by `account` under ed25519:<key_id>,
    the way /keys/query publishes device and cross-signing keys."""
    import vodozemac
    from nio.api import Api

    body = {k: v for k, v in obj.items() if k not in ("signatures", "unsigned")}
    sig = account.sign(Api.to_canonical_json(body).encode()).to_base64()
    out = dict(obj)
    out.setdefault("signatures", {}).setdefault(user, {})[f"ed25519:{key_id}"] = sig
    return out


def _cross_signing(user, devices, master=None, ssk=None, device_sig_on_master=None):
    """A /keys/query body for `user` with a master -> self-signing -> device
    chain built from real vodozemac keys. `devices` maps device id to its
    Account; only the ids listed in `signed` get the self-signing signature.
    Returns (body, master_key, ssk_key)."""
    import vodozemac

    master = master or vodozemac.Account()
    ssk = ssk or vodozemac.Account()
    mk, sk = master.ed25519_key.to_base64(), ssk.ed25519_key.to_base64()
    master_obj = {"user_id": user, "usage": ["master"], "keys": {f"ed25519:{mk}": mk}}
    if device_sig_on_master:
        dev_id, dev = device_sig_on_master
        master_obj = _signed(master_obj, user, dev_id, dev)
    ssk_obj = _signed(
        {"user_id": user, "usage": ["self_signing"], "keys": {f"ed25519:{sk}": sk}},
        user, mk, master,
    )
    body = {
        "master_keys": {user: master_obj},
        "self_signing_keys": {user: ssk_obj},
        "device_keys": {user: {}},
    }
    for dev_id, (acct, signed) in devices.items():
        fp = acct.ed25519_key.to_base64()
        dk = {
            "user_id": user,
            "device_id": dev_id,
            "algorithms": ["m.olm.v1.curve25519-aes-sha2"],
            "keys": {f"ed25519:{dev_id}": fp, f"curve25519:{dev_id}": acct.curve25519_key.to_base64()},
        }
        dk = _signed(dk, user, dev_id, acct)
        if signed:
            dk = _signed(dk, user, sk, ssk)
        body["device_keys"][user][dev_id] = dk
    return body, mk, sk


class TestSignedBy:
    def test_valid_signature_passes(self):
        import vodozemac
        from matrixcli.client import _signed_by

        acct = vodozemac.Account()
        key = acct.ed25519_key.to_base64()
        obj = _signed({"keys": {f"ed25519:{key}": key}, "unsigned": {"x": 1}}, ME, key, acct)
        assert _signed_by(obj, ME, key, key)

    def test_tampered_body_fails(self):
        import vodozemac
        from matrixcli.client import _signed_by

        acct = vodozemac.Account()
        key = acct.ed25519_key.to_base64()
        obj = _signed({"keys": {f"ed25519:{key}": key}}, ME, key, acct)
        obj["keys"]["ed25519:evil"] = "x"
        assert not _signed_by(obj, ME, key, key)

    def test_wrong_key_missing_sig_and_junk_fail(self):
        import vodozemac
        from matrixcli.client import _signed_by

        acct, other = vodozemac.Account(), vodozemac.Account()
        key = acct.ed25519_key.to_base64()
        obj = _signed({"keys": {f"ed25519:{key}": key}}, ME, key, acct)
        assert not _signed_by(obj, ME, key, other.ed25519_key.to_base64())
        assert not _signed_by(obj, ALICE, key, key)
        assert not _signed_by({"signatures": {ME: {f"ed25519:{key}": "!!"}}}, ME, key, key)
        assert not _signed_by({"signatures": {ME: {f"ed25519:{key}": "AAAA"}}}, ME, key, "not-a-key")
        assert not _signed_by("junk", ME, key, key)


class TestMasterKeyFromMac:
    """The peer's mac carries its master key under ed25519:<key>; nio checks
    the id list but skips that entry, so we re-check it ourselves."""

    def _pair(self):
        import vodozemac

        ours, theirs = vodozemac.Sas(), vodozemac.Sas()
        established = ours.diffie_hellman(theirs.public_key)
        peer_side = theirs.diffie_hellman(ours.public_key)
        sas = SimpleNamespace(
            verified=True,
            other_olm_device=SimpleNamespace(user_id=ME, id="ELEMENT"),
            own_user=ME,
            own_device="CLI",
            transaction_id="txn1",
            established_sas=established,
        )
        info = f"MATRIX_KEY_VERIFICATION_MAC{ME}ELEMENT{ME}CLItxn1"
        return sas, peer_side, info

    def test_returns_the_master_key_the_peer_vouched_for(self):
        from matrixcli.client import _master_key_from_mac

        sas, peer, info = self._pair()
        master = "MASTERKEYbase64"
        event = SimpleNamespace(mac={
            "ed25519:ELEMENT": peer.calculate_mac("devicefp", info + "ed25519:ELEMENT"),
            f"ed25519:{master}": peer.calculate_mac(master, info + f"ed25519:{master}"),
        })
        assert _master_key_from_mac(sas, event) == master

    def test_bad_mac_unverified_or_missing_give_none(self):
        from matrixcli.client import _master_key_from_mac

        sas, peer, info = self._pair()
        master = "MASTERKEYbase64"
        forged = SimpleNamespace(mac={f"ed25519:{master}": "forged"})
        assert _master_key_from_mac(sas, forged) is None
        good = SimpleNamespace(mac={
            f"ed25519:{master}": peer.calculate_mac(master, info + f"ed25519:{master}"),
        })
        assert _master_key_from_mac(replace_ns(sas, verified=False), good) is None
        assert _master_key_from_mac(sas, None) is None
        # Only the device key in the mac (an account without cross-signing).
        only_device = SimpleNamespace(mac={
            "ed25519:ELEMENT": peer.calculate_mac("fp", info + "ed25519:ELEMENT"),
        })
        assert _master_key_from_mac(sas, only_device) is None


def replace_ns(ns, **kw):
    return SimpleNamespace(**{**vars(ns), **kw})


class TestOwnSessions:
    """The :verify report, from crafted /keys/query and /devices bodies."""

    def run(self, session, keys, devices, monkeypatch):
        async def fake_get(method, path, body=None):
            if path.endswith("/keys/query"):
                assert method == "POST" and body == {"device_keys": {ME: []}}
                return keys
            assert path.endswith("/devices")
            return devices

        monkeypatch.setattr(session, "_get_json", fake_get)
        session.client.device_id = "CLI"
        return asyncio.run(session.own_sessions())

    def test_cross_signed_chain_and_pinned_identity_verify_this_session(
        self, session, monkeypatch
    ):
        import vodozemac

        cli, web = vodozemac.Account(), vodozemac.Account()
        keys, mk, _ = _cross_signing(ME, {"CLI": (cli, True), "WEB": (web, True)})
        devices = {"devices": [
            {"device_id": "WEB", "display_name": "Element Web", "last_seen_ts": 5, "last_seen_ip": "1.2.3.4"},
            {"device_id": "CLI", "display_name": "matrixcli", "last_seen_ts": 9},
        ]}
        # Not pinned yet: cross-signed but not verified.
        rep = self.run(session, keys, devices, monkeypatch)
        assert rep.master_key == mk and rep.pinned_key is None
        assert [d.device_id for d in rep.devices] == ["CLI", "WEB"]  # this one first
        assert all(d.cross_signed for d in rep.devices)
        assert not rep.identity_confirmed and not rep.this_verified
        assert rep.devices[1].display_name == "Element Web"
        assert rep.devices[1].last_seen_ts == 5
        # Pinned (what a completed emoji verification records): verified.
        session.state["master_keys"] = {ME: mk}
        rep = self.run(session, keys, devices, monkeypatch)
        assert rep.identity_confirmed and rep.this_verified
        assert not rep.identity_changed

    def test_unsigned_device_and_forged_chain_are_not_cross_signed(
        self, session, monkeypatch
    ):
        import vodozemac

        cli, web = vodozemac.Account(), vodozemac.Account()
        keys, mk, sk = _cross_signing(ME, {"CLI": (cli, False), "WEB": (web, True)})
        session.state["master_keys"] = {ME: mk}
        rep = self.run(session, keys, {"devices": []}, monkeypatch)
        by_id = {d.device_id: d for d in rep.devices}
        assert not by_id["CLI"].cross_signed and by_id["WEB"].cross_signed
        assert not rep.this_verified
        # A self-signing key the master key did not sign vouches for nothing,
        # however valid its own signatures over the devices are.
        keys["self_signing_keys"][ME]["signatures"] = {}
        rep = self.run(session, keys, {"devices": []}, monkeypatch)
        assert not any(d.cross_signed for d in rep.devices)

    def test_identity_changed_when_server_publishes_another_master_key(
        self, session, monkeypatch
    ):
        import vodozemac

        keys, mk, _ = _cross_signing(ME, {"CLI": (vodozemac.Account(), True)})
        session.state["master_keys"] = {ME: "OLDKEY"}
        rep = self.run(session, keys, {"devices": []}, monkeypatch)
        assert rep.identity_changed and not rep.this_verified
        assert rep.devices[0].cross_signed  # the chain itself is valid

    def test_no_cross_signing_and_only_this_device(self, session, monkeypatch):
        import vodozemac

        cli = vodozemac.Account()
        fp = cli.ed25519_key.to_base64()
        dk = _signed({"user_id": ME, "device_id": "CLI", "keys": {"ed25519:CLI": fp}}, ME, "CLI", cli)
        keys = {"device_keys": {ME: {"CLI": dk}}}
        rep = self.run(session, keys, {"devices": [{"device_id": "CLI"}]}, monkeypatch)
        assert rep.master_key is None and not rep.this_verified
        assert [d.device_id for d in rep.devices] == ["CLI"]
        assert rep.devices[0].is_this and not rep.devices[0].cross_signed
        assert rep.devices[0].display_name == "" and rep.devices[0].last_seen_ts == 0

    def test_pins_master_key_signed_by_a_device_verified_here(
        self, session, monkeypatch
    ):
        """Verified with an older matrixcli: no pin, but the SAS-verified
        device signed the master key, which vouches for it just as well."""
        import vodozemac

        cli, web = vodozemac.Account(), vodozemac.Account()
        keys, mk, _ = _cross_signing(
            ME, {"CLI": (cli, True), "WEB": (web, True)},
            device_sig_on_master=("WEB", web),
        )

        class Store(dict):
            pass

        verified = SimpleNamespace(verified=True)
        monkeypatch.setattr(
            type(session.client), "device_store",
            property(lambda self: {ME: {"WEB": verified}}),
        )
        rep = self.run(session, keys, {"devices": []}, monkeypatch)
        assert rep.pinned_key == mk and rep.this_verified
        assert session.cfg.load_state()["master_keys"] == {ME: mk}
        by_id = {d.device_id: d for d in rep.devices}
        assert by_id["WEB"].verified_here and not by_id["CLI"].verified_here

    def test_offline_reports_an_error(self, session, monkeypatch):
        async def nothing(method, path, body=None):
            return None

        monkeypatch.setattr(session, "_get_json", nothing)
        rep = asyncio.run(session.own_sessions())
        assert rep.error and rep.devices == [] and not rep.this_verified

    def test_names_are_sanitized_and_junk_shapes_tolerated(self, session, monkeypatch):
        keys = {"device_keys": {ME: {"CLI": "junk", "X": {"keys": "junk"}}},
                "master_keys": {ME: {"keys": {"ed25519:a": "a", "ed25519:b": "b"}}}}
        devices = {"devices": [
            {"device_id": "CLI", "display_name": "bad\x1b[31m name", "last_seen_ts": True},
            "junk", {"no": "id"},
        ]}
        rep = self.run(session, keys, devices, monkeypatch)
        assert rep.master_key is None  # two keys in one object: not a master key
        by_id = {d.device_id: d for d in rep.devices}
        assert set(by_id) == {"CLI", "X"}
        assert "\x1b" not in by_id["CLI"].display_name
        assert by_id["CLI"].last_seen_ts == 0


class TestBeginVerification:
    """The SAS responder's plumbing over a fake nio client: which to-device
    messages go out for which incoming ones, with the emoji answer taken
    outside the sync, in either order relative to the peer's mac."""

    def ev(self, t, content, sender=ME):
        from nio.events.to_device import ToDeviceEvent

        return ToDeviceEvent.parse_event(
            {"type": t, "sender": sender, "content": content}
        )

    async def deliver(self, session, event):
        """What nio's sync does with a to-device event: every matching
        callback, in registration order."""
        for cb in list(session.client.to_device_callbacks):
            if isinstance(event, cb.filter):
                await cb.func(event)

    def wire(self, session, master="MASTERKEY"):
        """A client whose verification API just records what it was asked
        to send, around a fake Sas that 'verifies' once accepted and
        mac'd, like nio's does."""
        from nio import LocalProtocolError, ToDeviceMessage

        sent: list[tuple[str, dict]] = []
        client = session.client

        class FakeSas(SimpleNamespace):
            @property
            def verified(self):
                return self.sas_accepted and self.mac_received

        sas = FakeSas(
            pubkey="OURPUB",
            commitment="deadbeef",
            sas_accepted=False,
            mac_received=False,
            other_olm_device=SimpleNamespace(user_id=ME, id="WEB"),
            own_user=ME,
            own_device="CLI",
            transaction_id="txn",
            _extra_info="info",
            established_sas=SimpleNamespace(
                bytes=lambda info: SimpleNamespace(emoji_indices=[1, 2, 3, 4, 5, 6, 7]),
                calculate_mac=lambda key, info: f"mac({key}|{info})",
            ),
            share_key=lambda: ToDeviceMessage(
                "m.key.verification.key", ME, "WEB", {"key": "OURPUB"}
            ),
        )

        async def to_device(msg, tx_id=None):
            sent.append((msg.type, msg.content))
            return SimpleNamespace()

        async def accept(txn):
            sent.append(("accept", {"commitment": sas.commitment}))
            return SimpleNamespace()

        async def confirm(txn):
            sas.sas_accepted = True
            sent.append(("mac", {}))
            return SimpleNamespace()

        async def cancel(txn, reject=False, tx_id=None):
            sent.append(("cancel", {"reject": reject}))
            return SimpleNamespace()

        async def keys_query():
            raise LocalProtocolError("No key query required.")

        # key_verifications is a view onto olm's dict.
        client.olm = SimpleNamespace(
            add_changed_users=lambda users: None, key_verifications={}
        )
        client.to_device = to_device
        client.accept_key_verification = accept
        client.confirm_short_auth_string = confirm
        client.cancel_key_verification = cancel
        client.keys_query = keys_query
        client.device_id = "CLI"
        self.sas = sas
        self.master = master
        return sent

    def start_event(self):
        return self.ev("m.key.verification.start", {
            "transaction_id": "txn", "from_device": "WEB", "method": "m.sas.v1",
            "key_agreement_protocols": ["curve25519-hkdf-sha256"], "hashes": ["sha256"],
            "message_authentication_codes": ["hkdf-hmac-sha256.v2"],
            "short_authentication_string": ["emoji", "decimal"],
        })

    def mac_event(self):
        info = f"MATRIX_KEY_VERIFICATION_MAC{ME}WEB{ME}CLItxn"
        calc = self.sas.established_sas.calculate_mac
        mid = f"ed25519:{self.master}"
        return self.ev("m.key.verification.mac", {
            "transaction_id": "txn", "keys": "k",
            "mac": {"ed25519:WEB": calc("fp", info + "ed25519:WEB"), mid: calc(self.master, info + mid)},
        })

    def run_flow(self, session, mac_before_answer, answer=True):
        sent = self.wire(session)
        seen: list[str] = []
        shown: list = []
        answered = asyncio.Event()

        async def confirm(emoji):
            shown.append(emoji)
            await answered.wait()
            return answer

        async def announce(msg):
            seen.append(msg)

        async def main():
            result, stop = await session.begin_verification(confirm, announce)
            await self.deliver(session, self.ev("m.key.verification.request", {
                "transaction_id": "txn", "from_device": "WEB", "methods": ["m.sas.v1"], "timestamp": 1,
            }))
            # A stranger's request, and a second one of ours: both ignored.
            await self.deliver(session, self.ev("m.key.verification.request", {
                "transaction_id": "evil", "from_device": "X", "methods": ["m.sas.v1"], "timestamp": 1,
            }, sender=ALICE))
            await self.deliver(session, self.ev("m.key.verification.request", {
                "transaction_id": "txn2", "from_device": "PHONE", "methods": ["m.sas.v1"], "timestamp": 1,
            }))
            session.client.key_verifications["txn"] = self.sas
            await self.deliver(session, self.start_event())
            await self.deliver(session, self.ev("m.key.verification.key", {"transaction_id": "txn", "key": "THEIRPUB"}))
            await asyncio.sleep(0)  # lets the decide task reach confirm()
            assert shown and not result.done()
            mac = self.mac_event()
            if mac_before_answer:
                self.sas.mac_received = True
                await self.deliver(session, mac)
                assert not result.done()  # nothing to complete before the answer
            answered.set()
            await asyncio.sleep(0.01)
            if not mac_before_answer and answer:
                assert not result.done()  # our mac is out; theirs still to come
                self.sas.mac_received = True
                await self.deliver(session, mac)
            outcome = await asyncio.wait_for(result, 1)
            await stop()
            return outcome

        outcome = asyncio.run(main())
        return outcome, sent, seen, shown

    @pytest.mark.parametrize("mac_first", [False, True])
    def test_full_handshake_in_either_mac_order(self, session, mac_first):
        outcome, sent, seen, shown = self.run_flow(session, mac_before_answer=mac_first)
        assert outcome == (True, "verified the other device (WEB)")
        kinds = [k for k, _ in sent]
        assert kinds == [
            "m.key.verification.ready", "accept", "m.key.verification.key",
            "mac", "m.key.verification.done",
        ]
        ready = sent[0][1]
        assert ready["from_device"] == "CLI" and ready["transaction_id"] == "txn"
        # Bug 2: the commitment went out as unpadded base64, not nio's hex.
        assert "=" not in sent[1][1]["commitment"] and sent[1][1]["commitment"] != "deadbeef"
        # Bug 3: emoji mapped straight from the indices.
        from nio.crypto.sas import Sas
        assert shown[0] == [Sas.emoji[i] for i in [1, 2, 3, 4, 5, 6, 7]]
        assert any("PHONE" not in m and "second" in m for m in seen)
        assert any("not your account" in m for m in seen)
        # The identity the peer vouched for is pinned for :verify.
        assert session.state["master_keys"] == {ME: "MASTERKEY"}
        assert session.cfg.load_state()["master_keys"] == {ME: "MASTERKEY"}
        # The verification handlers are gone after stop(); only the persistent
        # callbacks (registered in _new_client, not by the handshake) remain:
        # the room-key healer and the verification-request recorder.
        from nio import RoomKeyEvent
        from nio.events.to_device import UnknownToDeviceEvent

        assert [cb.filter for cb in session.client.to_device_callbacks] == [
            RoomKeyEvent,
            UnknownToDeviceEvent,
        ]
        assert session.client.to_device_callbacks[0].func == session._on_room_key
        assert (
            session.client.to_device_callbacks[1].func
            == session._record_verify_request
        )

    def test_mismatch_cancels_with_reject(self, session):
        outcome, sent, _, _ = self.run_flow(session, mac_before_answer=False, answer=False)
        assert outcome == (False, "you reported the emoji did not match; cancelled")
        assert sent[-1] == ("cancel", {"reject": True})
        assert "master_keys" not in session.state or not session.state["master_keys"]

    def test_stop_mid_flight_cancels_for_the_peer(self, session):
        sent = self.wire(session)

        async def main():
            result, stop = await session.begin_verification(lambda e: None)
            await self.deliver(session, self.ev("m.key.verification.request", {
                "transaction_id": "txn", "from_device": "WEB", "methods": ["m.sas.v1"], "timestamp": 1,
            }))
            # Before any start: no Sas object, so a raw cancel goes out.
            await stop()
            assert result.result() == (False, "cancelled")
            return sent[-1]

        assert asyncio.run(main()) == (
            "m.key.verification.cancel",
            {"code": "m.user", "reason": "Verification cancelled", "transaction_id": "txn"},
        )

    def test_request_before_arming_is_still_answered(self, session):
        """A request the live sync loop consumed before :verify was armed is
        recorded by the persistent _record_verify_request, and begin_verification
        replays it so a ready still goes out without the peer resending."""
        sent = self.wire(session)

        async def main():
            # Arrives while nothing is armed: only the persistent recorder runs.
            await self.deliver(session, self.ev("m.key.verification.request", {
                "transaction_id": "txn", "from_device": "WEB",
                "methods": ["m.sas.v1"], "timestamp": 1,
            }))
            assert session._last_verify_request is not None
            result, stop = await session.begin_verification(lambda e: None)
            await stop()
            return result.result()

        asyncio.run(main())
        assert sent[0][0] == "m.key.verification.ready"
        assert sent[0][1]["from_device"] == "CLI"
        assert sent[0][1]["transaction_id"] == "txn"
        # Consumed on the replay, so a later arm does not re-answer a dead one.
        assert session._last_verify_request is None

    def test_a_stale_recorded_request_is_not_replayed(self, session):
        """A request older than the freshness window is dropped on arming, not
        answered: the other device has long since stopped waiting on it."""
        sent = self.wire(session)
        request = self.ev("m.key.verification.request", {
            "transaction_id": "txn", "from_device": "WEB",
            "methods": ["m.sas.v1"], "timestamp": 1,
        })
        session._last_verify_request = (request, time.monotonic() - 1000)

        async def main():
            _, stop = await session.begin_verification(lambda e: None)
            await stop()

        asyncio.run(main())
        assert not any(t == "m.key.verification.ready" for t, _ in sent)
        assert session._last_verify_request is None

    def test_peer_cancel_and_no_emoji_support(self, session):
        sent = self.wire(session)

        async def main():
            result, stop = await session.begin_verification(lambda e: None)
            await self.deliver(session, self.ev("m.key.verification.request", {
                "transaction_id": "txn", "from_device": "WEB", "methods": ["m.sas.v1"], "timestamp": 1,
            }))
            await self.deliver(session, self.ev("m.key.verification.cancel", {
                "transaction_id": "txn", "code": "m.user", "reason": "User declined",
            }))
            out = result.result()
            await stop()
            return out

        assert asyncio.run(main()) == (False, "the other device cancelled: User declined")
        assert ("cancel", {"reject": True}) not in sent

        sent = self.wire(session)

        async def main2():
            result, stop = await session.begin_verification(lambda e: None)
            await self.deliver(session, self.ev("m.key.verification.request", {
                "transaction_id": "txn", "from_device": "WEB", "methods": ["m.sas.v1"], "timestamp": 1,
            }))
            session.client.key_verifications["txn"] = self.sas
            start = self.start_event()
            start.short_authentication_string = ["decimal"]
            await self.deliver(session, start)
            out = result.result()
            await stop()
            return out

        assert asyncio.run(main2()) == (False, "other device does not support emoji verification")
        assert sent[-1] == ("cancel", {"reject": True})

    def test_bare_done_without_a_verified_sas_is_rejected(self, session):
        # A homeserver or another session can send request -> done and skip the
        # SAS entirely; a bare done must never be reported as a success.
        self.wire(session)

        async def main():
            result, stop = await session.begin_verification(lambda e: None)
            await self.deliver(session, self.ev("m.key.verification.request", {
                "transaction_id": "txn", "from_device": "WEB",
                "methods": ["m.sas.v1"], "timestamp": 1,
            }))
            # self.sas.verified is False (never accepted, never mac'd).
            session.client.key_verifications["txn"] = self.sas
            await self.deliver(session, self.ev("m.key.verification.done", {
                "transaction_id": "txn",
            }))
            out = result.result()
            await stop()
            return out

        ok, msg = asyncio.run(main())
        assert ok is False
        assert "not trusting it" in msg

    def test_done_for_a_different_device_is_rejected(self, session):
        # A verified Sas on this txn whose other_olm_device is NOT the device
        # this request named (a replayed txn id) must not borrow its verified
        # state; the done is rejected.
        self.wire(session)
        self.sas.sas_accepted = True
        self.sas.mac_received = True  # sas.verified is now True
        assert self.sas.verified is True
        self.sas.other_olm_device = SimpleNamespace(user_id=ME, id="OTHER")

        async def main():
            result, stop = await session.begin_verification(lambda e: None)
            await self.deliver(session, self.ev("m.key.verification.request", {
                "transaction_id": "txn", "from_device": "WEB",
                "methods": ["m.sas.v1"], "timestamp": 1,
            }))
            session.client.key_verifications["txn"] = self.sas
            await self.deliver(session, self.ev("m.key.verification.done", {
                "transaction_id": "txn",
            }))
            out = result.result()
            await stop()
            return out

        ok, msg = asyncio.run(main())
        assert ok is False
        assert "not trusting it" in msg

    def test_handler_exception_becomes_the_outcome(self, session):
        self.wire(session)

        async def main():
            result, stop = await session.begin_verification(lambda e: None)
            await self.deliver(session, self.ev("m.key.verification.request", {
                "transaction_id": "txn", "from_device": "WEB", "methods": ["m.sas.v1"], "timestamp": 1,
            }))
            # No Sas registered for the start: on_start's commitment rewrite
            # is skipped, but accept then blows up in this fake.
            async def boom(txn):
                raise RuntimeError("nope")

            session.client.accept_key_verification = boom
            await self.deliver(session, self.start_event())
            out = result.result()
            await stop()
            return out

        assert asyncio.run(main()) == (False, "verification failed: RuntimeError: nope")


class TestSSSSHelpers:
    def test_decode_security_key_round_trip(self):
        import matrixcli.client as C

        raw = hashlib.sha256(b"storage").digest() if False else bytes(range(32))
        payload = b"\x8b\x01" + raw
        parity = 0
        for b in payload:
            parity ^= b
        payload += bytes([parity])
        BASE58 = C._BASE58
        n = int.from_bytes(payload, "big")
        enc = ""
        while n:
            n, r = divmod(n, 58)
            enc = BASE58[r] + enc
        spaced = " ".join(enc[i:i + 4] for i in range(0, len(enc), 4))
        assert C._decode_security_key(spaced) == raw
        assert C._decode_security_key(enc) == raw
        assert C._decode_security_key("not a key!") is None
        assert C._decode_security_key(enc[:-1] + BASE58[(BASE58.index(enc[-1]) + 1) % 58]) is None

    def test_ssss_encrypt_decrypt_and_key_check(self):
        import matrixcli.client as C

        key = bytes(range(32, 64))

        def encrypt(name, plaintext):
            ak, mk = C._ssss_keys(key, name)
            iv = bytes(range(16))
            ct = C._ssss_ctr(ak, iv).encrypt(plaintext)
            return {"iv": C._b64(iv), "ciphertext": C._b64(ct),
                    "mac": C._b64(hmac.new(mk, ct, hashlib.sha256).digest())}

        blob = encrypt("m.cross_signing.master", b"secret-bytes")
        assert C._ssss_decrypt(key, "m.cross_signing.master", blob) == b"secret-bytes"
        assert C._ssss_decrypt(bytes(32), "m.cross_signing.master", blob) is None
        assert C._ssss_decrypt(key, "wrong.name", blob) is None
        assert C._ssss_decrypt(key, "m.cross_signing.master", {**blob, "mac": C._b64(bytes(32))}) is None
        assert C._ssss_decrypt(key, "x", "not a dict") is None

        check = encrypt("", bytes(32))
        assert C._ssss_key_matches(key, check)
        assert not C._ssss_key_matches(bytes(32), check)
        assert C._ssss_key_matches(key, {})  # no check value: cannot disprove


def _pub(seed):
    import matrixcli.client as C

    return C._ed25519_public(seed)


class TestUnlockCrossSigning:
    """unlock_cross_signing against a synthetic secret-storage account."""

    def build(self, session, monkeypatch, *, master_seed=None, ssk_seed=None,
              tamper_master=False, recovery=None):
        import matrixcli.client as C

        master_seed = master_seed or hashlib.sha256(b"master").digest()
        ssk_seed = ssk_seed or hashlib.sha256(b"ssk").digest()
        usk_seed = hashlib.sha256(b"usk").digest()
        sample = "EsT6 Z45J sGoW 5rBW JSzw pNFt EzYW GTWZ Fgdn RNSQ ysT8 gSNF"
        storage_key = C._decode_security_key(sample)

        def enc(name, plaintext):
            ak, mk = C._ssss_keys(storage_key, name)
            iv = hashlib.sha256(name.encode() + b"iv").digest()[:16]
            ct = C._ssss_ctr(ak, iv).encrypt(plaintext)
            return {"iv": C._b64(iv), "ciphertext": C._b64(ct),
                    "mac": C._b64(hmac.new(mk, ct, hashlib.sha256).digest())}

        key_id = "KEYID"
        check = enc("", bytes(32))
        account_data = {
            "m.secret_storage.default_key": {"key": key_id},
            f"m.secret_storage.key.{key_id}": {
                "algorithm": "m.secret_storage.v1.aes-hmac-sha2",
                "iv": check["iv"], "mac": check["mac"],
            },
            "m.cross_signing.master": {"encrypted": {key_id: enc("m.cross_signing.master", C._b64(master_seed).encode())}},
            "m.cross_signing.self_signing": {"encrypted": {key_id: enc("m.cross_signing.self_signing", C._b64(ssk_seed).encode())}},
            "m.cross_signing.user_signing": {"encrypted": {key_id: enc("m.cross_signing.user_signing", C._b64(usk_seed).encode())}},
        }
        published_master = _pub(hashlib.sha256(b"someone else").digest()) if tamper_master else _pub(master_seed)
        device_obj = {"user_id": ME, "device_id": "CLI",
                      "keys": {"ed25519:CLI": "FP", "curve25519:CLI": "C"},
                      "signatures": {ME: {"ed25519:CLI": "selfsig"}}}
        keys_query = {
            "master_keys": {ME: {"user_id": ME, "usage": ["master"], "keys": {f"ed25519:{published_master}": published_master}}},
            "self_signing_keys": {ME: {"user_id": ME, "usage": ["self_signing"], "keys": {f"ed25519:{_pub(ssk_seed)}": _pub(ssk_seed)}}},
            "device_keys": {ME: {"CLI": device_obj}},
        }
        uploaded = {}

        async def fake_get_json(method, path, body=None):
            if "/account_data/" in path:
                from urllib.parse import unquote
                name = unquote(path.split("/account_data/")[1])
                return account_data.get(name)
            if path.endswith("/keys/query"):
                return keys_query
            if path.endswith("/signatures/upload"):
                uploaded["body"] = body
                return {"failures": {}}
            raise AssertionError(path)

        monkeypatch.setattr(session, "_get_json", fake_get_json)
        session.client = SimpleNamespace(device_id="CLI")
        session.cfg.secrets._keyring_ok = False  # deterministic; no real keyring
        return sample, master_seed, ssk_seed, device_obj, uploaded

    def test_happy_path_signs_and_pins(self, session, monkeypatch):
        import vodozemac
        from nio.api import Api

        sample, master_seed, ssk_seed, device_obj, uploaded = self.build(session, monkeypatch)
        saved = {}
        monkeypatch.setattr(session.cfg, "save_cross_signing",
                            lambda seeds: saved.update(seeds) or True)
        ok, msg = asyncio.run(session.unlock_cross_signing(sample))
        assert ok, msg
        assert saved  # persisted the seeds it just decrypted
        ssk_pub = _pub(ssk_seed)
        sig = uploaded["body"][ME]["CLI"]["signatures"][ME][f"ed25519:{ssk_pub}"]
        body = {k: v for k, v in device_obj.items() if k not in ("signatures", "unsigned")}
        vodozemac.Ed25519PublicKey.from_base64(ssk_pub).verify_signature(
            Api.to_canonical_json(body).encode(),
            vodozemac.Ed25519Signature.from_base64(sig),
        )
        assert uploaded["body"][ME]["CLI"]["signatures"][ME]["ed25519:CLI"] == "selfsig"
        assert session.state["master_keys"][ME] == _pub(master_seed)
        assert set(session._cross_signing) == {
            "m.cross_signing.master", "m.cross_signing.self_signing",
            "m.cross_signing.user_signing",
        }

    def test_wrong_key_rejected_before_any_upload(self, session, monkeypatch):
        sample, *_rest, uploaded = self.build(session, monkeypatch)
        ok, msg = asyncio.run(session.unlock_cross_signing(sample[:-1] + "Z"))
        assert not ok and "Security Key" in msg
        assert uploaded == {}

    def test_master_mismatch_refuses(self, session, monkeypatch):
        sample, *_rest, uploaded = self.build(session, monkeypatch, tamper_master=True)
        ok, msg = asyncio.run(session.unlock_cross_signing(sample))
        assert not ok and "master key" in msg
        assert uploaded == {}

    def test_blank_input(self, session, monkeypatch):
        self.build(session, monkeypatch)
        assert asyncio.run(session.unlock_cross_signing("   "))[0] is False

    def test_no_secret_storage(self, session, monkeypatch):
        async def fake(method, path, body=None):
            return None

        monkeypatch.setattr(session, "_get_json", fake)
        session.client = SimpleNamespace(device_id="CLI")
        ok, msg = asyncio.run(session.unlock_cross_signing("EsTx whatever"))
        assert not ok and "secret" in msg.lower()

    def test_security_phrase_via_pbkdf2(self, session, monkeypatch):
        import matrixcli.client as C

        phrase = "correct horse battery staple"
        salt = "somesalt"
        iterations = 1000
        storage_key = hashlib.pbkdf2_hmac("sha512", phrase.encode(), salt.encode(), iterations, dklen=32)
        master_seed = hashlib.sha256(b"m").digest()
        ssk_seed = hashlib.sha256(b"s").digest()
        usk_seed = hashlib.sha256(b"u").digest()

        def enc(name, plaintext):
            ak, mk = C._ssss_keys(storage_key, name)
            iv = hashlib.sha256(name.encode()).digest()[:16]
            ct = C._ssss_ctr(ak, iv).encrypt(plaintext)
            return {"iv": C._b64(iv), "ciphertext": C._b64(ct),
                    "mac": C._b64(hmac.new(mk, ct, hashlib.sha256).digest())}

        key_id = "K"
        check = enc("", bytes(32))
        account_data = {
            "m.secret_storage.default_key": {"key": key_id},
            f"m.secret_storage.key.{key_id}": {
                "algorithm": "m.secret_storage.v1.aes-hmac-sha2",
                "iv": check["iv"], "mac": check["mac"],
                "passphrase": {"algorithm": "m.pbkdf2", "salt": salt, "iterations": iterations},
            },
            "m.cross_signing.master": {"encrypted": {key_id: enc("m.cross_signing.master", C._b64(master_seed).encode())}},
            "m.cross_signing.self_signing": {"encrypted": {key_id: enc("m.cross_signing.self_signing", C._b64(ssk_seed).encode())}},
            "m.cross_signing.user_signing": {"encrypted": {key_id: enc("m.cross_signing.user_signing", C._b64(usk_seed).encode())}},
        }
        device_obj = {"user_id": ME, "device_id": "CLI", "keys": {"ed25519:CLI": "FP"}, "signatures": {}}
        keys_query = {
            "master_keys": {ME: {"keys": {f"ed25519:{_pub(master_seed)}": _pub(master_seed)}}},
            "self_signing_keys": {ME: {"keys": {f"ed25519:{_pub(ssk_seed)}": _pub(ssk_seed)}}},
            "device_keys": {ME: {"CLI": device_obj}},
        }
        uploaded = {}

        async def fake(method, path, body=None):
            if "/account_data/" in path:
                from urllib.parse import unquote
                return account_data.get(unquote(path.split("/account_data/")[1]))
            if path.endswith("/keys/query"):
                return keys_query
            if path.endswith("/signatures/upload"):
                uploaded["body"] = body
                return {"failures": {}}

        monkeypatch.setattr(session, "_get_json", fake)
        session.client = SimpleNamespace(device_id="CLI")
        ok, msg = asyncio.run(session.unlock_cross_signing(phrase))
        assert ok, msg
        assert uploaded["body"][ME]["CLI"]["signatures"][ME]


class TestCrossSignPeer:
    def wire(self, session, monkeypatch, published_fp="PEERFP"):
        import matrixcli.client as C

        ssk_seed = hashlib.sha256(b"ssk").digest()
        session._cross_signing = {"m.cross_signing.self_signing": ssk_seed}
        session.cfg = replace(session.cfg)  # keep, just ensure user id
        peer_obj = {"user_id": ME, "device_id": "PEER",
                    "keys": {"ed25519:PEER": published_fp, "curve25519:PEER": "c"},
                    "signatures": {ME: {"ed25519:PEER": "peerself"}}}
        captured = {}

        async def fake(method, path, body=None):
            if path.endswith("/keys/query"):
                return {"device_keys": {ME: {"PEER": peer_obj}}}
            if path.endswith("/signatures/upload"):
                captured["body"] = body
                return {"failures": {}}

        monkeypatch.setattr(session, "_get_json", fake)
        return ssk_seed, peer_obj, captured

    def test_signs_when_fingerprint_matches(self, session, monkeypatch):
        import vodozemac
        from nio.api import Api

        ssk_seed, peer_obj, captured = self.wire(session, monkeypatch)
        olm = SimpleNamespace(id="PEER", ed25519="PEERFP")
        assert asyncio.run(session._cross_sign_peer(olm)) is True
        ssk_pub = _pub(ssk_seed)
        sig = captured["body"][ME]["PEER"]["signatures"][ME][f"ed25519:{ssk_pub}"]
        body = {k: v for k, v in peer_obj.items() if k not in ("signatures", "unsigned")}
        vodozemac.Ed25519PublicKey.from_base64(ssk_pub).verify_signature(
            Api.to_canonical_json(body).encode(),
            vodozemac.Ed25519Signature.from_base64(sig),
        )

    def test_refuses_on_fingerprint_mismatch(self, session, monkeypatch):
        _ssk, _peer, captured = self.wire(session, monkeypatch, published_fp="OTHER")
        olm = SimpleNamespace(id="PEER", ed25519="PEERFP")
        assert asyncio.run(session._cross_sign_peer(olm)) is False
        assert captured == {}

    def test_no_keys_no_sign(self, session, monkeypatch):
        session._cross_signing = {}
        olm = SimpleNamespace(id="PEER", ed25519="PEERFP")
        assert asyncio.run(session._cross_sign_peer(olm)) is False


class TestInitiatorSAS:
    """The full initiator<->responder SAS between two real nio olm machines,
    driven in-process with the to-device messages handed across by hand."""

    def two_clients(self):
        import tempfile
        from nio import AsyncClient, AsyncClientConfig
        from nio.crypto import OlmDevice
        import matrixcli.client as C
        from matrixcli.config import Config

        def make(device_id):
            d = tempfile.mkdtemp()
            cfg = Config(homeserver="https://hs", user_id=ME, device_name="t", room="",
                         keychain_service="s", store_path=Path(d),
                         state_path=Path(d) / "state.json", config_path=Path(d) / "c.ini")
            sess = C.MatrixSession.__new__(C.MatrixSession)
            sess.cfg = cfg
            sess.state = {}
            sess._cross_signing = {}
            sess._last_verify_request = None
            client = AsyncClient(homeserver="https://hs", user=ME, device_id=device_id,
                                 store_path=d, config=AsyncClientConfig(store_sync_tokens=False))
            client.restore_login(ME, device_id, "tok" + device_id)
            sess.client = client
            return sess

        A, B = make("AAAAA"), make("BBBBB")

        def olm_device(client):
            ik = client.olm.account.identity_keys
            return OlmDevice(ME, client.device_id,
                             {"ed25519": ik["ed25519"], "curve25519": ik["curve25519"]})

        A.client.olm.device_store.add(olm_device(B.client))
        B.client.olm.device_store.add(olm_device(A.client))

        async def noquery():
            return SimpleNamespace()

        A.client.keys_query = noquery
        B.client.keys_query = noquery
        return A, B

    def drive(self, A, B, answerA=True, answerB=True):
        from nio.events.to_device import ToDeviceEvent

        queues = {A.client: asyncio.Queue(), B.client: asyncio.Queue()}
        other = {A.client: B.client, B.client: A.client}

        def wrap(client):
            async def to_device(msg, tx_id=None):
                await queues[other[client]].put(msg)
                return SimpleNamespace()
            client.to_device = to_device

        wrap(A.client)
        wrap(B.client)
        shown = {}

        def confirmer(tag, ans):
            async def confirm(emoji):
                shown[tag] = [n for _, n in emoji]
                return ans
            return confirm

        async def main():
            resB, stopB = await B.begin_verification(confirmer("B", answerB), None)
            resA, stopA = await A.begin_verification(confirmer("A", answerA), None, initiate="BBBBB")
            for _ in range(400):
                if resA.done() and resB.done():
                    break
                moved = False
                for client in (A.client, B.client):
                    while not queues[client].empty():
                        msg = await queues[client].get()
                        ev = ToDeviceEvent.parse_event(
                            {"type": msg.type, "sender": ME, "content": msg.content}
                        )
                        ev = client._handle_decrypt_to_device(ev) or ev
                        await client._on_to_device(ev)
                        moved = True
                await asyncio.sleep(0)
                if not moved:
                    await asyncio.sleep(0.005)
            await stopA()
            await stopB()
            return resA.result(), resB.result(), shown

        return asyncio.run(main())

    def test_both_sides_verify_with_matching_emoji(self):
        A, B = self.two_clients()
        resA, resB, shown = self.drive(A, B)
        assert resA[0] and resB[0]
        assert shown["A"] == shown["B"] and len(shown["A"]) == 7
        assert A.client.olm.device_store[ME]["BBBBB"].verified
        assert B.client.olm.device_store[ME]["AAAAA"].verified

    def test_mismatch_on_one_side_cancels_both(self):
        A, B = self.two_clients()
        resA, resB, shown = self.drive(A, B, answerB=False)
        assert not resA[0] and not resB[0]
        assert not A.client.olm.device_store[ME]["BBBBB"].verified

    def test_no_keys_means_no_identity_pin(self):
        A, B = self.two_clients()
        resA, resB, shown = self.drive(A, B)
        assert resA[0] and resB[0]
        # Neither side holds the master key, so neither can vouch for the
        # identity: the mac carries only device keys, nothing gets pinned.
        assert not (A.state.get("master_keys") or {})
        assert not (B.state.get("master_keys") or {})

    def test_holder_of_the_master_key_confirms_identity_on_the_peer(self):
        import matrixcli.client as C

        A, B = self.two_clients()
        master_seed = hashlib.sha256(b"the-master").digest()
        A._cross_signing = {"m.cross_signing.master": master_seed}
        resA, resB, shown = self.drive(A, B)
        assert resA[0] and resB[0]
        # A included the master key in its mac, so B pinned the identity from
        # the emoji compare alone; A pinned nothing (B holds no keys).
        assert B.state["master_keys"][ME] == C._ed25519_public(master_seed)
        assert not (A.state.get("master_keys") or {})


class TestMacWithMaster:
    def test_adds_a_verifiable_master_entry_the_reader_recovers(self):
        import vodozemac
        import matrixcli.client as C
        from nio import ToDeviceMessage

        sender = vodozemac.Sas()
        receiver = vodozemac.Sas()
        est_send = sender.diffie_hellman(receiver.public_key)
        est_recv = receiver.diffie_hellman(sender.public_key)
        master_pub = C._ed25519_public(hashlib.sha256(b"m").digest())

        send_sas = SimpleNamespace(
            own_user=ME, own_device="A",
            other_olm_device=SimpleNamespace(user_id=ME, id="B"),
            transaction_id="txn", established_sas=est_send,
        )
        info = f"MATRIX_KEY_VERIFICATION_MAC{ME}A{ME}Btxn"

        def original():
            device_id = "ed25519:A"
            return ToDeviceMessage("m.key.verification.mac", ME, "B", {
                "mac": {device_id: est_send.calculate_mac("Afp", info + device_id)},
                "keys": est_send.calculate_mac("ed25519:A", info + "KEY_IDS"),
                "transaction_id": "txn",
            })

        send_sas.get_mac = original
        msg = C._mac_with_master(send_sas, master_pub)()
        mac = msg.content["mac"]
        assert f"ed25519:{master_pub}" in mac and "ed25519:A" in mac
        # `keys` now covers both ids, sorted.
        assert msg.content["keys"] == est_send.calculate_mac(
            ",".join(sorted(mac)), info + "KEY_IDS"
        )
        # The receiver (other perspective, same shared secret) recovers the
        # master key from the mac.
        recv_sas = SimpleNamespace(
            verified=True,
            other_olm_device=SimpleNamespace(user_id=ME, id="A"),
            own_user=ME, own_device="B", transaction_id="txn",
            established_sas=est_recv,
        )
        event = SimpleNamespace(mac=mac)
        assert C._master_key_from_mac(recv_sas, event) == master_pub


class TestSessionLoadsPersistedKeys:
    def test_init_populates_cross_signing_from_config(self, cfg, monkeypatch):
        from matrixcli.config import Config
        from matrixcli.client import MatrixSession

        seeds = {"m.cross_signing.self_signing": bytes(range(32))}
        monkeypatch.setattr(Config, "load_token", lambda self: None)
        monkeypatch.setattr(Config, "get_or_create_store_key", lambda self: "k")
        monkeypatch.setattr(Config, "load_cross_signing", lambda self: seeds)
        sess = MatrixSession(cfg)
        assert sess._cross_signing == seeds


def encrypted_event(event_id, sender, ts, relates=None, room_id="!a:hs"):
    """An m.room.encrypted wrapper nio parses as a MegolmEvent (what it hands
    event callbacks when it cannot decrypt). relates sets the cleartext
    m.relates_to carried on the wrapper."""
    content = {
        "algorithm": "m.megolm.v1.aes-sha2",
        "ciphertext": "xxx",
        "device_id": "DEV",
        "sender_key": "k",
        "session_id": "s",
    }
    if relates:
        content["m.relates_to"] = relates
    return Event.parse_event(
        {
            "type": "m.room.encrypted",
            "event_id": event_id,
            "sender": sender,
            "origin_server_ts": ts,
            "room_id": room_id,
            "content": content,
        }
    )


class TestOnUndecryptable:
    def test_live_undecryptable_appends_one_placeholder(self, session, fake_room):
        room = fake_room("!a:hs")
        session.client.rooms["!a:hs"] = room
        ev = encrypted_event("$enc", ALICE, 100)
        asyncio.run(session._on_undecryptable(room, ev))
        tl = session.timelines["!a:hs"]
        assert [m.event_id for m in tl] == ["$enc"]
        assert tl[0].body.startswith("[encrypted")
        assert session.last_event_id["!a:hs"] == "$enc"
        assert session.state["last_event_ts"]["!a:hs"] == 100
        # A redelivery of the same id does not duplicate the row.
        asyncio.run(session._on_undecryptable(room, ev))
        assert [m.event_id for m in tl] == ["$enc"]

    def test_live_undecryptable_does_not_overwrite_a_healed_row(
        self, session, fake_room
    ):
        # A refetch already turned the placeholder readable; a late MegolmEvent
        # for the same id must not stamp the no-key text back over it.
        room = fake_room("!a:hs")
        session.client.rooms["!a:hs"] = room
        session.timelines["!a:hs"].append(
            Message(sender=ALICE, sender_name="A", body="hello", ts=100, event_id="$enc")
        )
        asyncio.run(session._on_undecryptable(room, encrypted_event("$enc", ALICE, 100)))
        assert [m.body for m in session.timelines["!a:hs"]] == ["hello"]

    def test_live_readable_copy_heals_a_cached_placeholder(self, session, fake_room):
        # A no-key placeholder sits in the window; a readable live copy of the
        # same event arrives and must replace it. The mirror of the test above.
        room = fake_room("!a:hs")
        session.client.rooms["!a:hs"] = room
        session.timelines["!a:hs"].append(
            Message(sender=ALICE, sender_name="A",
                    body="[encrypted: no key for this message]", ts=100,
                    event_id="$enc", undecryptable=True)
        )
        asyncio.run(session._on_message(room, text_event("$enc", ALICE, 100, "secret")))
        rows = session.timelines["!a:hs"]
        assert [(m.event_id, m.body) for m in rows] == [("$enc", "secret")]
        assert rows[0].undecryptable is False

    def test_live_encrypted_reaction_notes_the_vote_with_no_row(
        self, session, fake_room
    ):
        room = fake_room("!a:hs")
        session.client.rooms["!a:hs"] = room
        ev = encrypted_event(
            "$r", ALICE, 100,
            relates={"rel_type": "m.annotation", "event_id": "$m", "key": "👍"},
        )
        asyncio.run(session._on_undecryptable(room, ev))
        assert list(session.timelines["!a:hs"]) == []
        assert session.reaction_summary("!a:hs", "$m") == [("👍", 1)]
        assert session.last_event_id["!a:hs"] == "$r"


class TestOnRoomKey:
    def test_room_key_flags_a_room_holding_a_placeholder(self, session):
        session.timelines["!a:hs"].append(
            Message(
                sender=ALICE, sender_name="A",
                body="[encrypted: no key for this message]", ts=1, event_id="$nokey",
                undecryptable=True,
            )
        )
        session.history_loaded.add("!a:hs")
        asyncio.run(session._on_room_key(SimpleNamespace(room_id="!a:hs")))
        assert "!a:hs" in session._refetch_rooms
        assert "!a:hs" in session.archive_stale
        assert "!a:hs" in session._heal_refetch
        assert "!a:hs" not in session.history_loaded
        assert session.gap_gen.get("!a:hs", 0) > 0

    def test_room_key_flags_a_placeholder_held_only_in_the_archive(self, session):
        session.archives["!a:hs"] = {
            "$anokey": Message(
                sender=ALICE, sender_name="A",
                body="[encrypted: no key for this message]", ts=1, event_id="$anokey",
                undecryptable=True,
            )
        }
        asyncio.run(session._on_room_key(SimpleNamespace(room_id="!a:hs")))
        assert "!a:hs" in session._refetch_rooms
        assert "!a:hs" in session.archive_stale

    def test_room_key_leaves_a_room_without_placeholder_untouched(self, session):
        session.timelines["!b:hs"].append(
            Message(sender=ALICE, sender_name="A", body="hi", ts=1, event_id="$ok")
        )
        session.history_loaded.add("!b:hs")
        asyncio.run(session._on_room_key(SimpleNamespace(room_id="!b:hs")))
        assert "!b:hs" not in session._refetch_rooms
        assert "!b:hs" not in session.archive_stale
        assert "!b:hs" not in session._heal_refetch
        assert "!b:hs" in session.history_loaded
        assert session.gap_gen.get("!b:hs", 0) == 0

    def test_room_key_handler_swallows_an_error(self, session):
        # Registered WITHOUT nio's guarded() wrapper, so a raise would abort
        # _handle_sync after the token was saved and silently drop that sync's
        # timeline. The body must not propagate. A list room_id makes the first
        # dict .get() raise TypeError (unhashable), standing in for any throw.
        asyncio.run(session._on_room_key(SimpleNamespace(room_id=["!bad:hs"])))
        # No placeholder room was flagged on the way to the error either.
        assert session._refetch_rooms == set()

    def test_room_key_archive_placeholder_clears_deep_walk_bookkeeping(self, session):
        # An archive-only placeholder below the head chunk never heals from
        # archive_stale alone: _backfill's recover walk stops at the first
        # all-known chunk. archive_done and the depth token must be cleared too
        # so the walk restarts from the head (mirrors import_keys).
        session.archives["!a:hs"] = {
            "$anokey": Message(
                sender=ALICE, sender_name="A",
                body="[encrypted: no key for this message]", ts=1,
                event_id="$anokey", undecryptable=True,
            )
        }
        session.archive_done.add("!a:hs")
        session.archive_tokens["!a:hs"] = "deep"
        asyncio.run(session._on_room_key(SimpleNamespace(room_id="!a:hs")))
        assert "!a:hs" in session.archive_stale
        assert "!a:hs" not in session.archive_done
        assert "!a:hs" not in session.archive_tokens

    def test_room_key_matching_session_heals_the_placeholder(self, session):
        # The arriving key's Megolm session matches a cached placeholder's, so
        # it can unlock cached content: flag the refetch and (archive hole)
        # clear the deep-walk bookkeeping.
        session.timelines["!a:hs"].append(
            Message(
                sender=ALICE, sender_name="A",
                body="[encrypted: no key for this message]", ts=1,
                event_id="$nokey", undecryptable=True, session_id="sess-A",
            )
        )
        session.archives["!a:hs"] = {
            "$anokey": Message(
                sender=ALICE, sender_name="A",
                body="[encrypted: no key for this message]", ts=2,
                event_id="$anokey", undecryptable=True, session_id="sess-A",
            )
        }
        session.archive_done.add("!a:hs")
        session.archive_tokens["!a:hs"] = "deep"
        session.history_loaded.add("!a:hs")
        asyncio.run(session._on_room_key(
            SimpleNamespace(room_id="!a:hs", session_id="sess-A")
        ))
        assert "!a:hs" in session._refetch_rooms
        assert "!a:hs" in session.archive_stale
        assert "!a:hs" in session._heal_refetch
        assert "!a:hs" not in session.history_loaded
        assert session.gap_gen.get("!a:hs", 0) > 0
        assert "!a:hs" not in session.archive_done
        assert "!a:hs" not in session.archive_tokens

    def test_room_key_for_an_unmatched_session_touches_nothing(self, session):
        # The key is for a different session than the placeholder waits on: a
        # direct m.room_key only decrypts from its own session onward, so
        # nothing cached heals and no futile head-to-start re-walk is kicked off.
        session.timelines["!a:hs"].append(
            Message(
                sender=ALICE, sender_name="A",
                body="[encrypted: no key for this message]", ts=1,
                event_id="$nokey", undecryptable=True, session_id="sess-A",
            )
        )
        session.archives["!a:hs"] = {
            "$anokey": Message(
                sender=ALICE, sender_name="A",
                body="[encrypted: no key for this message]", ts=2,
                event_id="$anokey", undecryptable=True, session_id="sess-A",
            )
        }
        session.archive_done.add("!a:hs")
        session.archive_tokens["!a:hs"] = "deep"
        session.history_loaded.add("!a:hs")
        asyncio.run(session._on_room_key(
            SimpleNamespace(room_id="!a:hs", session_id="sess-OTHER")
        ))
        assert "!a:hs" not in session._refetch_rooms
        assert "!a:hs" not in session.archive_stale
        assert "!a:hs" not in session._heal_refetch
        assert "!a:hs" in session.history_loaded
        assert session.gap_gen.get("!a:hs", 0) == 0
        # The archive bookkeeping is untouched: no re-walk.
        assert "!a:hs" in session.archive_done
        assert session.archive_tokens.get("!a:hs") == "deep"


class TestVerifyInteractiveRecordsTimestamps:
    def test_records_and_persists_a_quiet_room_message(self, session, cfg):
        # The --verify sync loop advances the stored token; it must record what
        # it consumes so the next launch does not resume past an unread message.
        state = {}

        async def fake_begin(confirm, announce=None):
            result = asyncio.get_running_loop().create_future()
            state["result"] = result

            async def stop():
                return None

            return result, stop

        session.begin_verification = fake_begin

        resp = SimpleNamespace(
            rooms=SimpleNamespace(
                join={
                    "!a:hs": SimpleNamespace(
                        timeline=SimpleNamespace(
                            limited=False,
                            events=[
                                SimpleNamespace(server_timestamp=777, event_id="$new")
                            ],
                        )
                    )
                },
                leave={},
            ),
            to_device_events=[],
        )

        async def fake_sync(timeout=0):
            # End the handshake so the loop exits right after recording this.
            state["result"].set_result((True, "verified"))
            return resp

        session.client.sync = fake_sync

        out = asyncio.run(session.verify_interactive(lambda emoji: True))
        assert out == "verified"
        assert session.state["last_event_ts"]["!a:hs"] == 777
        assert session.last_event_id["!a:hs"] == "$new"
        # Persisted: a subsequent launch reads the recorded recency back.
        assert cfg.load_state()["last_event_ts"]["!a:hs"] == 777

    def test_does_not_force_save_itself(self, session):
        # The finally used to _save_timelines(force=True), racing a threaded
        # _maybe_save_timelines write already in flight on the same pid-named
        # tmp file. The caller (app._run_verify) awaits close(), which drains
        # that write and flushes the dirty cache, so verify_interactive must not
        # save on its own.
        state = {}

        async def fake_begin(confirm, announce=None):
            result = asyncio.get_running_loop().create_future()
            state["result"] = result

            async def stop():
                return None

            return result, stop

        session.begin_verification = fake_begin
        saves = []
        session._save_timelines = lambda force=False: saves.append(force)

        async def fake_sync(timeout=0):
            state["result"].set_result((True, "verified"))
            return SimpleNamespace(
                rooms=SimpleNamespace(join={}, leave={}), to_device_events=[]
            )

        session.client.sync = fake_sync
        out = asyncio.run(session.verify_interactive(lambda emoji: True))
        assert out == "verified"
        assert saves == []
