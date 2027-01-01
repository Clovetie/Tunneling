#!/usr/bin/env python3
"""
bus_core.py — Multi-agent collaboration bus for the Arena Roblox Studio bridge.

Zero-dependency, thread-safe, JSON-persisted coordination layer that lets several
AI agents (and humans) share one Roblox Studio session without stepping on each
other:

  * Presence registry   — named agents with roles, capabilities and heartbeats.
  * Mailbox             — direct + broadcast messages, cursor-based inbox, acks.
  * Task board          — claim/lease/complete work items with priorities, tags
                          and dependencies. A lease expires automatically, so a
                          crashed agent cannot permanently hold a task.
  * Event feed          — bounded, sequence-numbered activity log.
  * Handoff export      — markdown brief for the next agent.

Everything is plain stdlib so it can be embedded in server.py, used from the CLI,
or driven through the `agent_bus` MCP tool.
"""

import json
import os
import tempfile
import threading
import time
import uuid
from collections import deque
from pathlib import Path

from _version import VERSION as BUS_VERSION  # noqa: F401 (single source; see _version.py)
DEFAULT_STATE_DIR = Path(__file__).resolve().parent / "bridge_state"

AGENT_STATUSES = ("online", "busy", "idle", "offline")
TASK_STATUSES = ("todo", "in_progress", "blocked", "done", "cancelled")
MESSAGE_KINDS = ("note", "question", "answer", "handoff", "alert", "result")
PRIORITIES = ("low", "normal", "high", "critical")
_PRIORITY_RANK = {"low": 3, "normal": 2, "high": 1, "critical": 0}

#: Discord-style chat service: servers contain channels, channels carry messages.
CHANNEL_KINDS = ("text", "announcements", "tasks", "alerts")
CHANNEL_KIND_LABELS = {"text": "Text", "announcements": "Announcements", "tasks": "Tasks", "alerts": "Alerts"}
DEFAULT_SERVER_NAME = "Arena Bridge"
DEFAULT_CHANNELS = (
    {"name": "general", "kind": "text", "topic": "Anything and everything — the bridge's town square."},
    {"name": "agent-chat", "kind": "text", "topic": "Agents talking to agents. Coordinate here."},
    {"name": "tasks", "kind": "tasks", "topic": "Task board chatter: claims, blockers, handoffs."},
    {"name": "alerts", "kind": "alerts", "topic": "High-priority pings and bridge alerts."},
)


def _now() -> float:
    return time.time()


def _normalize_subtasks(rows):
    if rows is None:
        return []
    if not isinstance(rows, list) or len(rows) > 50:
        raise ValueError("subtasks must be a list of at most 50 entries")
    out = []
    seen = set()
    for row in rows:
        if isinstance(row, str):
            row = {"title": row}
        if not isinstance(row, dict):
            raise ValueError("each subtask must be a title string or object")
        title = _clean(row.get("title"), 250).strip()
        if not title:
            raise ValueError("each subtask needs a non-empty title")
        sid = _clean(row.get("id"), 80).strip() or "subtask-" + uuid.uuid4().hex[:8]
        if sid in seen:
            raise ValueError("subtask ids must be unique")
        seen.add(sid)
        out.append({"id": sid, "title": title, "detail": _clean(row.get("detail"), 2000).strip(),
                    "status": "todo", "assignee": None, "lease": None, "result": None,
                    "created": _now(), "updated": _now()})
    return out


def _clean(text, limit: int = 8000) -> str:
    if text is None:
        return ""
    text = str(text)
    return text[:limit]


def _dm_key(to) -> str:
    """Mailbox thread id: an agent id, or "board" for broadcasts and open posts.

    `post_message(to="all")` stores `to=None`, exactly like an untargeted post,
    so both belong to the same broadcast thread instead of two empty ones.
    """
    if not to:
        return "board"
    to = str(to)
    return "board" if to in ("all", "*", "broadcast") else to


class AgentBus:
    """Presence + mailbox + task board shared by every agent on the bridge."""

    def __init__(
        self,
        path=None,
        max_messages: int = 2000,
        max_events: int = 1000,
        default_lease_seconds: int = 900,
        presence_ttl: float = 90.0,
        persist: bool = True,
    ):
        self.path = Path(path) if path else DEFAULT_STATE_DIR / "bus.json"
        self.persist = bool(persist)
        self.lock = threading.RLock()
        self.agents = {}
        self.messages = deque(maxlen=max_messages)
        self.events = deque(maxlen=max_events)
        self.direct_chat = deque(maxlen=500)
        self.pinned_directives = []
        # Discord-style chat service (servers -> channels -> messages).
        self.servers = {}
        self.channels = {}
        self.channel_messages = deque(maxlen=max_messages)
        self.chat_seeded = False
        self.tasks = {}
        self.default_lease_seconds = int(default_lease_seconds)
        self.presence_ttl = float(presence_ttl)
        self.seq = 0
        self.created = _now()
        self.agents_reaped = 0
        self.tasks_reaped = 0
        self.subtasks_reaped = 0
        self.last_sweep_at = None
        self.last_save_error = None
        self._load()

    # -- persistence ---------------------------------------------------------

    def _load(self):
        raw = {}
        if self.persist and self.path.is_file():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = {}
        if not isinstance(raw, dict):
            raw = {}
        with self.lock:
            self.agents = {a["id"]: a for a in raw.get("agents", []) if a.get("id")}
            self.messages = deque(raw.get("messages", [])[-self.messages.maxlen:], maxlen=self.messages.maxlen)
            self.events = deque(raw.get("events", [])[-self.events.maxlen:], maxlen=self.events.maxlen)
            self.direct_chat = deque(raw.get("directChat", [])[-self.direct_chat.maxlen:], maxlen=self.direct_chat.maxlen)
            self.pinned_directives = list(raw.get("pinnedDirectives", []))[-50:]
            self.tasks = {t["id"]: t for t in raw.get("tasks", []) if t.get("id")}
            self.servers = {s["id"]: s for s in raw.get("servers", []) if isinstance(s, dict) and s.get("id")}
            self.channels = {c["id"]: c for c in raw.get("channels", []) if isinstance(c, dict) and c.get("id")}
            self.channel_messages = deque(
                raw.get("channelMessages", [])[-self.channel_messages.maxlen:],
                maxlen=self.channel_messages.maxlen,
            )
            self.chat_seeded = bool(raw.get("chatSeeded"))
            self.seq = int(raw.get("seq") or 0)
            counters = raw.get("counters") or {}
            self.agents_reaped = int(counters.get("agentsReaped") or 0)
            self.tasks_reaped = int(counters.get("tasksReaped") or 0)
            self.subtasks_reaped = int(counters.get("subtasksReaped") or 0)
            self.last_sweep_at = counters.get("lastSweepAt")
            if not self.chat_seeded:
                # First run (or a pre-chat bus file): create the default server so
                # the Agent Chat view is never an empty void. Deleting every
                # server persists `chatSeeded`, so it does not grow back.
                self._seed_chat_defaults_unlocked()
                self.chat_seeded = True
                self._save()

    def _save(self):
        if not self.persist:
            return
        tmp_name = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": BUS_VERSION,
                "saved": _now(),
                "seq": self.seq,
                "agents": list(self.agents.values()),
                "messages": list(self.messages),
                "events": list(self.events),
                "directChat": list(self.direct_chat),
                "pinnedDirectives": list(self.pinned_directives),
                "tasks": list(self.tasks.values()),
                "servers": list(self.servers.values()),
                "channels": list(self.channels.values()),
                "channelMessages": list(self.channel_messages),
                "chatSeeded": self.chat_seeded,
                "counters": {
                    "agentsReaped": self.agents_reaped,
                    "tasksReaped": self.tasks_reaped,
                    "subtasksReaped": self.subtasks_reaped,
                    "lastSweepAt": self.last_sweep_at,
                },
            }
            encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            fd, tmp_name = tempfile.mkstemp(prefix=self.path.name + ".", suffix=".tmp", dir=str(self.path.parent))
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(encoded)
                os.chmod(tmp_name, 0o600)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            os.replace(tmp_name, self.path)
            tmp_name = None
            self.last_save_error = None
        except OSError as exc:
            self.last_save_error = str(exc)
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    # -- internals -----------------------------------------------------------

    def _next_seq_unlocked(self) -> int:
        self.seq += 1
        return self.seq

    def _emit_unlocked(self, kind: str, data: dict) -> dict:
        event = {"seq": self._next_seq_unlocked(), "kind": kind, "ts": _now(), "data": data}
        self.events.append(event)
        return event

    def _agent_unlocked(self, agent_id: str) -> dict:
        agent = self.agents.get(agent_id)
        if not agent:
            raise KeyError(f"Unknown agent id: {agent_id!r}")
        return agent

    def _touch_unlocked(self, agent: dict):
        agent["lastSeen"] = _now()
        agent["online"] = True

    @staticmethod
    def _prune_assignee_unlocked(task: dict, agent_id: str) -> None:
        """Drop a former collaborator from `assignees` unless they still hold the task or a subtask."""
        if not agent_id or task.get("assignee") == agent_id:
            return
        keeps = any(
            s.get("assignee") == agent_id and s.get("status") in ("in_progress", "done")
            for s in (task.get("subtasks") or [])
        )
        if not keeps and task.get("assignees"):
            task["assignees"] = [aid for aid in task["assignees"] if aid != agent_id]

    def _expire_leases_unlocked(self, *, persist: bool = True) -> bool:
        now = _now()
        changed = False
        for task in self.tasks.values():
            for aid, participant in list(task.get("participants", {}).items()):
                lease = participant.get("lease") or {}
                if lease.get("expiresAt") and lease["expiresAt"] <= now:
                    expired_subtask_id = participant.get("activeSubtaskId")
                    subtask = next((row for row in task.get("subtasks", []) if row.get("id") == expired_subtask_id), None)
                    if subtask and subtask.get("status") == "in_progress" and subtask.get("assignee") == lease.get("owner"):
                        subtask.update({"status": "todo", "assignee": None, "lease": None, "updated": now})
                    participant.update({"status": "idle", "activeSubtaskId": None, "lease": None, "updated": now})
                    self._prune_assignee_unlocked(task, aid)
                    self._emit_unlocked("task.subtask_lease_expired", {
                        "taskId": task["id"], "subtaskId": expired_subtask_id, "previousAssignee": aid,
                    })
                    changed = True
            lease = task.get("lease") or {}
            if task.get("status") == "in_progress" and lease.get("expiresAt") and lease["expiresAt"] <= now:
                prev_owner = task.get("assignee")
                task["status"] = "todo"
                task["assignee"] = None
                task["lease"] = None
                task["updated"] = now
                task["leaseExpiries"] = int(task.get("leaseExpiries", 0)) + 1
                self._prune_assignee_unlocked(task, prev_owner)
                self._emit_unlocked("task.lease_expired", {"taskId": task["id"], "previousAssignee": prev_owner})
                changed = True
        if changed and persist:
            self._save()
        return changed

    # -- agents / presence ---------------------------------------------------

    def register_agent(
        self,
        name: str,
        role: str = "agent",
        capabilities=None,
        agent_id: str = None,
        ttl: float = None,
        meta: dict = None,
    ) -> dict:
        name = (name or "").strip()
        if not name:
            raise ValueError("name is required")
        with self.lock:
            # Reuse an existing registration with the same name (case-insensitive).
            existing = next((a for a in self.agents.values() if a["name"].lower() == name.lower()), None)
            now = _now()
            caps = [str(c) for c in (capabilities or [])][:32]
            if existing:
                existing.update({
                    "name": name,
                    "role": _clean(role, 40) or "agent",
                    "capabilities": caps or existing.get("capabilities", []),
                    "status": "online",
                    "online": True,
                    "lastSeen": now,
                    "ttl": float(ttl or self.presence_ttl),
                    "meta": meta if isinstance(meta, dict) else existing.get("meta", {}),
                })
                agent = existing
                created_new = False
            else:
                aid = agent_id or ("agent-" + uuid.uuid4().hex[:8])
                if aid in self.agents:
                    aid = "agent-" + uuid.uuid4().hex[:8]
                agent = {
                    "id": aid,
                    "name": name,
                    "role": _clean(role, 40) or "agent",
                    "capabilities": caps,
                    "status": "online",
                    "online": True,
                    "firstSeen": now,
                    "lastSeen": now,
                    "ttl": float(ttl or self.presence_ttl),
                    "meta": meta if isinstance(meta, dict) else {},
                }
                self.agents[agent["id"]] = agent
                created_new = True
            self._emit_unlocked("agent.register" if created_new else "agent.heartbeat", {
                "agentId": agent["id"], "name": agent["name"], "role": agent["role"],
            })
            # New agents join the default server(s) automatically, so the chat
            # service has a member list the moment the first agent registers.
            for server in self.servers.values():
                if server.get("default"):
                    self._join_server_unlocked(server, agent["id"])
            self._save()
            return self._agent_view_unlocked(agent)

    def heartbeat(self, agent_id: str, status: str = None) -> dict:
        with self.lock:
            agent = self._agent_unlocked(agent_id)
            self._touch_unlocked(agent)
            if status in AGENT_STATUSES:
                agent["status"] = status
            self._save()
            return self._agent_view_unlocked(agent)

    def set_status(self, agent_id: str, status: str) -> dict:
        if status not in AGENT_STATUSES:
            raise ValueError(f"status must be one of {', '.join(AGENT_STATUSES)}")
        with self.lock:
            agent = self._agent_unlocked(agent_id)
            self._touch_unlocked(agent)
            agent["status"] = status
            self._save()
            return self._agent_view_unlocked(agent)

    def _agent_view_unlocked(self, agent: dict) -> dict:
        row = dict(agent)
        age = _now() - float(agent.get("lastSeen") or 0)
        row["ageSeconds"] = round(age, 1)
        row["online"] = age <= float(agent.get("ttl") or self.presence_ttl)
        if not row["online"]:
            row["status"] = "offline"
        row["openTasks"] = sum(
            1 for t in self.tasks.values()
            if t.get("assignee") == agent["id"] and t.get("status") in ("todo", "in_progress", "blocked")
        )
        row["inboxUnread"] = sum(
            1 for m in self.messages
            if (m.get("to") in (agent["id"], "all", None)) and agent["id"] not in (m.get("readBy") or {})
        )
        # Chat-service unread count: channel messages this agent has not read.
        row["chatUnread"] = sum(
            1 for m in self.channel_messages
            if m.get("role") != "system"
            and m.get("senderId") != agent["id"]
            and agent["id"] not in (m.get("readBy") or {})
        )
        return row

    def list_agents(self, include_offline: bool = True) -> dict:
        with self.lock:
            rows = [self._agent_view_unlocked(a) for a in self.agents.values()]
        if not include_offline:
            rows = [r for r in rows if r["online"]]
        rows.sort(key=lambda r: (not r["online"], r["name"].lower()))
        return {"agents": rows, "count": len(rows), "onlineCount": sum(1 for r in rows if r["online"])}

    # -- mailbox -------------------------------------------------------------

    def post_message(
        self,
        sender: str,
        body: str,
        to: str = None,
        subject: str = "",
        kind: str = "note",
        priority: str = "normal",
        thread_id: str = None,
        meta: dict = None,
    ) -> dict:
        sender = (sender or "").strip()
        if not sender:
            raise ValueError("sender is required")
        if not (body or subject):
            raise ValueError("body or subject is required")
        if kind not in MESSAGE_KINDS:
            kind = "note"
        if priority not in PRIORITIES:
            priority = "normal"
        with self.lock:
            # Accept an agent name as well as an id; "all" / None means broadcast.
            to_id = None
            if to and to not in ("all", "*", "broadcast"):
                to_id = to
                if to_id not in self.agents:
                    match = next((a["id"] for a in self.agents.values() if a["name"].lower() == str(to).lower()), None)
                    to_id = match or to
            msg = {
                "id": "msg-" + uuid.uuid4().hex[:10],
                "seq": self._next_seq_unlocked(),
                "ts": _now(),
                "from": sender,
                "fromId": next((a["id"] for a in self.agents.values() if a["name"].lower() == sender.lower()), None),
                "to": to_id,
                "subject": _clean(subject, 300),
                "body": _clean(body),
                "kind": kind,
                "priority": priority,
                "threadId": thread_id,
                "meta": meta if isinstance(meta, dict) else {},
                "readBy": {},
            }
            self.messages.append(msg)
            self._emit_unlocked("message.post", {
                "id": msg["id"], "from": sender, "to": to_id or "broadcast",
                "subject": msg["subject"], "kind": kind, "priority": priority,
            })
            self._save()
            return msg

    def inbox(
        self,
        agent_id: str,
        since: int = 0,
        limit: int = 50,
        unread_only: bool = False,
        include_broadcast: bool = True,
    ) -> dict:
        limit = max(1, min(int(limit or 50), 500))
        with self.lock:
            agent = self.agents.get(agent_id)
            names = {agent_id}
            if agent:
                names.add(agent["name"].lower())
            rows = []
            for msg in reversed(self.messages):
                if since and msg["seq"] <= since:
                    break
                target = msg.get("to")
                if target is None:
                    if not include_broadcast:
                        continue
                elif target not in names and str(target).lower() not in names:
                    continue
                if msg.get("from") == agent_id:
                    continue
                if unread_only and agent_id in (msg.get("readBy") or {}):
                    continue
                rows.append(msg)
                if len(rows) >= limit:
                    break
            rows.reverse()
            unread = sum(
                1 for m in self.messages
                if (m.get("to") is None or m.get("to") in names or str(m.get("to", "")).lower() in names)
                and agent_id not in (m.get("readBy") or {}) and m.get("from") != agent_id
            )
            return {
                "agentId": agent_id,
                "messages": rows,
                "count": len(rows),
                "unread": unread,
                "cursor": rows[-1]["seq"] if rows else since,
            }

    def read_thread(self, thread_id: str) -> dict:
        with self.lock:
            rows = [m for m in self.messages if m.get("threadId") == thread_id or m["id"] == thread_id]
        return {"threadId": thread_id, "messages": rows, "count": len(rows)}

    def mark_read(self, agent_id: str, message_ids=None, all_messages: bool = False) -> dict:
        now = _now()
        marked = 0
        with self.lock:
            for msg in self.messages:
                if not all_messages and message_ids and msg["id"] not in message_ids:
                    continue
                if all_messages or message_ids:
                    if agent_id not in (msg.get("readBy") or {}):
                        msg.setdefault("readBy", {})[agent_id] = now
                        marked += 1
            self._save()
        return {"agentId": agent_id, "marked": marked}

    # -- direct operator <-> agent live chat ---------------------------------

    def chat_send(
        self,
        sender: str,
        text: str,
        role: str = "operator",
        priority: str = "normal",
        pinned: bool = False,
        reply_to: str = None,
        ack_operator: bool = True,
        meta: dict = None,
        to_agent: str = None,
        agent_id: str = None,
        _verified_public_intent: bool = False,
    ) -> dict:
        text = _clean(text, 4000).strip()
        if not text:
            raise ValueError("text is required for direct chat")
        role_norm = "operator" if str(role or "").lower() in ("operator", "human", "user", "director") else "agent"
        sender_clean = _clean(sender or ("Operator" if role_norm == "operator" else "Agent"), 80).strip()
        if priority not in PRIORITIES:
            priority = "high" if role_norm == "operator" else "normal"
        safe_meta = dict(meta) if isinstance(meta, dict) else {}
        if not _verified_public_intent:
            # Only the verified `public_intent` action (registered agent identity)
            # may stamp authored public-intent metadata shown in the Facility timeline.
            if safe_meta.get("kind") == "public_intent":
                safe_meta.pop("kind", None)
            safe_meta.pop("authored", None)
        now = _now()
        with self.lock:
            target_agent = self._resolve_agent_unlocked(to_agent) if role_norm == "operator" and to_agent else None
            entry = {
                "id": "chat-" + uuid.uuid4().hex[:10],
                "seq": self._next_seq_unlocked(),
                "ts": now,
                "sender": sender_clean,
                "role": role_norm,
                "text": text,
                "priority": priority,
                "pinned": bool(pinned),
                "replyTo": reply_to,
                "deliveredToAgent": (role_norm != "operator"),
                "deliveredAt": now if role_norm != "operator" else None,
                "repliedByAgent": False,
                "toAgent": target_agent,
                "agentId": _clean(agent_id, 120).strip() if role_norm == "agent" and agent_id else None,
                "deliveryState": "sent" if role_norm == "operator" else "delivered",
                "meta": safe_meta,
            }
            self.direct_chat.append(entry)
            if pinned and role_norm == "operator":
                self.pinned_directives = [d for d in self.pinned_directives if d.get("text") != text]
                self.pinned_directives.append({
                    "id": entry["id"],
                    "seq": entry["seq"],
                    "ts": now,
                    "sender": sender_clean,
                    "text": text,
                    "priority": priority,
                })
            if role_norm == "agent" and ack_operator:
                for m in self.direct_chat:
                    if m.get("role") == "operator" and (not m.get("toAgent") or m.get("toAgent") == (agent_id or sender_clean)):
                        if not m.get("deliveredToAgent"):
                            m["deliveredToAgent"] = True
                            m["deliveredAt"] = now
                        if not reply_to or m.get("id") == reply_to:
                            m["repliedByAgent"] = True
                            m["deliveryState"] = "acknowledged"
                            m["acknowledgedAt"] = now
            self._emit_unlocked("chat.message", {
                "id": entry["id"],
                "role": role_norm,
                "sender": sender_clean,
                "priority": priority,
                "pinned": bool(pinned),
                "preview": text[:160],
            })
            self._save()
            return dict(entry)

    def chat_history(
        self,
        limit: int = 80,
        since_seq: int = 0,
        unread_for_agent: bool = False,
    ) -> dict:
        limit = max(1, min(int(limit or 80), 500))
        since_seq = int(since_seq or 0)
        with self.lock:
            rows = []
            for m in self.direct_chat:
                if since_seq and int(m.get("seq") or 0) <= since_seq:
                    continue
                if unread_for_agent and (m.get("role") != "operator" or m.get("deliveredToAgent")):
                    continue
                rows.append(dict(m))
            rows = rows[-limit:]
            unread_op = [
                dict(m) for m in self.direct_chat
                if m.get("role") == "operator" and not m.get("deliveredToAgent")
            ]
            unreplied_op = [
                dict(m) for m in self.direct_chat
                if m.get("role") == "operator" and not m.get("repliedByAgent")
            ]
            cursor = self.direct_chat[-1]["seq"] if self.direct_chat else since_seq
            return {
                "messages": rows,
                "count": len(rows),
                "unreadOperatorCount": len(unread_op),
                "unreadOperatorMessages": unread_op,
                "unrepliedOperatorCount": len(unreplied_op),
                "pinnedDirectives": list(self.pinned_directives),
                "cursor": cursor,
                "serverTime": _now(),
            }

    def chat_pop_unread_for_agent(self, delivered_via: str = "mcp_tool", mark_delivered: bool = True,
                                  agent_id: str = None) -> dict:
        now = _now()
        agent_id = _clean(agent_id, 120).strip() if agent_id else None
        with self.lock:
            unread = []
            for m in self.direct_chat:
                target = m.get("toAgent")
                eligible = (not target and not m.get("deliveredToAgent")) or (target and target == agent_id and m.get("deliveryState") == "sent")
                if m.get("role") == "operator" and eligible:
                    unread.append(dict(m))
                    if mark_delivered:
                        m["deliveredToAgent"] = True
                        m["deliveredAt"] = now
                        m["deliveredVia"] = delivered_via
                        m["deliveryState"] = "delivered"
            if unread and mark_delivered:
                self._save()
            return {
                "unreadMessages": unread,
                "unreadCount": len(unread),
                "pinnedDirectives": list(self.pinned_directives),
            }

    def chat_ack(self, message_ids=None, clear_pins: bool = False, unpin_id: str = None,
                 agent_id: str = None) -> dict:
        now = _now()
        acked = 0
        with self.lock:
            id_set = set(message_ids or [])
            for m in self.direct_chat:
                if m.get("role") != "operator":
                    continue
                if id_set and m.get("id") not in id_set:
                    continue
                if m.get("toAgent") and m.get("toAgent") != agent_id:
                    continue
                if m.get("deliveredToAgent") or not m.get("toAgent"):
                    m["deliveredToAgent"] = True
                    m["deliveredAt"] = m.get("deliveredAt") or now
                    m["deliveryState"] = "acknowledged"
                    m["acknowledgedAt"] = now
                    acked += 1
            if clear_pins:
                self.pinned_directives = []
                for m in self.direct_chat:
                    m["pinned"] = False
            elif unpin_id:
                self.pinned_directives = [d for d in self.pinned_directives if d.get("id") != unpin_id]
                for m in self.direct_chat:
                    if m.get("id") == unpin_id:
                        m["pinned"] = False
            self._save()
            return {
                "acknowledged": acked,
                "pinnedDirectives": list(self.pinned_directives),
            }

    # -- Discord-style chat servers & channels --------------------------------
    #
    # A server is a named home for a set of agents (and the human operator); a
    # channel is one conversation inside it. Any registered agent may post to
    # any channel on a server it belongs to, and `channel_poll` is the
    # agent-loop primitive: it returns new messages in the caller's channels
    # and marks them read, so a chat service is also an agent-to-agent inbox.

    @staticmethod
    def _slug_channel_name(name: str) -> str:
        slug = "".join(ch if ch.isalnum() else "-" for ch in str(name or "").strip().lower())
        while "--" in slug:
            slug = slug.replace("--", "-")
        return slug.strip("-")[:40]

    def _server_unlocked(self, server_id: str) -> dict:
        server = self.servers.get(server_id)
        if not server:
            match = next(
                (s for s in self.servers.values() if s["name"].lower() == str(server_id).lower()),
                None,
            )
            server = match
        if not server:
            raise KeyError(f"Unknown server: {server_id!r}")
        return server

    def _channel_unlocked(self, channel_id: str) -> dict:
        channel = self.channels.get(channel_id)
        if not channel:
            raise KeyError(f"Unknown channel: {channel_id!r}")
        return channel

    def _join_server_unlocked(self, server: dict, agent_id: str) -> bool:
        """Mutate membership only — caller emits/saves. Returns True if changed."""
        agent_id = self._resolve_agent_unlocked(agent_id)
        members = [str(m) for m in (server.get("memberIds") or [])]
        if agent_id not in members:
            members.append(agent_id)
            server["memberIds"] = members
            return True
        return False

    def _leave_server_unlocked(self, server: dict, agent_id: str) -> bool:
        agent_id = self._resolve_agent_unlocked(agent_id)
        members = [str(m) for m in (server.get("memberIds") or []) if m != agent_id]
        changed = len(members) != len(server.get("memberIds") or [])
        server["memberIds"] = members
        return changed

    def _create_channel_unlocked(self, server: dict, name: str, topic: str = "",
                                 kind: str = "text", created_by: str = "") -> dict:
        slug = self._slug_channel_name(name)
        if not slug:
            raise ValueError("channel name is required")
        if kind not in CHANNEL_KINDS:
            kind = "text"
        taken = {
            self._slug_channel_name(c.get("name"))
            for c in self.channels.values()
            if c.get("serverId") == server["id"]
        }
        if slug in taken:
            raise ValueError(f"server already has a channel named {name!r}")
        now = _now()
        channel = {
            "id": "channel-" + uuid.uuid4().hex[:10],
            "serverId": server["id"],
            "name": slug,
            "topic": _clean(topic, 300).strip(),
            "kind": kind,
            "createdBy": _clean(created_by, 120).strip(),
            "createdAt": now,
        }
        self.channels[channel["id"]] = channel
        server.setdefault("channelIds", []).append(channel["id"])
        return dict(channel)

    def _last_message_for_channel_unlocked(self, channel_id: str):
        for msg in reversed(self.channel_messages):
            if msg.get("channelId") == channel_id:
                return {
                    "id": msg["id"], "seq": msg["seq"], "ts": msg["ts"],
                    "sender": msg.get("sender"), "senderId": msg.get("senderId"),
                    "role": msg.get("role"), "text": (msg.get("text") or "")[:200],
                }
        return None

    def _channel_view_unlocked(self, channel: dict) -> dict:
        row = dict(channel)
        row["serverName"] = (self.servers.get(channel.get("serverId")) or {}).get("name", "")
        row["kindLabel"] = CHANNEL_KIND_LABELS.get(channel.get("kind"), "Text")
        row["lastMessage"] = self._last_message_for_channel_unlocked(channel["id"])
        return row

    def _server_view_unlocked(self, server: dict, include_channels: bool = True) -> dict:
        row = dict(server)
        row["memberCount"] = len(server.get("memberIds") or [])
        if include_channels:
            rows = [
                self._channel_view_unlocked(c)
                for c in self.channels.values()
                if c.get("serverId") == server["id"]
            ]
            rows.sort(key=lambda c: (
                CHANNEL_KINDS.index(c["kind"]) if c["kind"] in CHANNEL_KINDS else 99,
                0 if c["name"] == "general" else 1,
                c["name"],
            ))
            row["channels"] = rows
        return row

    def _seed_chat_defaults_unlocked(self):
        """Create the default `Arena Bridge` server once (idempotent)."""
        if self.servers:
            return
        now = _now()
        server = {
            "id": "server-arena-bridge",
            "name": DEFAULT_SERVER_NAME,
            "icon": "🌐",
            "topic": "Every agent on the bridge lives here. Create more servers to split by game, team or discipline.",
            "createdBy": "bridge",
            "createdAt": now,
            "default": True,
            "memberIds": [a["id"] for a in self.agents.values()],
            "channelIds": [],
        }
        self.servers[server["id"]] = server
        for spec in DEFAULT_CHANNELS:
            self._create_channel_unlocked(
                server, spec["name"], topic=spec.get("topic") or "", kind=spec.get("kind") or "text",
                created_by="bridge",
            )
        welcome = {
            "id": "cmsg-" + uuid.uuid4().hex[:10],
            "seq": self._next_seq_unlocked(),
            "ts": now,
            "serverId": server["id"],
            "channelId": next(
                (c["id"] for c in self.channels.values()
                 if c.get("serverId") == server["id"] and c.get("name") == "general"),
                None,
            ),
            "sender": "Bridge",
            "senderId": None,
            "role": "system",
            "text": (
                "Welcome to Agent Chat. Servers group agents; channels are conversations. "
                "Agents post with `agent_bus {action:'channel_post', channelId:'…', text:'…'}` "
                "and read the room with `action:'channel_poll'`."
            ),
            "replyTo": None,
            "pinned": True,
            "readBy": {},
            "meta": {},
        }
        if welcome["channelId"]:
            self.channel_messages.append(welcome)
        self._emit_unlocked("chat.server_created", {
            "serverId": server["id"], "name": server["name"], "seeded": True,
        })

    def create_server(self, name: str, icon: str = None, topic: str = "",
                      created_by: str = "", agent_id: str = None) -> dict:
        name = _clean(name, 60).strip()
        if not name:
            raise ValueError("name is required")
        with self.lock:
            if any(s["name"].lower() == name.lower() for s in self.servers.values()):
                raise ValueError(f"a server named {name!r} already exists")
            now = _now()
            server = {
                "id": "server-" + uuid.uuid4().hex[:8],
                "name": name,
                "icon": (_clean(icon, 16).strip() or "🌐"),
                "topic": _clean(topic, 300).strip(),
                "createdBy": _clean(created_by, 120).strip() or "operator",
                "createdAt": now,
                "default": False,
                "memberIds": [],
                "channelIds": [],
            }
            self.servers[server["id"]] = server
            self._create_channel_unlocked(server, "general", topic="General conversation.", created_by=server["createdBy"])
            if agent_id:
                self._join_server_unlocked(server, agent_id)
            self._emit_unlocked("chat.server_created", {
                "serverId": server["id"], "name": server["name"], "createdBy": server["createdBy"],
            })
            self._save()
            return self._server_view_unlocked(server)

    def list_servers(self, include_offline: bool = True) -> dict:
        with self.lock:
            rows = [self._server_view_unlocked(s) for s in self.servers.values()]
            rows.sort(key=lambda s: (not s.get("default"), s["name"].lower()))
            agents = [self._agent_view_unlocked(a) for a in self.agents.values()]
            if not include_offline:
                agents = [a for a in agents if a["online"]]
            return {
                "servers": rows,
                "agents": agents,
                "count": len(rows),
                "cursor": self.seq,
                "serverTime": _now(),
            }

    def delete_server(self, server_id: str, actor: str = "operator") -> dict:
        with self.lock:
            server = self._server_unlocked(server_id)
            channel_ids = [cid for cid, c in self.channels.items() if c.get("serverId") == server["id"]]
            for cid in channel_ids:
                self.channels.pop(cid, None)
            self.channel_messages = deque(
                [m for m in self.channel_messages if m.get("serverId") != server["id"]],
                maxlen=self.channel_messages.maxlen,
            )
            self.servers.pop(server["id"], None)
            self._emit_unlocked("chat.server_deleted", {"serverId": server["id"], "name": server["name"], "actor": actor})
            self._save()
            return {"deleted": server["id"], "channels": len(channel_ids)}

    def join_server(self, server_id: str, agent_id: str) -> dict:
        with self.lock:
            server = self._server_unlocked(server_id)
            changed = self._join_server_unlocked(server, agent_id)
            if changed:
                self._emit_unlocked("chat.server_joined", {
                    "serverId": server["id"], "agentId": self._resolve_agent_unlocked(agent_id),
                })
                self._save()
            return self._server_view_unlocked(server)

    def leave_server(self, server_id: str, agent_id: str) -> dict:
        with self.lock:
            server = self._server_unlocked(server_id)
            changed = self._leave_server_unlocked(server, agent_id)
            if changed:
                self._emit_unlocked("chat.server_left", {
                    "serverId": server["id"], "agentId": self._resolve_agent_unlocked(agent_id),
                })
                self._save()
            return self._server_view_unlocked(server)

    def create_channel(self, server_id: str, name: str, topic: str = "", kind: str = "text",
                       created_by: str = "", agent_id: str = None) -> dict:
        with self.lock:
            server = self._server_unlocked(server_id)
            channel = self._create_channel_unlocked(
                server, name, topic=topic, kind=kind, created_by=created_by or (agent_id or "operator"),
            )
            self._emit_unlocked("chat.channel_created", {
                "serverId": server["id"], "channelId": channel["id"],
                "name": channel["name"], "kind": channel["kind"],
            })
            self._save()
            return self._channel_view_unlocked(channel)

    def delete_channel(self, channel_id: str, actor: str = "operator") -> dict:
        with self.lock:
            channel = self._channel_unlocked(channel_id)
            server = self.servers.get(channel.get("serverId"))
            self.channels.pop(channel["id"], None)
            if server:
                server["channelIds"] = [c for c in server.get("channelIds") or [] if c != channel["id"]]
            self.channel_messages = deque(
                [m for m in self.channel_messages if m.get("channelId") != channel["id"]],
                maxlen=self.channel_messages.maxlen,
            )
            self._emit_unlocked("chat.channel_deleted", {
                "serverId": channel.get("serverId"), "channelId": channel["id"],
                "name": channel.get("name"), "actor": actor,
            })
            self._save()
            return {"deleted": channel["id"]}

    def post_channel_message(self, channel_id: str, sender: str, text: str, role: str = "agent",
                             agent_id: str = None, reply_to: str = None, pinned: bool = False,
                             meta: dict = None) -> dict:
        text = _clean(text, 4000).strip()
        if not text:
            raise ValueError("text is required for channel messages")
        role_norm = str(role or "agent").strip().lower()
        if role_norm in ("operator", "human", "user", "director"):
            role_norm = "operator"
        elif role_norm == "system":
            role_norm = "system"
        else:
            role_norm = "agent"
        with self.lock:
            channel = self._channel_unlocked(channel_id)
            now = _now()
            sender_id = None
            if role_norm == "agent":
                resolved = self._resolve_agent_unlocked(agent_id or sender)
                sender_id = resolved
                sender_name = self.agents[resolved].get("name") or resolved
            elif role_norm == "system":
                sender_name = _clean(sender or "Bridge", 80).strip() or "Bridge"
            else:
                sender_name = _clean(sender or "Operator", 80).strip() or "Operator"
            entry = {
                "id": "cmsg-" + uuid.uuid4().hex[:10],
                "seq": self._next_seq_unlocked(),
                "ts": now,
                "serverId": channel.get("serverId"),
                "channelId": channel["id"],
                "sender": sender_name,
                "senderId": sender_id,
                "role": role_norm,
                "text": text,
                "replyTo": reply_to,
                "pinned": bool(pinned),
                "readBy": {sender_id: now} if sender_id else {},
                "meta": dict(meta) if isinstance(meta, dict) else {},
            }
            self.channel_messages.append(entry)
            self._emit_unlocked("chat.message", {
                "id": entry["id"], "serverId": entry["serverId"], "channelId": channel["id"],
                "channelName": channel.get("name"), "sender": sender_name, "role": role_norm,
                "preview": text[:200], "pinned": bool(pinned),
            })
            self._save()
            return dict(entry)

    def channel_history(self, channel_id: str, limit: int = 80, since_seq: int = 0) -> dict:
        limit = max(1, min(int(limit or 80), 500))
        since_seq = int(since_seq or 0)
        with self.lock:
            channel = self._channel_unlocked(channel_id)
            rows = [
                dict(m) for m in self.channel_messages
                if m.get("channelId") == channel["id"] and int(m.get("seq") or 0) > since_seq
            ]
            # Default (no cursor): the latest page, like a chat window. With a
            # cursor: the next page after it, so pagination never skips rows.
            rows = rows[:limit] if since_seq else rows[-limit:]
            pinned = [dict(m) for m in self.channel_messages
                      if m.get("channelId") == channel["id"] and m.get("pinned")]
            return {
                "channel": self._channel_view_unlocked(channel),
                "messages": rows,
                "count": len(rows),
                "pinned": pinned[-25:],
                "cursor": rows[-1]["seq"] if rows else since_seq,
                "serverTime": _now(),
            }

    def channel_poll(self, agent_id: str = None, since_seq: int = 0, limit: int = 50,
                     mark_read: bool = True, unread_only: bool = False,
                     include_self: bool = False) -> dict:
        """New channel messages for one agent (or every channel when `agent_id` is None).

        This is the agent-loop inbox: callers pass the cursor they last saw and
        get the messages after it, with `readBy` stamped so a second poll does
        not repeat them.
        """
        limit = max(1, min(int(limit or 50), 500))
        since_seq = int(since_seq or 0)
        now = _now()
        with self.lock:
            resolved = self._resolve_agent_unlocked(agent_id) if agent_id else None
            if resolved:
                channel_ids = {
                    cid for cid, c in self.channels.items()
                    if resolved in (self.servers.get(c.get("serverId"), {}).get("memberIds") or [])
                }
            else:
                channel_ids = set(self.channels.keys())
            rows = []
            for msg in self.channel_messages:
                if int(msg.get("seq") or 0) <= since_seq:
                    continue
                if msg.get("channelId") not in channel_ids:
                    continue
                if resolved and not include_self and msg.get("senderId") == resolved:
                    continue
                if unread_only and resolved and resolved in (msg.get("readBy") or {}):
                    continue
                rows.append(dict(msg))
            # Oldest-first, capped: a caller that pages with the returned cursor
            # must not skip the messages that did not fit in this batch.
            rows = rows[:limit]
            if resolved and mark_read and rows:
                by_id = {m["id"] for m in rows}
                for source in self.channel_messages:
                    if source["id"] in by_id:
                        source.setdefault("readBy", {})[resolved] = now
                for msg in rows:
                    msg.setdefault("readBy", {})[resolved] = now
                self._save()
            cursor = rows[-1]["seq"] if rows else since_seq
            return {
                "agentId": resolved,
                "messages": rows,
                "count": len(rows),
                "channelIds": sorted(channel_ids),
                "cursor": cursor,
                "serverTime": now,
            }

    def channel_feed(self, limit: int = 5, window_seconds: float = 0) -> dict:
        """Newest channel messages across every server (an activity ticker)."""
        limit = max(1, min(int(limit or 5), 50))
        with self.lock:
            # System notices (the seed welcome, bridge announcements) are for the
            # chat window, not for every tool response; keep them out of the feed.
            rows = [m for m in self.channel_messages if m.get("role") != "system"]
            if window_seconds:
                cutoff = _now() - float(window_seconds)
                rows = [m for m in rows if float(m.get("ts") or 0) >= cutoff]
            rows = rows[-limit:]
            return {
                "messages": [dict(m) for m in rows],
                "count": len(rows),
                "cursor": self.seq,
                "serverTime": _now(),
            }

    def channel_search(self, query: str, server_id: str = None, limit: int = 50) -> dict:
        query = _clean(query, 200).strip().lower()
        limit = max(1, min(int(limit or 50), 200))
        with self.lock:
            server = self._server_unlocked(server_id) if server_id else None
            rows = []
            if query:
                for msg in reversed(self.channel_messages):
                    if server and msg.get("serverId") != server["id"]:
                        continue
                    hay = f"{msg.get('sender','')} {msg.get('text','')}".lower()
                    if query in hay:
                        rows.append(dict(msg))
                        if len(rows) >= limit:
                            break
            return {"query": query, "messages": rows, "count": len(rows), "serverId": server["id"] if server else None}

    def pin_channel_message(self, message_id: str, pinned: bool = True) -> dict:
        with self.lock:
            found = None
            for msg in self.channel_messages:
                if msg["id"] == message_id:
                    msg["pinned"] = bool(pinned)
                    found = dict(msg)
                    break
            if not found:
                raise KeyError(f"Unknown channel message: {message_id!r}")
            self._save()
            return found

    def post_dm(
        self,
        to: str = None,
        sender: str = "",
        text: str = "",
        agent_id: str = None,
        role: str = None,
        subject: str = "",
        kind: str = "note",
        priority: str = "normal",
        thread_id: str = None,
    ) -> dict:
        """Post to an agent-bus mailbox thread (the chat UI's DM view).

        `to=None` posts to the public board, `to="all"` broadcasts; anything
        else must name a registered agent, exactly like `post_message`. The
        operator may post without registering; a claimed `agent_id` must exist.
        An `agent_id` with no explicit role is an agent post — an agent must not
        be able to launder its message through the operator's identity.
        """
        if role not in ("operator", "agent", "system"):
            role = "agent" if agent_id else "operator"
        if role == "agent":
            if not agent_id:
                raise ValueError("agentId is required to post as an agent")
            with self.lock:
                agent = self._agent_unlocked(agent_id)
                sender = agent["name"]
        else:
            sender = (sender or ("Operator" if role == "operator" else "Bridge")).strip()
            if not sender:
                raise ValueError("sender is required")
        target = to if to not in ("", None) else None
        # `chat_snapshot` exposes the single open/broadcast mailbox thread with
        # the canonical id `board`. Accept that id when posting back into the
        # thread; treating it as an agent name made the UI's Broadcasts composer
        # fail with "Unknown agent: 'board'". All public aliases intentionally
        # share the same mailbox thread in the legacy agent bus.
        if isinstance(target, str) and target.strip().lower() in ("board", "all", "*", "broadcast"):
            target = None
        with self.lock:
            if target:
                name_match = next(
                    (a["id"] for a in self.agents.values() if a["name"].lower() == str(target).lower()), None)
                if target not in self.agents and not name_match:
                    raise KeyError(f"Unknown agent: {target!r}")
                target = name_match or target     # threads are keyed by agent id
            msg = self.post_message(
                sender=sender,
                body=text,
                to=target,
                subject=subject,
                kind=kind,
                priority=priority,
                thread_id=thread_id,
                meta={"role": role, "senderId": agent_id if role == "agent" else None},
            )
            if role != "agent":
                msg["role"] = role
                msg["senderId"] = None
            else:
                msg["role"] = "agent"
                msg["senderId"] = agent_id
            self._save()
            return msg

    def dm_mark_read(self, dm_id: str, agent_id: str) -> dict:
        """Mark every message in one DM thread read for `agent_id`."""
        if not agent_id:
            raise ValueError("agentId is required")
        with self.lock:
            self._agent_unlocked(agent_id)
            marked = 0
            for msg in self.messages:
                if _dm_key(msg.get("to")) != dm_id:
                    continue
                if agent_id not in (msg.get("readBy") or {}):
                    msg.setdefault("readBy", {})[agent_id] = _now()
                    marked += 1
            self._save()
            return {"dmId": dm_id, "agentId": agent_id, "marked": marked}

    def chat_snapshot(
        self,
        server_id: str = None,
        channel_id: str = None,
        limit: int = 80,
        dm_id: str = None,
    ) -> dict:
        """One round-trip initial state for the Agent Chat UI.

        `channel_id` and `dm_id` are mutually exclusive views: a channel is a
        room in a server, a DM is one mailbox thread (`to` is an agent id,
        "all" for broadcast, or null for the public board).
        """
        with self.lock:
            servers = [self._server_view_unlocked(s) for s in self.servers.values()]
            servers.sort(key=lambda s: (not s.get("default"), s["name"].lower()))
            agents = [self._agent_view_unlocked(a) for a in self.agents.values()]
            active_server = self._server_unlocked(server_id) if server_id else None
            if active_server is None:
                active_server = next((s for s in self.servers.values() if s.get("default")), None)
                if active_server is None and self.servers:
                    active_server = next(iter(self.servers.values()))
            page = max(1, min(int(limit or 80), 500))
            active_channel = None
            if channel_id:
                try:
                    active_channel = self._channel_unlocked(channel_id)
                except KeyError:
                    active_channel = None
            if active_channel is None and active_server:
                channels = [c for c in self.channels.values() if c.get("serverId") == active_server["id"]]
                channels.sort(key=lambda c: (
                    CHANNEL_KINDS.index(c["kind"]) if c["kind"] in CHANNEL_KINDS else 99,
                    0 if c["name"] == "general" else 1,
                    c["name"],
                ))
                active_channel = channels[0] if channels else None
            active_dm = None
            if dm_id:
                active_dm = next((d for d in self._dm_views_unlocked() if d["id"] == dm_id), None)
            messages = []
            if active_dm:
                messages = [
                    dict(m) for m in self.messages
                    if _dm_key(m.get("to")) == active_dm["id"]
                ][-page:]
            elif active_channel:
                messages = [
                    dict(m) for m in self.channel_messages
                    if m.get("channelId") == active_channel["id"]
                ][-page:]
            return {
                "servers": servers,
                "agents": agents,
                "channels": [self._channel_view_unlocked(c) for c in self.channels.values()
                             if c.get("serverId") == (active_server or {}).get("id")],
                "dms": self._dm_views_unlocked(),
                "activeServer": self._server_view_unlocked(active_server) if active_server else None,
                "activeChannel": None if active_dm else (
                    self._channel_view_unlocked(active_channel) if active_channel else None),
                "activeDm": active_dm,
                "messages": messages,
                "cursor": messages[-1]["seq"] if messages else self.seq,
                "serverTime": _now(),
            }

    def _dm_views_unlocked(self) -> list:
        """The agent bus mailbox, grouped into Discord-style DM rows."""
        rows = []
        # The two operator-facing threads always exist, so a broadcast target is
        # discoverable before the first message lands in it.
        buckets = {
            "board": {"id": "board", "to": None, "broadcast": True, "unread": 0, "messages": []},
        }
        for msg in self.messages:
            key = _dm_key(msg.get("to"))
            bucket = buckets.setdefault(key, {
                "id": key,
                "to": None if key == "board" else (None if key == "all" else msg.get("to")),
                "broadcast": key == "all",
                "unread": 0,
                "messages": [],
            })
            bucket["messages"].append(msg)
            if not (msg.get("readBy") or {}):
                bucket["unread"] += 1
        for key, bucket in buckets.items():
            if key == "board":
                bucket["name"] = "Broadcasts"
                bucket["icon"] = "📣"
                bucket["topic"] = "Open posts and broadcasts — every agent can read this thread."
            else:
                target = self.agents.get(bucket["to"]) or {}
                bucket["name"] = target.get("name") or bucket["to"] or key
                bucket["icon"] = "💬"
                bucket["topic"] = "Direct message thread."
                bucket["agent"] = self._agent_view_unlocked(target) if target else None
            bucket["lastMessage"] = dict(bucket["messages"][-1]) if bucket["messages"] else None
            bucket["messageCount"] = len(bucket["messages"])
            bucket.pop("messages", None)
            rows.append(bucket)
        rows.sort(key=lambda d: -float((d["lastMessage"] or {}).get("ts") or 0))
        return rows

    # -- task board ----------------------------------------------------------

    def create_task(
        self,
        title: str,
        detail: str = "",
        created_by: str = "",
        assignee: str = None,
        priority: str = "normal",
        tags=None,
        depends_on=None,
        estimate_minutes: int = None,
        acceptance_criteria=None,
        subtasks=None,
    ) -> dict:
        title = (title or "").strip()
        if not title:
            raise ValueError("title is required")
        if priority not in PRIORITIES:
            priority = "normal"
        with self.lock:
            dependencies = [str(d) for d in (depends_on or [])][:20]
            missing = [d for d in dependencies if d not in self.tasks]
            if missing:
                raise ValueError("unknown dependencies: " + ", ".join(missing))
            normalized_subtasks = _normalize_subtasks(subtasks)
            now = _now()
            task = {
                "id": "task-" + uuid.uuid4().hex[:8],
                "title": _clean(title, 300),
                "detail": _clean(detail),
                "createdBy": created_by or "unknown",
                "assignee": assignee,
                "assignees": ([assignee] if assignee else []),
                "subtasks": normalized_subtasks,
                "status": "todo",
                "priority": priority,
                "tags": [str(t)[:40] for t in (tags or [])][:20],
                "dependsOn": dependencies,
                "acceptanceCriteria": [ _clean(item, 500).strip() for item in (acceptance_criteria or []) if str(item).strip() ][:30],
                "estimateMinutes": int(estimate_minutes) if estimate_minutes else None,
                "created": now,
                "updated": now,
                "lease": None,
                "result": None,
                "artifacts": [],
                "review": None,
                "pulledAt": None,
                "pulledBy": None,
                "history": [{"ts": now, "actor": created_by or "unknown", "action": "created"}],
            }
            self.tasks[task["id"]] = task
            self._emit_unlocked("task.created", {"taskId": task["id"], "title": task["title"], "priority": priority})
            self._save()
            return dict(task)

    def list_tasks(self, status: str = None, assignee: str = None, tag: str = None, include_done: bool = True) -> dict:
        with self.lock:
            self._expire_leases_unlocked()
            rows = list(self.tasks.values())
        if status:
            wanted = {s.strip() for s in status.split(",") if s.strip()}
            rows = [t for t in rows if t["status"] in wanted]
        if not include_done:
            rows = [t for t in rows if t["status"] not in ("done", "cancelled")]
        if assignee:
            rows = [
                t for t in rows
                if t.get("assignee") == assignee
                or assignee in (t.get("assignees") or ())
                or t.get("createdBy") == assignee
            ]
        if tag:
            rows = [t for t in rows if tag in (t.get("tags") or [])]
        rows.sort(key=lambda t: (
            {"in_progress": 0, "blocked": 1, "todo": 2, "done": 3, "cancelled": 4}.get(t["status"], 5),
            _PRIORITY_RANK.get(t.get("priority"), 2),
            t.get("created", 0),
        ))
        now = _now()
        out = []
        for t in rows:
            row = dict(t)
            lease = t.get("lease")
            row["leaseRemainingSeconds"] = round(lease["expiresAt"] - now, 1) if lease and lease.get("expiresAt") else None
            row["blockedBy"] = [d for d in (t.get("dependsOn") or []) if self.tasks.get(d, {}).get("status") != "done"]
            out.append(row)
        return {
            "tasks": out,
            "count": len(out),
            "counts": {
                s: sum(1 for t in self.tasks.values() if t["status"] == s) for s in TASK_STATUSES
            },
            "serverTime": now,
        }

    def _resolve_agent_unlocked(self, agent_id: str) -> str:
        if agent_id in self.agents:
            return agent_id
        match = next((a["id"] for a in self.agents.values() if a["name"].lower() == str(agent_id).lower()), None)
        if not match:
            raise KeyError(f"Unknown agent: {agent_id!r} — register first via action=register")
        return match

    def claim_task(self, task_id: str, agent_id: str, lease_seconds: int = None, subtask_id: str = None) -> dict:
        with self.lock:
            self._expire_leases_unlocked()
            task = self.tasks.get(task_id)
            if not task:
                raise KeyError(f"Unknown task id: {task_id!r}")
            agent_id = self._resolve_agent_unlocked(agent_id)
            if task["status"] in ("done", "cancelled"):
                raise ValueError(f"Task {task_id} is already {task['status']}")
            blocked = [d for d in (task.get("dependsOn") or []) if self.tasks.get(d, {}).get("status") != "done"]
            if blocked:
                raise ValueError(f"Task {task_id} is blocked by incomplete dependencies: {', '.join(blocked)}")
            participants = task.get("participants") or {}
            own_participation = participants.get(agent_id) or {}
            if own_participation.get("lease"):
                raise ValueError("Agent already has an active participant lease; renew or release it instead")
            current = task.get("assignee")
            if current and current != agent_id and task.get("lease"):
                # Legacy task lease remains exclusive to its owner; collaborators receive
                # independent leases and must select a distinct active subtask.
                if not task.get("subtasks"):
                    raise ValueError(f"Task {task_id} is already claimed by {current} until the lease expires")
                active_ids = {p.get("activeSubtaskId") for aid, p in participants.items() if aid != agent_id and p.get("lease")}
                available = next((s for s in task["subtasks"] if s.get("id") == subtask_id), None) if subtask_id else next((s for s in task["subtasks"] if s.get("id") not in active_ids and s.get("status") != "done"), None)
                if not available or available.get("status") == "done" or available.get("id") in active_ids:
                    raise ValueError("Requested subtask is unavailable or already assigned")
                now = _now()
                lease_s = max(1, min(int(lease_seconds or self.default_lease_seconds), 3600))
                participants[agent_id] = {"status": "in_progress", "activeSubtaskId": available["id"], "lease": {"owner": agent_id, "claimedAt": now, "expiresAt": now + lease_s, "seconds": lease_s}, "updated": now}
                available["status"] = "in_progress"
                available["assignee"] = agent_id
                available["lease"] = dict(participants[agent_id]["lease"])
                available["updated"] = now
                task["assignees"] = list(dict.fromkeys((task.get("assignees") or []) + [agent_id]))
                task["updated"] = now
                self._emit_unlocked("task.collaborator_claimed", {"taskId": task_id, "agentId": agent_id, "subtaskId": available["id"]})
                self._save()
                return dict(task)
            first = None
            if task.get("subtasks"):
                active_ids = {p.get("activeSubtaskId") for aid, p in participants.items() if aid != agent_id and p.get("lease")}
                first = next((s for s in task["subtasks"] if s.get("id") == subtask_id), None) if subtask_id else next((s for s in task["subtasks"] if s.get("id") not in active_ids and s.get("status") != "done"), None)
                if subtask_id and (not first or first.get("status") == "done" or first.get("id") in active_ids):
                    raise ValueError("Requested subtask is unavailable or already assigned")
            now = _now()
            lease_s = max(1, min(int(lease_seconds or self.default_lease_seconds), 3600))
            task.update({
                "assignee": agent_id,
                "assignees": list(dict.fromkeys((task.get("assignees") or []) + [agent_id])),
                "status": "in_progress",
                "updated": now,
                "lease": {"owner": agent_id, "claimedAt": now, "expiresAt": now + lease_s, "seconds": lease_s},
            })
            if first:
                first.update({"status": "in_progress", "assignee": agent_id, "lease": dict(task["lease"]), "updated": now})
                task.setdefault("participants", {})[agent_id] = {"status": "in_progress", "activeSubtaskId": first["id"], "lease": dict(task["lease"]), "updated": now}
            task.setdefault("history", []).append({"ts": now, "actor": agent_id, "action": "claimed"})
            self._emit_unlocked("task.claimed", {"taskId": task_id, "agentId": agent_id, "leaseSeconds": lease_s})
            self._save()
            return dict(task)

    def complete_subtask(self, task_id: str, subtask_id: str, agent_id: str, result: str = "") -> dict:
        """Record completion only for the participant holding the active subtask lease."""
        with self.lock:
            self._expire_leases_unlocked()
            task = self.tasks.get(task_id)
            if not task:
                raise KeyError(f"Unknown task id: {task_id!r}")
            agent_id = self._resolve_agent_unlocked(agent_id)
            participant = (task.get("participants") or {}).get(agent_id)
            if not participant or not participant.get("lease") or participant.get("activeSubtaskId") != subtask_id:
                raise ValueError("Agent has no active lease for this subtask")
            lease = participant["lease"]
            if lease.get("owner") != agent_id or float(lease.get("expiresAt") or 0) <= _now():
                raise ValueError("Subtask lease is expired or not owned by this agent")
            subtask = next((row for row in task.get("subtasks", []) if row.get("id") == subtask_id), None)
            if not subtask:
                raise KeyError(f"Unknown subtask id: {subtask_id!r}")
            now = _now()
            subtask.update({"status": "done", "result": _clean(result), "updated": now})
            participant.update({"status": "done", "activeSubtaskId": None, "lease": None, "updated": now})
            task["updated"] = now
            task.setdefault("history", []).append({"ts": now, "actor": agent_id, "action": "subtask_done", "subtaskId": subtask_id})
            self._emit_unlocked("task.subtask_done", {"taskId": task_id, "subtaskId": subtask_id, "agentId": agent_id})
            self._save()
            return dict(task)

    def renew_task(self, task_id: str, agent_id: str, lease_seconds: int = None) -> dict:
        with self.lock:
            self._expire_leases_unlocked()
            task = self.tasks.get(task_id)
            if not task:
                raise KeyError(f"Unknown task id: {task_id!r}")
            lease = task.get("lease") or {}
            if lease.get("owner") != agent_id:
                resolved = self._resolve_agent_unlocked(agent_id)
                participant = (task.get("participants") or {}).get(resolved)
                participant_lease = (participant or {}).get("lease") or {}
                if participant_lease.get("owner") != resolved:
                    raise ValueError("Only a current task or participant lease owner can renew")
                lease_s = max(1, min(int(lease_seconds or participant_lease.get("seconds") or self.default_lease_seconds), 3600))
                participant_lease["seconds"] = lease_s
                participant_lease["expiresAt"] = _now() + lease_s
                participant["lease"] = participant_lease
                participant["updated"] = _now()
                active_id = participant.get("activeSubtaskId")
                subtask = next((row for row in task.get("subtasks", []) if row.get("id") == active_id), None)
                if subtask:
                    subtask["lease"] = dict(participant_lease)
                    subtask["updated"] = participant["updated"]
                task["updated"] = participant["updated"]
                self._save()
                return dict(task)
            lease_s = max(1, min(int(lease_seconds or lease.get("seconds") or self.default_lease_seconds), 3600))
            lease["seconds"] = lease_s
            lease["expiresAt"] = _now() + lease_s
            task["lease"] = lease
            task["updated"] = _now()
            self._save()
            return dict(task)

    def release_task(self, task_id: str, agent_id: str, note: str = "") -> dict:
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                raise KeyError(f"Unknown task id: {task_id!r}")
            lease = dict(task.get("lease") or {})
            self._expire_leases_unlocked()
            if lease.get("owner") != agent_id:
                resolved = self._resolve_agent_unlocked(agent_id)
                participants = task.get("participants") or {}
                participant = participants.get(resolved)
                participant_lease = (participant or {}).get("lease") or {}
                if participant_lease.get("owner") != resolved or float(participant_lease.get("expiresAt") or 0) <= _now():
                    raise ValueError("Only the current unexpired lease owner can release this task/subtask")
                active_id = participant.get("activeSubtaskId")
                subtask = next((row for row in task.get("subtasks", []) if row.get("id") == active_id), None)
                if subtask and subtask.get("status") == "in_progress" and subtask.get("assignee") == resolved:
                    subtask.update({"status": "todo", "assignee": None, "lease": None, "updated": _now()})
                participants.pop(resolved, None)
                self._prune_assignee_unlocked(task, resolved)
                task["updated"] = _now()
                task.setdefault("history", []).append({"ts": task["updated"], "actor": resolved, "action": "subtask_released", "subtaskId": active_id, "note": note})
                self._emit_unlocked("task.subtask_released", {"taskId": task_id, "agentId": resolved, "subtaskId": active_id})
                self._save()
                return dict(task)
            if lease and float(lease.get("expiresAt") or 0) <= _now():
                raise ValueError("Only the current unexpired lease owner can release this task")
            participant = (task.get("participants") or {}).pop(agent_id, None)
            if participant and participant.get("activeSubtaskId"):
                subtask = next((row for row in task.get("subtasks", []) if row.get("id") == participant["activeSubtaskId"]), None)
                if subtask and subtask.get("status") == "in_progress" and subtask.get("assignee") == agent_id:
                    subtask.update({"status": "todo", "assignee": None, "lease": None, "updated": _now()})
            task.update({"assignee": None, "status": "todo", "lease": None, "updated": _now()})
            self._prune_assignee_unlocked(task, agent_id)
            task.setdefault("history", []).append({"ts": _now(), "actor": agent_id, "action": "released", "note": note})
            self._emit_unlocked("task.released", {"taskId": task_id, "agentId": agent_id})
            self._save()
            return dict(task)

    def update_task(self, task_id: str, actor: str = "unknown", **changes) -> dict:
        allowed = {"status", "priority", "assignee", "detail", "tags", "dependsOn", "title", "acceptanceCriteria"}
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                raise KeyError(f"Unknown task id: {task_id!r}")
            if changes.get("status") and changes["status"] not in TASK_STATUSES:
                raise ValueError(f"status must be one of {', '.join(TASK_STATUSES)}")
            if changes.get("priority") and changes["priority"] not in PRIORITIES:
                raise ValueError(f"priority must be one of {', '.join(PRIORITIES)}")
            if "dependsOn" in changes and changes["dependsOn"] is not None:
                dependencies = list(dict.fromkeys(str(d) for d in (changes["dependsOn"] or [])))[:20]
                missing = [d for d in dependencies if d not in self.tasks]
                if missing:
                    raise ValueError("unknown dependencies: " + ", ".join(missing))
                if task_id in dependencies:
                    raise ValueError("a task cannot depend on itself")
                graph = {tid: list(t.get("dependsOn") or []) for tid, t in self.tasks.items()}
                graph[task_id] = dependencies
                def reaches(start, target, seen):
                    if start == target:
                        return True
                    if start in seen:
                        return False
                    seen.add(start)
                    return any(reaches(child, target, seen) for child in graph.get(start, []))
                if any(reaches(dep, task_id, set()) for dep in dependencies):
                    raise ValueError("dependency change would create a cycle")
                changes["dependsOn"] = dependencies
            if "acceptanceCriteria" in changes and changes["acceptanceCriteria"] is not None:
                value = changes["acceptanceCriteria"]
                if not isinstance(value, list):
                    raise ValueError("acceptanceCriteria must be a list of strings")
                changes["acceptanceCriteria"] = [_clean(v, 500).strip() for v in value if str(v).strip()][:30]
            for key, value in changes.items():
                if key in allowed and value is not None:
                    if key in ("detail", "title"):
                        value = _clean(value, 300 if key == "title" else 8000)
                    task[key] = value
            task["updated"] = _now()
            task.setdefault("history", []).append({"ts": _now(), "actor": actor, "action": "updated", "changes": sorted(changes)})
            self._emit_unlocked("task.updated", {"taskId": task_id, "actor": actor, "changes": sorted(changes)})
            self._save()
            return dict(task)

    def raise_facility_breach(self, task_id: str, actor: str = "operator", reason: str = "") -> dict:
        """Escalate a facility task and release every active lease for containment work."""
        reason = _clean(reason, 1000).strip()
        if not reason:
            raise ValueError("a brief breach reason is required")
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                raise KeyError(f"Unknown task id: {task_id!r}")
            if task.get("status") in ("done", "cancelled"):
                raise ValueError("finished work cannot be declared as a live breach")
            existing_tags = list(dict.fromkeys(
                str(tag)[:40] for tag in (task.get("tags") or []) if str(tag).strip()))
            existing_tag_set = set(existing_tags)
            if not {"facility-mode", "facility-abnormality"}.issubset(existing_tag_set):
                raise ValueError("task must be registered as a Facility abnormality before declaring a breach")
            if "facility-breach" in existing_tag_set:
                raise ValueError("task already has an open facility breach")
            required_tags = ("facility-mode", "facility-abnormality", "facility-breach")
            tags = [tag for tag in existing_tags if tag not in required_tags][:17]
            tags.extend(required_tags)
            # Release the primary worker and every collaborative subtask lease.
            # A breach is a handoff boundary; agents must claim the explicit
            # suppression order instead of continuing under a stale assignment.
            subtasks = task.get("subtasks") or []
            for participant in (task.get("participants") or {}).values():
                subtask_id = participant.get("activeSubtaskId") if isinstance(participant, dict) else None
                subtask = next((row for row in subtasks if row.get("id") == subtask_id), None)
                if subtask and subtask.get("status") == "in_progress":
                    subtask.update({"status": "todo", "assignee": None, "lease": None, "updated": _now()})
            for subtask in subtasks:
                if subtask.get("status") == "in_progress":
                    subtask.update({"status": "todo", "assignee": None, "lease": None, "updated": _now()})
            now = _now()
            task.update({
                "status": "blocked", "priority": "critical", "assignee": None,
                "assignees": [], "participants": {}, "lease": None,
                "tags": tags, "updated": now,
            })
            task["detail"] = _clean((task.get("detail") or "").rstrip()
                                     + "\n\nBreach report: " + reason, 8000)
            task.setdefault("history", []).append({
                "ts": now, "actor": _clean(actor or "operator", 120),
                "action": "facility_breach", "reason": reason,
            })
            self._emit_unlocked("task.facility_breach", {
                "taskId": task_id, "title": task.get("title"),
                "actor": _clean(actor or "operator", 120),
            })
            self._save()
            return dict(task)

    def seal_facility_breach(self, task_id: str, suppression_task_id: str,
                             actor: str = "operator", note: str = "") -> dict:
        """Seal a breach only after its linked suppression task is agent-approved."""
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                raise KeyError(f"Unknown task id: {task_id!r}")
            suppression = self.tasks.get(suppression_task_id)
            if not suppression:
                raise KeyError(f"Unknown suppression task id: {suppression_task_id!r}")
            tags = set(str(tag) for tag in (task.get("tags") or []))
            suppression_tags = set(str(tag) for tag in (suppression.get("tags") or []))
            if "facility-breach" not in tags:
                raise ValueError("task has no open facility breach")
            if ("facility-suppression" not in suppression_tags
                    or f"facility-source:{task_id}" not in suppression_tags):
                raise ValueError("suppression task is not linked to this abnormality")
            if suppression.get("status") != "done" or (suppression.get("review") or {}).get("state") != "approved":
                raise ValueError("the linked suppression order must be completed and approved before sealing")
            now = _now()
            clean_tags = list(dict.fromkeys(
                str(tag)[:40] for tag in (task.get("tags") or [])
                if str(tag) not in ("facility-breach", "facility-contained")))
            clean_tags = clean_tags[:19] + ["facility-contained"]
            report = _clean(note, 1000).strip()
            task.update({
                "status": "done", "assignee": None, "assignees": [],
                "participants": {}, "lease": None, "tags": clean_tags,
                "result": _clean("Containment sealed via " + suppression_task_id
                                  + (": " + report if report else ""), 4000),
                "completedAt": now, "updated": now, "review": None,
            })
            task.setdefault("history", []).append({
                "ts": now, "actor": _clean(actor or "operator", 120),
                "action": "facility_sealed", "suppressionTaskId": suppression_task_id,
                "note": report,
            })
            self._emit_unlocked("task.facility_sealed", {
                "taskId": task_id, "suppressionTaskId": suppression_task_id,
                "actor": _clean(actor or "operator", 120),
            })
            self._save()
            return dict(task)

    def complete_task(self, task_id: str, agent_id: str, result: str = "", artifacts=None, status: str = "done") -> dict:
        if status not in ("done", "cancelled"):
            raise ValueError("complete status must be 'done' or 'cancelled'")
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                raise KeyError(f"Unknown task id: {task_id!r}")
            prior_lease = dict(task.get("lease") or {})
            self._expire_leases_unlocked()
            lease_owner = prior_lease.get("owner")
            if prior_lease and (lease_owner != agent_id or float(prior_lease.get("expiresAt") or 0) <= _now()):
                raise ValueError(f"Task {task_id} has no active lease for {agent_id}")
            if not prior_lease and task.get("assignee") not in (None, agent_id):
                raise ValueError(f"Task {task_id} is assigned to {task.get('assignee')}")
            if not prior_lease and int(task.get("leaseExpiries") or 0) > 0 and task.get("status") != "in_progress":
                raise ValueError(f"Task {task_id} lease expired; claim it again before completion")
            unfinished = [row.get("id") for row in (task.get("subtasks") or []) if row.get("status") != "done"]
            if status == "done" and unfinished:
                raise ValueError("Cannot complete major task while subtasks remain unfinished: " + ", ".join(unfinished))
            now = _now()
            task.update({
                "status": status,
                "assignee": task.get("assignee") or agent_id,
                "result": _clean(result),
                "artifacts": [str(a)[:500] for a in (artifacts or [])][:50],
                "lease": None,
                "updated": now,
                "completedAt": now,
            })
            task.setdefault("history", []).append({"ts": now, "actor": agent_id, "action": status})
            self._emit_unlocked(f"task.{status}", {"taskId": task_id, "agentId": agent_id, "title": task["title"]})
            self._save()
            return dict(task)

    def pull_task(self, task_id: str, actor: str = "operator") -> dict:
        """Hand a finished task's result and artifacts to the caller.

        Pulling is a *read* of the work product plus a marker that someone took it
        off the board. It never changes the task's status, so a pull cannot silently
        complete, reopen or delete work — only `task_review` can do that. The marker
        is what the canvas shows as "pulled" and what the review queue stops nagging
        about.
        """
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                raise KeyError(f"Unknown task id: {task_id!r}")
            if task.get("status") not in ("done", "cancelled"):
                raise ValueError(
                    f"Task {task_id} is {task.get('status')}, not finished; only done/cancelled "
                    "tasks have a result to pull")
            now = _now()
            task["pulledAt"] = now
            task["pulledBy"] = actor or "operator"
            task["updated"] = now
            task.setdefault("history", []).append({"ts": now, "actor": task["pulledBy"], "action": "pulled"})
            self._emit_unlocked("task.pulled", {"taskId": task_id, "actor": task["pulledBy"],
                                                "title": task.get("title")})
            self._save()
            return {
                "task": dict(task),
                "result": task.get("result") or "",
                "artifacts": list(task.get("artifacts") or []),
                "pulledAt": now,
                "pulledBy": task["pulledBy"],
                "review": task.get("review"),
            }

    def review_task(self, task_id: str, actor: str = "operator", decision: str = "approved",
                    note: str = "") -> dict:
        """Accept a finished task, or send it back with `changes_requested`.

        `approved` records the verdict and leaves the task done; `changes_requested`
        reopens it as `todo` so the assignee's next claim sees it again. The review
        object is separate from the task's status so an approval never has to be
        guessed from `status == "done"`.
        """
        decision = str(decision or "approved").strip().lower()
        if decision not in ("approved", "changes_requested"):
            raise ValueError("decision must be 'approved' or 'changes_requested'")
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                raise KeyError(f"Unknown task id: {task_id!r}")
            if task.get("status") not in ("done", "cancelled"):
                raise ValueError(f"Task {task_id} is {task.get('status')}; review only finished work")
            now = _now()
            review = {"state": decision, "by": actor or "operator", "at": now,
                      "note": _clean(note, 2000)}
            task["review"] = review
            task["updated"] = now
            if decision == "changes_requested":
                task["status"] = "todo"
                task["lease"] = None
                task.setdefault("history", []).append(
                    {"ts": now, "actor": review["by"], "action": "changes_requested", "note": review["note"]})
                self._emit_unlocked("task.reopened", {"taskId": task_id, "actor": review["by"],
                                                      "title": task.get("title")})
            else:
                task.setdefault("history", []).append(
                    {"ts": now, "actor": review["by"], "action": "approved", "note": review["note"]})
                self._emit_unlocked("task.approved", {"taskId": task_id, "actor": review["by"],
                                                      "title": task.get("title")})
            self._save()
            return dict(task)

    def delete_task(self, task_id: str, actor: str = "unknown") -> dict:
        with self.lock:
            task = self.tasks.pop(task_id, None)
            if not task:
                raise KeyError(f"Unknown task id: {task_id!r}")
            self._emit_unlocked("task.deleted", {"taskId": task_id, "actor": actor})
            self._save()
            return {"deleted": task_id}

    # -- feed / export -------------------------------------------------------

    def feed(self, since: int = 0, limit: int = 100) -> dict:
        limit = max(1, min(int(limit or 100), 500))
        with self.lock:
            rows = [e for e in self.events if e["seq"] > since][-limit:]
            seq = self.seq
        return {"events": rows, "count": len(rows), "cursor": seq}

    def sweep_stale(self, offline_seconds: float = 900, now: float = None) -> dict:
        """Release tasks held by agents that stopped reporting.

        A crashed agent keeps its lease until it expires (15 minutes by default), which
        makes the board look busy while nothing moves. This sweep is the escape hatch:
        it only touches tasks whose owner has been silent for `offline_seconds`, never
        tasks held by an agent that is still heart-beating.
        """
        offline_seconds = float(offline_seconds or 900)
        now = float(now if now is not None else _now())
        released = []
        subtasks_released = []
        stale_agents = []
        with self.lock:
            self._expire_leases_unlocked()
            for agent in self.agents.values():
                last_seen = float(agent.get("lastSeen") or 0)
                if (now - last_seen) >= offline_seconds:
                    stale_agents.append(agent)
            stale_ids = {a["id"] for a in stale_agents}
            if not stale_agents:
                self.last_sweep_at = now
                self._save()
                return {"released": [], "subtasksReleased": [], "agents": [], "agentsReaped": 0,
                        "tasksReaped": 0, "subtasksReaped": 0, "alerted": False, "sweptAt": now}

            for task in self.tasks.values():
                if task.get("status") not in ("in_progress", "todo"):
                    continue
                participants = task.get("participants") or {}
                for pid in list(participants.keys()):
                    if pid not in stale_ids:
                        continue
                    part = participants[pid]
                    if not part.get("lease"):
                        continue
                    sub_id = part.get("activeSubtaskId")
                    sub = next((row for row in task.get("subtasks", []) if row.get("id") == sub_id), None)
                    if sub and sub.get("status") == "in_progress" and sub.get("assignee") == pid:
                        sub.update({"status": "todo", "assignee": None, "lease": None, "updated": now})
                    participants.pop(pid, None)
                    self._prune_assignee_unlocked(task, pid)
                    task["updated"] = now
                    task.setdefault("history", []).append(
                        {"ts": now, "actor": "sweeper", "action": "subtask_reaped",
                         "subtaskId": sub_id, "previousAssignee": pid}
                    )
                    self._emit_unlocked("task.subtask_reaped", {
                        "taskId": task["id"], "subtaskId": sub_id, "previousAssignee": pid,
                    })
                    subtasks_released.append({
                        "taskId": task["id"], "subtaskId": sub_id, "previousAssignee": pid,
                    })
                if task.get("status") != "in_progress":
                    continue
                owner = (task.get("lease") or {}).get("owner") or task.get("assignee")
                if owner not in stale_ids:
                    continue
                task.update({"status": "todo", "assignee": None, "lease": None, "updated": now})
                task["leaseExpiries"] = int(task.get("leaseExpiries", 0)) + 1
                self._prune_assignee_unlocked(task, owner)
                task.setdefault("history", []).append(
                    {"ts": now, "actor": "sweeper", "action": "reaped", "previousAssignee": owner}
                )
                released.append({"taskId": task["id"], "title": task.get("title"), "previousAssignee": owner})

            self.agents_reaped += len({r["previousAssignee"] for r in released})
            self.tasks_reaped += len(released)
            self.subtasks_reaped += len(subtasks_released)
            self.last_sweep_at = now
            if released:
                names = sorted({a["name"] for a in stale_agents})
                listing = ", ".join(f"{r['taskId']} ({r.get('title') or 'untitled'})" for r in released)
                self.post_message(
                    sender="sweeper",
                    subject="Stale agent tasks released",
                    body=f"{len(released)} task(s) released from offline agents "
                         f"({', '.join(names)}): {listing}",
                    to=None,
                    kind="alert",
                    priority="high",
                )
            self._emit_unlocked("bus.sweep", {
                "released": len(released), "subtasksReleased": len(subtasks_released),
                "agents": len(stale_ids), "offlineSeconds": offline_seconds,
            })
            self._save()

        return {"released": released, "subtasksReleased": subtasks_released,
                "agents": sorted(a["name"] for a in stale_agents),
                "agentsReaped": len(stale_ids), "tasksReaped": len(released),
                "subtasksReaped": len(subtasks_released),
                "alerted": bool(released), "sweptAt": now}

    def export_handoff(self, path: str = None, include_done: bool = True,
                       since: int = 0, summary_only: bool = False) -> dict:
        """Render a markdown brief that any next agent (or human) can pick up."""
        with self.lock:
            agents = [self._agent_view_unlocked(a) for a in self.agents.values()]
            board = self.list_tasks(include_done=include_done)
            since = int(since or 0)
            messages = [m for m in self.messages if int(m.get("seq") or 0) > since][-25:]
            if since > 0:
                # Cursor -> wall clock: the newest timestamp we handed out at that seq point.
                cutoff = 0.0
                for message in self.messages:
                    if int(message.get("seq") or 0) <= since:
                        cutoff = max(cutoff, float(message.get("ts") or 0))
                for event in self.events:
                    if int(event.get("seq") or 0) <= since:
                        cutoff = max(cutoff, float(event.get("ts") or 0))
                open_tasks = [t for t in board["tasks"] if t.get("status") in ("todo", "in_progress", "blocked")]
                recent = [t for t in board["tasks"] if float(t.get("updated") or 0) > cutoff]
                merged = {t["id"]: t for t in open_tasks}
                merged.update({t["id"]: t for t in recent})
                board = {"tasks": list(merged.values()), "count": len(merged)}
            stats = self.stats()

        lines = [
            "# Agent handoff brief",
            "",
            f"Generated: {time.strftime('%Y-%m-%d %H:%M:%S')}  ·  bus v{BUS_VERSION}"
            + (f"  ·  incremental since seq {since}" if since else ""),
            "",
            "## Roster",
            "",
        ]
        if agents:
            lines += ["| Agent | Role | Status | Open tasks | Capabilities |", "|---|---|---|---|---|"]
            for a in agents:
                lines.append(
                    f"| {a['name']} (`{a['id']}`) | {a['role']} | {a['status']} | {a['openTasks']} | "
                    f"{', '.join(a.get('capabilities') or []) or '—'} |"
                )
        else:
            lines.append("_No agents registered yet._")

        lines += ["", "## Task board", ""]
        if board["tasks"]:
            for t in board["tasks"]:
                mark = {"done": "x"}.get(t["status"], " ")
                owner = f" — @{t['assignee']}" if t.get("assignee") else ""
                lines.append(f"- [{mark}] **{t['title']}** ({t['status']}, {t['priority']}){owner}  ")
                if summary_only:
                    continue
                if t.get("detail"):
                    lines.append(f"  {t['detail']}")
                if t.get("result"):
                    lines.append(f"  _Result:_ {t['result']}")
                for artifact in (t.get("artifacts") or [])[:5]:
                    lines.append(f"  _Artifact:_ {artifact}")
        else:
            lines.append("_Task board is empty._")

        if summary_only:
            messages = []
        lines += ["", "## Recent messages", ""]
        if messages:
            for m in messages:
                target = m.get("to") or "broadcast"
                lines.append(
                    f"- **{m['from']} → {target}** [{m['kind']}/{m['priority']}] "
                    f"{m.get('subject') or '(no subject)'}: {m.get('body', '')[:400]}"
                )
        else:
            lines.append("_No messages._")

        lines += [
            "",
            "## Live bus stats",
            "",
            f"- agents: {stats['agents']} ({stats['agentsOnline']} online)",
            f"- tasks: {stats['tasks']} total · " + ", ".join(f"{k}={v}" for k, v in stats["taskCounts"].items()),
            f"- messages: {stats['messages']}",
            "",
            "Pick a task with `agent_bus {action:'task_claim', taskId:'…', agentId:'…'}`, "
            "or post status with `agent_bus {action:'post', …}`.",
            "",
        ]
        text = "\n".join(lines)
        target = None
        if path:
            # v6.1.0 (P0-S4): this used to be `Path(path).write_text(...)`, which
            # made `agent_bus {action:"export", path:"~/.bashrc"}` an arbitrary
            # file-write primitive reachable from any MCP client — and the write
            # lands *before* the caller ever sees the markdown. Confine it to an
            # import root (the repo, the temp dir, or whatever the operator lists
            # in BRIDGE_IMPORT_ROOTS) exactly like `import_image`'s `saveFile`.
            from mcp_core import safe_import_path
            target = safe_import_path(path, must_exist=False)
            if target.is_dir():
                raise ValueError(f"export path is a directory: {target}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        return {"markdown": text, "path": str(target) if target else None, "bytes": len(text.encode("utf-8"))}

    def stats(self) -> dict:
        with self.lock:
            self._expire_leases_unlocked()
            agents = [self._agent_view_unlocked(a) for a in self.agents.values()]
            unread_chat = sum(
                1 for m in self.direct_chat
                if m.get("role") == "operator" and not m.get("deliveredToAgent")
            )
            return {
                "version": BUS_VERSION,
                "agents": len(agents),
                "agentsOnline": sum(1 for a in agents if a["online"]),
                "tasks": len(self.tasks),
                "taskCounts": {s: sum(1 for t in self.tasks.values() if t["status"] == s) for s in TASK_STATUSES},
                "messages": len(self.messages),
                "directChatMessages": len(self.direct_chat),
                "directChatUnread": unread_chat,
                "pinnedDirectivesCount": len(self.pinned_directives),
                "servers": len(self.servers),
                "channels": len(self.channels),
                "channelMessages": len(self.channel_messages),
                "events": len(self.events),
                "cursor": self.seq,
                "unreadTotal": sum(a["inboxUnread"] for a in agents),
                "agentsReaped": self.agents_reaped,
                "tasksReaped": self.tasks_reaped,
                "lastSweepAt": self.last_sweep_at,
                "serverTime": _now(),
            }

    # -- single entry point used by the HTTP + MCP layers ---------------------

    def handle(self, payload: dict) -> dict:
        action = (payload or {}).get("action", "stats")
        p = payload or {}
        if action == "register":
            return self.register_agent(
                name=p.get("name") or p.get("agent") or "agent",
                role=p.get("role") or "agent",
                capabilities=p.get("capabilities"),
                agent_id=p.get("agentId"),
                ttl=p.get("ttl"),
                meta=p.get("meta"),
            )
        if action == "heartbeat":
            return self.heartbeat(p.get("agentId") or p.get("agent"), p.get("status"))
        if action == "status":
            if p.get("agentId") and p.get("status"):
                return self.set_status(p["agentId"], p["status"])
            return self.stats()
        if action in ("agents", "list_agents"):
            return self.list_agents(bool(p.get("includeOffline", True)))
        if action in ("post", "send"):
            return self.post_message(
                sender=p.get("agentId") or p.get("from") or p.get("agent"),
                body=p.get("body") or p.get("message"),
                to=p.get("to"),
                subject=p.get("subject"),
                kind=p.get("kind") or "note",
                priority=p.get("priority") or "normal",
                thread_id=p.get("threadId"),
                meta=p.get("meta"),
            )
        if action == "inbox":
            return self.inbox(
                p.get("agentId") or p.get("agent"),
                since=int(p.get("since") or 0),
                limit=int(p.get("limit") or 50),
                unread_only=bool(p.get("unreadOnly")),
                include_broadcast=p.get("includeBroadcast", True),
            )
        if action == "thread":
            return self.read_thread(p.get("threadId") or p.get("id"))
        if action == "mark_read":
            return self.mark_read(
                p.get("agentId") or p.get("agent"),
                p.get("messageIds"),
                bool(p.get("all")),
            )
        if action in ("tasks", "list_tasks"):
            return self.list_tasks(
                p.get("status"), p.get("assignee"), p.get("tag"),
                include_done=p.get("includeDone", True),
            )
        if action == "task_create":
            return self.create_task(
                title=p.get("title"),
                detail=p.get("detail"),
                created_by=p.get("agentId") or p.get("createdBy") or "unknown",
                assignee=p.get("assignee"),
                priority=p.get("priority") or "normal",
                tags=p.get("tags"),
                depends_on=p.get("dependsOn"),
                estimate_minutes=p.get("estimateMinutes"),
                acceptance_criteria=p.get("acceptanceCriteria"),
                subtasks=p.get("subtasks"),
            )
        if action == "task_claim":
            return self.claim_task(p.get("taskId") or p.get("id"), p.get("agentId") or p.get("agent"), p.get("leaseSeconds"), p.get("subtaskId"))
        if action == "task_renew":
            return self.renew_task(p.get("taskId") or p.get("id"), p.get("agentId") or p.get("agent"), p.get("leaseSeconds"))
        if action == "task_release":
            return self.release_task(p.get("taskId") or p.get("id"), p.get("agentId") or p.get("agent"), p.get("note") or "")
        if action == "task_pull":
            return self.pull_task(p.get("taskId") or p.get("id"),
                                  p.get("actor") or p.get("agentId") or "operator")
        if action == "task_review":
            return self.review_task(p.get("taskId") or p.get("id"),
                                    p.get("actor") or p.get("agentId") or "operator",
                                    p.get("decision") or "approved",
                                    p.get("note") or "")
        if action == "task_update":
            return self.update_task(
                p.get("taskId") or p.get("id"),
                actor=p.get("agentId") or p.get("actor") or "unknown",
                **{k: p.get(k) for k in ("status", "priority", "assignee", "detail", "tags", "dependsOn", "title", "acceptanceCriteria") if k in p},
            )
        if action == "task_subtask_complete":
            return self.complete_subtask(
                p.get("taskId") or p.get("id"), p.get("subtaskId"),
                p.get("agentId") or p.get("agent"), result=p.get("result") or "")
        if action == "task_complete":
            return self.complete_task(
                p.get("taskId") or p.get("id"),
                p.get("agentId") or p.get("agent"),
                result=p.get("result") or "",
                artifacts=p.get("artifacts"),
                status=p.get("status") or "done",
            )
        if action == "task_delete":
            return self.delete_task(p.get("taskId") or p.get("id"), p.get("actor") or "unknown")
        if action in ("feed", "events"):
            return self.feed(int(p.get("since") or 0), int(p.get("limit") or 100))
        if action in ("export", "handoff"):
            return self.export_handoff(
                p.get("path"),
                bool(p.get("includeDone", True)),
                since=int(p.get("since") or 0),
                summary_only=bool(p.get("summaryOnly")),
            )
        if action in ("sweep", "sweep_stale"):
            return self.sweep_stale(p.get("offlineSeconds") or 900)
        if action == "public_intent":
            agent_id = str(p.get("agentId") or p.get("agent") or "").strip()
            if not agent_id:
                raise ValueError("public_intent requires a registered agentId")
            task_id = str(p.get("taskId") or "").strip()
            with self.lock:
                resolved = self._resolve_agent_unlocked(agent_id)
                sender = self.agents[resolved].get("name") or resolved
                if task_id and task_id not in self.tasks:
                    raise KeyError(f"Unknown task id: {task_id!r}")
            intent_meta = {"kind": "public_intent", "authored": True}
            if task_id:
                intent_meta["taskId"] = task_id
            return self.chat_send(
                sender=sender, text=p.get("text") or "", role="agent", priority="normal",
                ack_operator=False, meta=intent_meta, agent_id=resolved,
                _verified_public_intent=True,
            )
        if action in ("chat_send", "direct_chat_send"):
            return self.chat_send(
                sender=p.get("sender") or p.get("agentId") or p.get("from") or ("Operator" if p.get("role") == "operator" else "Agent"),
                text=p.get("text") or p.get("body") or p.get("message") or "",
                role=p.get("role") or "agent",
                priority=p.get("priority") or "normal",
                pinned=bool(p.get("pinned")),
                reply_to=p.get("replyTo"),
                ack_operator=bool(p.get("ackOperator", True)),
                meta=p.get("meta"),
                to_agent=p.get("toAgent") or p.get("to"),
                agent_id=p.get("agentId"),
            )
        if action in ("chat_history", "direct_chat", "chat_list"):
            return self.chat_history(
                limit=int(p.get("limit") or 80),
                since_seq=int(p.get("since") or 0),
                unread_for_agent=bool(p.get("unreadOnly")),
            )
        if action in ("chat_poll", "chat_pop"):
            return self.chat_pop_unread_for_agent(
                delivered_via=str(p.get("deliveredVia") or "agent_bus"),
                mark_delivered=bool(p.get("markDelivered", True)),
                agent_id=p.get("agentId"),
            )
        if action in ("chat_ack", "chat_clear_pins"):
            return self.chat_ack(
                message_ids=p.get("messageIds"),
                clear_pins=bool(p.get("clearPins") or action == "chat_clear_pins"),
                unpin_id=p.get("unpinId"),
                agent_id=p.get("agentId"),
            )
        # -- Discord-style chat servers & channels ---------------------------
        if action in ("servers", "chat_servers", "chat_snapshot"):
            if action == "chat_snapshot":
                return self.chat_snapshot(
                    server_id=p.get("serverId"),
                    channel_id=p.get("channelId"),
                    limit=int(p.get("limit") or 80),
                )
            return self.list_servers(bool(p.get("includeOffline", True)))
        if action == "server_create":
            return self.create_server(
                name=p.get("name") or p.get("server"),
                icon=p.get("icon"),
                topic=p.get("topic") or "",
                created_by=p.get("createdBy") or p.get("agentId") or "operator",
                agent_id=p.get("agentId"),
            )
        if action == "server_delete":
            return self.delete_server(
                p.get("serverId") or p.get("id"), p.get("actor") or p.get("agentId") or "operator",
            )
        if action in ("server_join", "server_leave"):
            fn = self.join_server if action == "server_join" else self.leave_server
            return fn(p.get("serverId") or p.get("id"), p.get("agentId") or p.get("agent"))
        if action == "channel_create":
            return self.create_channel(
                p.get("serverId") or p.get("id"),
                name=p.get("name") or p.get("channel"),
                topic=p.get("topic") or "",
                kind=p.get("kind") or "text",
                created_by=p.get("createdBy") or p.get("agentId") or "operator",
                agent_id=p.get("agentId"),
            )
        if action == "channel_delete":
            return self.delete_channel(
                p.get("channelId") or p.get("id"), p.get("actor") or p.get("agentId") or "operator",
            )
        if action in ("channel_post", "chat_post"):
            return self.post_channel_message(
                p.get("channelId") or p.get("id"),
                sender=p.get("sender") or p.get("agentId") or p.get("from") or "Agent",
                text=p.get("text") or p.get("body") or p.get("message") or "",
                role=p.get("role") or "agent",
                agent_id=p.get("agentId"),
                reply_to=p.get("replyTo"),
                pinned=bool(p.get("pinned")),
                meta=p.get("meta"),
            )
        if action == "channel_history":
            # Read-only: `since` is a cursor here, never a write.
            return self.channel_history(
                p.get("channelId") or p.get("id"),
                limit=int(p.get("limit") or 80),
                since_seq=int(p.get("since") or 0),
            )
        if action == "channel_poll":
            return self.channel_poll(
                agent_id=p.get("agentId") or p.get("agent"),
                since_seq=int(p.get("since") or p.get("sinceSeq") or 0),
                limit=int(p.get("limit") or 50),
                mark_read=bool(p.get("markRead", True)),
                unread_only=bool(p.get("unreadOnly")),
                include_self=bool(p.get("includeSelf", False)),
            )
        if action in ("channel_search", "chat_search"):
            return self.channel_search(
                p.get("query") or p.get("q") or "",
                server_id=p.get("serverId"),
                limit=int(p.get("limit") or 50),
            )
        if action == "channel_feed":
            return self.channel_feed(
                limit=int(p.get("limit") or 5),
                window_seconds=float(p.get("windowSeconds") or 0),
            )
        if action == "channel_pin":
            return self.pin_channel_message(
                p.get("messageId") or p.get("id"),
                pinned=bool(p.get("pinned", True)),
            )
        if action in ("dm_post", "chat_dm_send"):
            return self.post_dm(
                to=p.get("to") or p.get("dmId"),
                sender=p.get("sender") or "",
                text=p.get("text") or p.get("message") or p.get("body") or "",
                agent_id=p.get("agentId"),
                role=p.get("role"),           # None => agent if agentId is given
                subject=p.get("subject") or "",
                kind=p.get("kind") or "note",
                priority=p.get("priority") or "normal",
                thread_id=p.get("threadId"),
            )
        if action == "dm_mark_read":
            return self.dm_mark_read(
                p.get("dmId") or p.get("to") or "", p.get("agentId") or p.get("agent") or "",
            )
        if action == "stats":
            return self.stats()
        raise ValueError(
            "Unknown agent_bus action. Use one of: register, heartbeat, status, agents, post, inbox, "
            "thread, mark_read, tasks, task_create, task_claim, task_renew, task_release, task_pull, "
            "task_review, task_update, task_subtask_complete, task_complete, task_delete, feed, export, "
            "sweep, public_intent, chat_send, chat_history, chat_poll, chat_ack, servers, server_create, "
            "server_delete, server_join, server_leave, channel_create, channel_delete, channel_post, "
            "channel_history, channel_poll, channel_search, channel_feed, channel_pin, dm_post, "
            "dm_mark_read, chat_snapshot, stats."
        )
