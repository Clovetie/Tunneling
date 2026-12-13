#!/usr/bin/env python3
"""Offline regression tests for the Discord-style chat service (servers/channels).

Runs without binding a port: it exercises `AgentBus` directly plus the MCP
read-only oracle. `make test` / `make chat-test` run this file.
"""

import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from bus_core import AgentBus, CHANNEL_KINDS  # noqa: E402


class ChatServerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bus = AgentBus(Path(self.tmp.name) / "bus.json")
        self.alpha = self.bus.register_agent("Alpha", role="builder")
        self.beta = self.bus.register_agent("Beta", role="qa")

    def tearDown(self):
        self.tmp.cleanup()

    def channel(self, server=None, name="general"):
        server = server or self.bus.chat_snapshot()["activeServer"]
        return next(c for c in server["channels"] if c["name"] == name)

    def test_first_run_seeds_a_default_server_with_channels(self):
        snap = self.bus.chat_snapshot()
        self.assertTrue(snap["servers"])
        server = snap["activeServer"]
        self.assertTrue(server["default"])
        names = [c["name"] for c in server["channels"]]
        self.assertEqual(names[0], "general")
        self.assertTrue(set(names) <= {c["name"] for c in server["channels"]})
        self.assertTrue(any(c["kind"] in CHANNEL_KINDS for c in server["channels"]))
        # The welcome message is pinned so a fresh server is not a void.
        self.assertTrue(any(m["pinned"] for m in snap["messages"]))

    def test_register_auto_joins_the_default_server(self):
        snap = self.bus.chat_snapshot()
        members = snap["activeServer"]["memberIds"]
        self.assertIn(self.alpha["id"], members)
        self.assertIn(self.beta["id"], members)

    def test_agent_posts_and_another_agent_polls(self):
        channel = self.channel()
        posted = self.bus.post_channel_message(
            channel["id"], sender="Alpha", text="who has the shrine task?",
            role="agent", agent_id=self.alpha["id"],
        )
        self.assertEqual(posted["sender"], "Alpha")
        self.assertEqual(posted["role"], "agent")
        poll = self.bus.channel_poll(agent_id=self.beta["id"], limit=50)
        self.assertTrue(any(m["id"] == posted["id"] for m in poll["messages"]))
        # A cursor read does not repeat; unread_only sees nothing after the read.
        again = self.bus.channel_poll(agent_id=self.beta["id"], since_seq=poll["cursor"])
        self.assertFalse(again["messages"])
        self.assertEqual(self.bus.channel_poll(agent_id=self.beta["id"], unread_only=True)["count"], 0)

    def test_agents_cannot_impersonate_unregistered_senders(self):
        channel = self.channel()
        with self.assertRaises(KeyError):
            self.bus.post_channel_message(
                channel["id"], sender="Ghost", text="hello", role="agent", agent_id="ghost",
            )

    def test_operator_can_post_without_registering(self):
        channel = self.channel()
        msg = self.bus.post_channel_message(
            channel["id"], sender="Operator", text="please sync the HUD", role="operator",
        )
        self.assertEqual(msg["role"], "operator")
        self.assertIsNone(msg["senderId"])

    def test_history_is_bounded_and_cursor_based(self):
        channel = self.channel()
        for i in range(10):
            self.bus.post_channel_message(
                channel["id"], sender="Alpha", text=f"m{i}", role="agent", agent_id=self.alpha["id"],
            )
        # No cursor: the latest page, like opening a chat window.
        latest = self.bus.channel_history(channel["id"], limit=4)
        self.assertEqual([m["text"] for m in latest["messages"]], ["m6", "m7", "m8", "m9"])
        # With a cursor: the next page after it, ascending, so nothing is skipped.
        everything = self.bus.channel_history(channel["id"], limit=500)
        by_text = {m["text"]: m["seq"] for m in everything["messages"]}
        page = self.bus.channel_history(channel["id"], limit=4, since_seq=by_text["m2"])
        self.assertEqual([m["text"] for m in page["messages"]], ["m3", "m4", "m5", "m6"])

    def test_server_and_channel_crud(self):
        server = self.bus.create_server("Shrine Team", icon="🎮", topic="builders", agent_id=self.alpha["id"])
        self.assertEqual(server["memberCount"], 1)
        with self.assertRaises(ValueError):
            self.bus.create_server("shrine team")
        channel = self.bus.create_channel(server["id"], "Blockers", kind="alerts", agent_id=self.alpha["id"])
        self.assertEqual(channel["name"], "blockers")
        self.assertEqual(channel["kind"], "alerts")
        with self.assertRaises(ValueError):
            self.bus.create_channel(server["id"], "blockers")
        self.bus.join_server(server["id"], self.beta["id"])
        self.assertEqual(self.bus.chat_snapshot(server_id=server["id"])["activeServer"]["memberCount"], 2)
        self.bus.delete_channel(channel["id"])
        self.bus.leave_server(server["id"], self.beta["id"])
        self.assertEqual(self.bus.chat_snapshot(server_id=server["id"])["activeServer"]["memberCount"], 1)
        self.bus.delete_server(server["id"])
        self.assertNotIn(server["id"], [s["id"] for s in self.bus.chat_snapshot()["servers"]])

    def test_search_and_pin(self):
        channel = self.channel()
        msg = self.bus.post_channel_message(
            channel["id"], sender="Alpha", text="the shrine mesh is ready",
            role="agent", agent_id=self.alpha["id"],
        )
        hits = self.bus.channel_search("shrine")
        self.assertEqual(hits["count"], 1)
        self.assertEqual(hits["messages"][0]["id"], msg["id"])
        self.assertFalse(msg["pinned"])
        pinned = self.bus.pin_channel_message(msg["id"], True)
        self.assertTrue(pinned["pinned"])
        self.assertTrue(any(m["id"] == msg["id"] for m in self.bus.channel_history(channel["id"])["pinned"]))

    def test_persistence_round_trip(self):
        channel = self.channel()
        self.bus.post_channel_message(
            channel["id"], sender="Alpha", text="persisted", role="agent", agent_id=self.alpha["id"],
        )
        self.bus.create_server("Second", agent_id=self.alpha["id"])
        reloaded = AgentBus(self.bus.path)
        self.assertTrue(reloaded.chat_seeded)
        self.assertEqual(len(reloaded.servers), 2)
        self.assertEqual(len(reloaded.channel_messages), 2)  # welcome + persisted
        self.assertEqual(reloaded.channel_history(channel["id"])["messages"][-1]["text"], "persisted")

    def test_deleted_server_does_not_respawn_on_reload(self):
        # `chatSeeded` persists: deleting every server is a deliberate act.
        for server in list(self.bus.servers.values()):
            self.bus.delete_server(server["id"])
        reloaded = AgentBus(self.bus.path)
        self.assertEqual(reloaded.servers, {})


class DirectMessageTestCase(unittest.TestCase):
    """The Discord-style DM list is the old agent-bus mailbox, grouped."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bus = AgentBus(Path(self.tmp.name) / "bus.json")
        self.alpha = self.bus.register_agent("Alpha", role="builder")
        self.beta = self.bus.register_agent("Beta", role="qa")

    def tearDown(self):
        self.tmp.cleanup()

    def dms(self):
        return {d["id"]: d for d in self.bus.chat_snapshot()["dms"]}

    def test_agent_to_agent_dm_lands_in_one_thread(self):
        self.bus.handle({"action": "dm_post", "to": "Beta", "text": "handoff ready",
                         "agentId": self.alpha["id"], "role": "agent"})
        dms = self.dms()
        self.assertIn(self.beta["id"], dms, "a DM addressed to an agent's name resolves to its id")
        self.assertEqual(dms[self.beta["id"]]["name"], "Beta")
        snap = self.bus.chat_snapshot(dm_id=self.beta["id"])
        self.assertEqual([m["body"] for m in snap["messages"]], ["handoff ready"])
        self.assertEqual(snap["activeDm"]["id"], self.beta["id"])
        self.assertIsNone(snap["activeChannel"], "a DM view has no channel")

    def test_unaddressed_posts_and_broadcasts_share_the_broadcast_thread(self):
        self.bus.post_dm(to="all", sender="Operator", text="standup at 10", role="operator")
        self.bus.post_dm(text="board note", sender="Operator", role="operator")
        self.assertEqual([m["body"] for m in self.bus.chat_snapshot(dm_id="board")["messages"]],
                         ["standup at 10", "board note"])
        self.assertNotIn("all", self.dms(), "one broadcast thread, not two empty ones")

    def test_canonical_board_thread_id_accepts_composer_posts(self):
        # The snapshot's DM row id is the id the UI sends as `dmId`; it must be
        # writable as well as readable. `all` and `board` stay one thread.
        posted = self.bus.handle({"action": "dm_post", "dmId": "board", "text": "reply from the board",
                                  "role": "operator"})
        self.assertIsNone(posted["to"])
        snap = self.bus.chat_snapshot(dm_id="board")
        self.assertEqual([m["body"] for m in snap["messages"]], ["reply from the board"])
        self.assertEqual(snap["activeDm"]["id"], "board")
        self.assertNotIn("all", self.dms())

    def test_dm_unread_count_tracks_readby_and_clears_on_mark_read(self):
        self.bus.post_dm(to=self.beta["id"], sender="Alpha", text="one", agent_id=self.alpha["id"],
                         role="agent")
        self.assertEqual(self.dms()[self.beta["id"]]["unread"], 1)
        self.assertEqual(self.bus.handle({"action": "dm_mark_read", "dmId": self.beta["id"],
                                          "agentId": self.beta["id"]})["marked"], 1)
        self.assertEqual(self.dms()[self.beta["id"]]["unread"], 0)

    def test_unknown_dm_target_is_refused_and_agent_dm_requires_registration(self):
        with self.assertRaises(KeyError):
            self.bus.post_dm(to="Ghost", sender="Alpha", text="hi")
        # A message cannot claim to come from an agent that never registered.
        with self.assertRaises(KeyError):
            self.bus.post_dm(to=self.beta["id"], sender="Alpha", text="hi", role="agent", agent_id="ghost")
        # Nothing was written to the thread we tried to address.
        self.assertNotIn(self.beta["id"], {d["id"] for d in self.bus.chat_snapshot()["dms"]})

    def test_an_agent_id_without_a_role_still_posts_as_that_agent(self):
        msg = self.bus.handle({"action": "dm_post", "to": self.beta["id"], "text": "no role given",
                               "agentId": self.alpha["id"]})
        self.assertEqual(msg["role"], "agent", "an agent cannot launder a DM through the operator")
        self.assertEqual(msg["from"], "Alpha")
        self.assertEqual(msg["senderId"], self.alpha["id"])

    def test_channel_unread_is_reported_per_agent(self):
        channel = self.bus.chat_snapshot()["activeChannel"]
        self.bus.post_channel_message(channel["id"], sender="Alpha", text="room ping",
                                      role="agent", agent_id=self.alpha["id"])
        agents = {a["name"]: a for a in self.bus.chat_snapshot()["agents"]}
        self.assertEqual(agents["Beta"]["chatUnread"], 1, "a peer's channel message is unread")
        self.assertEqual(agents["Alpha"]["chatUnread"], 0, "your own message is not unread")

    def test_dms_survive_a_reload(self):
        self.bus.post_dm(to=self.beta["id"], sender="Alpha", text="persist", agent_id=self.alpha["id"],
                         role="agent")
        reloaded = AgentBus(self.bus.path)
        self.assertEqual([m["body"] for m in reloaded.chat_snapshot(dm_id=self.beta["id"])["messages"]],
                         ["persist"])


class McpClassificationTestCase(unittest.TestCase):
    def test_chat_actions_have_a_read_only_oracle(self):
        from mcp_core import is_bus_action_read_only
        for action in ("servers", "channel_history", "channel_poll", "channel_search", "channel_feed",
                       "chat_snapshot"):
            self.assertTrue(is_bus_action_read_only({"action": action}), action)
        for action in ("server_create", "server_delete", "channel_post", "channel_pin", "channel_delete"):
            self.assertFalse(is_bus_action_read_only({"action": action}), action)

    def test_agent_bus_schema_exposes_the_chat_surface(self):
        from mcp_core import TOOL_MAP
        spec = TOOL_MAP["agent_bus"]
        props = spec["inputSchema"]["properties"]
        for key in ("serverId", "channelId", "name", "icon", "topic", "channelKind", "replyTo",
                    "pinned", "query", "markRead", "includeSelf"):
            self.assertIn(key, props, key)
        for action in ("servers", "server_create", "channel_create", "channel_post",
                       "channel_history", "channel_poll", "channel_search", "channel_feed"):
            self.assertIn(action, props["action"]["enum"], action)


if __name__ == "__main__":
    unittest.main(verbosity=2)
