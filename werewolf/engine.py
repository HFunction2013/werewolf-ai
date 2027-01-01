"""Rule-agnostic game table for AI-judged Werewolf.

The engine NEVER hardcodes roles, camps, skills or win conditions.  It only
keeps a table: players, generic key/value properties on each player, named
communication channels, timed phases, weighted ballots and an audit journal.
All game semantics live in natural-language role cards / rule packs that the
AI judge reads; the judge then drives this table through MCP tools.
"""

import copy
import time

from .errors import GameError

JUDGE_SPEAKERS = {"法官", "judge", "Judge", "JUDGE", "上帝", "gm", "GM", "narrator"}
ABSTAIN_LABELS = {"弃票", "弃权", "abstain", "pass", "none"}
CHANNEL_KINDS = {"public", "faction", "private", "dead", "judge"}
AI_BRAINS = {"llm", "replay", "prompt"}
ALL_USERS = {"all", "everyone", "全部", "所有人", "全体", "*"}
PRIVATE_CHANNEL_PREFIX = "私-"


def _now() -> float:
    return round(time.time(), 3)


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


class Game:
    def __init__(self, gid: str, pack: str, players):
        self.id = gid
        self.pack = pack
        self.created_at = _now()
        self.state = "lobby"  # lobby -> running -> ended
        self.winner = None
        self.end_reason = None
        self.players = {}
        for name in players:
            if not isinstance(name, str) or not name.strip():
                raise GameError("BAD_PLAYER_NAME", "玩家名必须是非空字符串")
            if name in JUDGE_SPEAKERS:
                raise GameError("RESERVED_NAME", f"“{name}”是法官专用称呼，请换一个玩家名")
            if name in self.players:
                raise GameError("DUP_PLAYER", f"玩家 {name} 重复")
            self.players[name] = {
                "name": name,
                "alive": True,
                "role": None,
                "properties": {"vote_weight": 1},  # 默认票权；角色技能可用属性工具修改
                "prop_log": [],
                "read": {},
                "user_read": 0,  # cursor into self.user_messages (tell_user outbox)
            }
        self.channels = {}
        self.phases = []
        self.seats = {}  # player -> AI seat config (control plane, not game state)
        self.user_messages = []  # outbox of tell_user messages addressed to human users
        self.asks = []  # questions waiting for / answered by a user (ask_user / user_reply)
        self.log = []
        self._seq = 0
        # Every table starts with three fixed channels.
        self.channel_create("public", "public", None)  # 全体可见
        self.channel_create("judge", "judge", [])  # 仅法官的记录本
        self.channel_create("dead", "dead", [])  # 出局玩家频道

    # ------------------------------------------------------------------ utils
    def _event(self, kind: str, **data) -> dict:
        self._seq += 1
        rec = {"seq": self._seq, "ts": _now(), "kind": kind}
        rec.update(data)
        self.log.append(rec)
        return rec

    def _player(self, name: str) -> dict:
        if name not in self.players:
            raise GameError("UNKNOWN_PLAYER", f"没有叫“{name}”的玩家", "现有玩家：" + "、".join(self.players))
        return self.players[name]

    def _channel(self, name: str) -> dict:
        if name not in self.channels:
            raise GameError("UNKNOWN_CHANNEL", f"没有频道“{name}”", "现有频道：" + "、".join(self.channels))
        return self.channels[name]

    def _phase(self, phase_id):
        if phase_id is None:
            opens = [p for p in self.phases if p["status"] == "open"]
            if not opens:
                raise GameError("NO_OPEN_PHASE", "当前没有打开的阶段", "先用 phase_open 打开一个计时阶段")
            return opens[-1]
        for p in self.phases:
            if p["id"] == phase_id:
                return p
        raise GameError("UNKNOWN_PHASE", f"没有编号为 {phase_id} 的阶段")

    def _require_running(self):
        if self.state == "ended":
            raise GameError("GAME_ENDED", "游戏已结束", "如需重开请 game_create 新开一局")
        if self.state != "running":
            raise GameError("NOT_RUNNING", "游戏尚未开始", "先 assign_roles 再 game_start")

    # --------------------------------------------------------------- channels
    def channel_create(self, name: str, kind: str, members):
        if not isinstance(name, str) or not name.strip():
            raise GameError("BAD_CHANNEL", "频道名不能为空")
        if name in self.channels:
            raise GameError("DUP_CHANNEL", f"频道“{name}”已存在")
        if kind not in CHANNEL_KINDS:
            raise GameError("BAD_CHANNEL_KIND", f"未知频道类型 {kind}", "可选：" + "、".join(sorted(CHANNEL_KINDS)))
        if members is not None:
            if not isinstance(members, list):
                raise GameError("BAD_MEMBERS", "members 必须是玩家名列表；传 null 表示全体可见")
            for m in members:
                self._player(m)
            members = list(dict.fromkeys(members))
        ch = {"name": name, "kind": kind, "members": members, "messages": [], "created_at": _now()}
        self.channels[name] = ch
        self._event("channel_created", channel=name, channel_kind=kind, members=members)
        return {"channel": name, "kind": kind, "members": members}

    def channel_list(self):
        return {
            "channels": [
                {
                    "name": c["name"],
                    "kind": c["kind"],
                    "members": c["members"],
                    "message_count": len(c["messages"]),
                }
                for c in self.channels.values()
            ]
        }

    def say(self, channel: str, speaker: str, text: str) -> dict:
        ch = self._channel(channel)
        if not isinstance(text, str) or not text.strip():
            raise GameError("EMPTY_TEXT", "发言内容不能为空")
        if speaker not in JUDGE_SPEAKERS:
            self._require_running()
            if ch["kind"] == "judge":
                raise GameError("JUDGE_CHANNEL", f"频道“{channel}”是法官记录本，玩家不能发言", "向玩家发言请用 public/faction/private/dead 频道")
            p = self._player(speaker)
            if ch["members"] is not None and speaker not in ch["members"]:
                raise GameError("NOT_MEMBER", f"{speaker} 不在频道“{channel}”中", "先用 channel_create 加入成员，或换一个频道")
            if not p["alive"] and ch["kind"] != "dead":
                raise GameError("DEAD_CANNOT_SPEAK", f"{speaker} 已出局，只能在 dead 频道发言", "遗言请写入 dead 频道")
        msg = {"seq": len(ch["messages"]) + 1, "ts": _now(), "speaker": speaker, "text": text}
        ch["messages"].append(msg)
        self._event("message", channel=channel, speaker=speaker, text=text)
        return {"channel": channel, "seq": msg["seq"], "ts": msg["ts"]}

    def inbox(self, player: str, mark_read: bool = True) -> dict:
        """Everything a given player is allowed to see and has not read yet."""
        p = self._player(player)
        out = []
        read = p.setdefault("read", {})
        for name, ch in self.channels.items():
            if ch["kind"] == "judge":
                continue
            if ch["members"] is not None and player not in ch["members"]:
                continue
            start = read.get(name, 0)
            for m in ch["messages"][start:]:
                out.append({"channel": name, "kind": ch["kind"], "speaker": m["speaker"], "text": m["text"], "ts": m["ts"]})
            if mark_read:
                read[name] = len(ch["messages"])
        out.sort(key=lambda x: x["ts"])
        return {"player": player, "alive": p["alive"], "messages": out}

    def channel_read(self, channel: str, limit: int = 50) -> dict:
        ch = self._channel(channel)
        msgs = ch["messages"]
        if limit and limit > 0:
            msgs = msgs[-limit:]
        return {"channel": channel, "kind": ch["kind"], "members": ch["members"], "messages": msgs}

    def whisper(self, sender: str, recipient: str, text: str) -> dict:
        self._require_running()
        s, r = self._player(sender), self._player(recipient)
        if sender == recipient:
            raise GameError("SELF_WHISPER", "不能私聊自己")
        if not s["alive"] or not r["alive"]:
            raise GameError("DEAD_WHISPER", "私聊仅限存活玩家之间", "出局玩家请用 dead 频道")
        a, b = sorted([sender, recipient])
        dm = f"dm:{a}&{b}"
        if dm not in self.channels:
            self.channel_create(dm, "private", [a, b])
        self.say(dm, sender, text)
        return {"channel": dm}

    # ------------------------------------------------------ AI seats (control)
    def seat_set(self, player: str, brain: str = "llm", persona: str = "", model: str = "", base_url: str = "", temperature=None, api_key_env: str = "", replies=None) -> dict:
        """Mark a player as an AI seat.  Seat config drives the bot runtime, not the rules."""
        if self.state == "ended":
            raise GameError("GAME_ENDED", "游戏已结束，不能再配置 AI 座位")
        self._player(player)
        if brain not in AI_BRAINS:
            raise GameError("BAD_BRAIN", f"未知的 AI 大脑类型 {brain!r}", "可选：" + " / ".join(sorted(AI_BRAINS)))
        for label, val in (("persona", persona), ("model", model), ("base_url", base_url), ("api_key_env", api_key_env)):
            if not isinstance(val, str):
                raise GameError("BAD_VALUE", f"{label} 必须是字符串")
        if temperature is not None and (not _is_number(temperature) or temperature < 0):
            raise GameError("BAD_VALUE", "temperature 必须是非负数字")
        if brain == "replay":
            if not isinstance(replies, list) or not replies:
                raise GameError("BAD_REPLIES", "brain=replay 时 replies 必须是非空数组", "元素为回复 JSON（对象或字符串），每次决策按顺序取一条")
            for item in replies:
                if not isinstance(item, (dict, str)):
                    raise GameError("BAD_REPLIES", "replies 的元素必须是 JSON 对象或字符串")
        seat = {
            "player": player,
            "brain": brain,
            "persona": persona.strip(),
            "model": model.strip(),
            "base_url": base_url.strip(),
            "temperature": temperature,
            "api_key_env": api_key_env.strip(),
            "replies": list(replies) if brain == "replay" else [],
            "decisions": 0,
            "created_at": _now(),
        }
        self.seats[player] = seat
        self._event("seat_set", player=player, brain=brain)
        return {"seat": self.seat_view(player)}

    def seat_view(self, player: str) -> dict:
        self._player(player)
        seat = self.seats.get(player)
        if seat is None:
            raise GameError("NO_SEAT", f"{player} 不是 AI 座位", "先用 ai_seat_set / ai_seat_set_many 配置")
        view = {k: seat[k] for k in ("player", "brain", "persona", "model", "base_url", "temperature", "api_key_env", "decisions")}
        view["replies_remaining"] = len(seat.get("replies") or [])
        return view

    def seat_list(self) -> dict:
        return {"seats": [self.seat_view(n) for n in self.seats if n in self.players]}

    def seat_remove(self, player: str) -> dict:
        self._player(player)
        if player not in self.seats:
            raise GameError("NO_SEAT", f"{player} 不是 AI 座位")
        self.seats.pop(player)
        self._event("seat_removed", player=player)
        return {"player": player, "removed": True}

    # ------------------------------------------------------------- player view
    def latest_open_phase(self):
        opens = [p for p in self.phases if p["status"] == "open"]
        return opens[-1] if opens else None

    def _solo_private_channel(self, player: str):
        """A private channel whose only member is `player` (DM channels with two members don't count)."""
        for name, ch in self.channels.items():
            if ch["kind"] == "private" and ch["members"] == [player]:
                return name
        return None

    def auto_channel(self, player: str, create_private: bool = False):
        """Where a player's utterance goes by default, derived from channel topology + phase kind only.

        dead -> dead; night -> the faction channel the player belongs to, else their solo private
        channel, else (optionally auto-created) ``私-<player>``; otherwise -> public.
        Roles and rule text are never inspected, so any natural-language role routes correctly.
        """
        p = self._player(player)
        if self.state != "running":
            return None
        priv = self._solo_private_channel(player)
        if not p["alive"]:
            dead = self.channels.get("dead")
            if dead is not None and (dead["members"] is None or player in dead["members"]):
                return "dead"
            return None
        phase = self.latest_open_phase()
        if phase is not None and phase["kind"] == "night":
            for name, ch in self.channels.items():
                if ch["kind"] == "faction" and ch["members"] is not None and player in ch["members"]:
                    return name
            if priv is not None:
                return priv
            if create_private:
                name = PRIVATE_CHANNEL_PREFIX + player
                if name not in self.channels:
                    self.channel_create(name, "private", [player])
                return name
            return None
        pub = self.channels.get("public")
        if pub is not None and (pub["members"] is None or player in pub["members"]):
            return "public"
        return None

    def player_view(self, player: str, limit: int = 0) -> dict:
        """What a single player is allowed to know: own identity/properties, visible channels and messages, phase clock."""
        p = self._player(player)
        alive = p["alive"]
        visible_channels, messages = [], []
        for name, ch in self.channels.items():
            if ch["kind"] == "judge":
                continue
            if ch["members"] is not None and player not in ch["members"]:
                continue
            can_speak = (
                self.state == "running"
                and ch["kind"] != "judge"
                and (ch["members"] is None or player in ch["members"])
                and (alive or ch["kind"] == "dead")
            )
            visible_channels.append({"name": name, "kind": ch["kind"], "members": ch["members"], "can_speak": can_speak})
            for m in ch["messages"]:
                messages.append({"channel": name, "kind": ch["kind"], "speaker": m["speaker"], "text": m["text"], "ts": m["ts"]})
        messages.sort(key=lambda m: m["ts"])
        if limit and limit > 0:
            messages = messages[-limit:]
        opens = [self._phase_view(ph) for ph in self.phases if ph["status"] == "open"]
        phase = opens[-1] if opens else None
        say_channels = [c["name"] for c in visible_channels if c["can_speak"]]
        default_channel = self.auto_channel(player)
        if default_channel not in say_channels:
            default_channel = ("public" if "public" in say_channels else (say_channels[0] if say_channels else None))
        open_now = phase is not None and not phase.get("expired", False)
        return {
            "game_id": self.id,
            "pack": self.pack,
            "state": self.state,
            "you": {"name": player, "alive": alive, "role": p["role"], "properties": copy.deepcopy(p["properties"])},
            "players": [{"name": n, "alive": q["alive"], "ai": n in self.seats} for n, q in self.players.items()],
            "alive_players": [n for n, q in self.players.items() if q["alive"]],
            "dead_players": [n for n, q in self.players.items() if not q["alive"]],
            "channels": visible_channels,
            "messages": messages,
            "phase": phase,
            "open_phases": opens,
            "legal": {
                "say_channels": say_channels,
                "default_say_channel": default_channel,
                "whisper_targets": [n for n, q in self.players.items() if q["alive"] and n != player] if alive else [],
                "can_act": alive and open_now,
                "can_vote": alive and open_now,
            },
        }

    def note(self, kind: str, **data) -> dict:
        """Append a custom audit event (used by the bot runtime)."""
        return self._event(kind, **data)

    # -------------------------------------------- user-facing messages (human I/O)
    def tell_user(self, users, msg: str) -> dict:
        """Queue a message for human users (async outbox; read back through user_inbox).

        users: list of player names / a single player name / None / "all" (everyone).
        """
        if not isinstance(msg, str) or not msg.strip():
            raise GameError("EMPTY_TEXT", "发给用户的内容不能为空")
        if users is None or (isinstance(users, str) and users.strip().lower() in ALL_USERS):
            targets = None
        else:
            items = [users] if isinstance(users, str) else users
            if not isinstance(items, list) or not items:
                raise GameError("BAD_USERS", 'users 必须是玩家名数组、单个玩家名，或 "all" 表示全体')
            if any(isinstance(x, str) and x.strip().lower() in ALL_USERS for x in items):
                targets = None  # models often write ["all"]; treat it as a broadcast
            else:
                targets = []
                for u in items:
                    if not isinstance(u, str):
                        raise GameError("BAD_USERS", "users 里的每一项都必须是玩家名")
                    self._player(u)
                    if u not in targets:
                        targets.append(u)
        rec = {"seq": len(self.user_messages) + 1, "ts": _now(), "users": targets, "text": msg}
        self.user_messages.append(rec)
        self._event("tell_user", users=targets if targets is not None else "all", text=msg)
        return {"seq": rec["seq"], "users": targets if targets is not None else "all", "text": msg, "delivered": list(self.players) if targets is None else targets}

    def _refresh_asks(self) -> list:
        """Mark pending questions whose deadline has passed as timeout."""
        now = _now()
        expired = []
        for a in self.asks:
            if a["status"] == "pending" and a["deadline"] is not None and now > a["deadline"]:
                a["status"] = "timeout"
                a["closed_at"] = now
                self._event("ask_timeout", ask_id=a["id"], user=a["user"])
                expired.append(a)
        return expired

    def _find_ask(self, ask_id=None, user=None):
        if ask_id is not None:
            for a in self.asks:
                if a["id"] == ask_id:
                    return a
            raise GameError("UNKNOWN_ASK", f"没有编号为 {ask_id} 的提问")
        if user is not None:
            hits = [a for a in self.asks if a["user"] == user]
            if hits:
                return hits[-1]
        raise GameError("NO_ASK", "没有待回答的提问")

    def _ask_view(self, a: dict) -> dict:
        view = {k: a.get(k) for k in ("id", "user", "prompt", "phase_id", "deadline", "status", "reply", "created_at", "answered_at", "closed_at")}
        view["game_id"] = self.id
        if a["status"] == "pending":
            view["seconds_left"] = None if a["deadline"] is None else round(max(0.0, a["deadline"] - _now()), 3)
        return view

    def ask_user(self, user: str, prompt: str, timeout_s=None, phase_id=None) -> dict:
        """Ask one user a question.  The answer arrives through user_reply(); unanswered questions time out."""
        if self.state == "ended":
            raise GameError("GAME_ENDED", "游戏已结束")
        self._player(user)
        if not isinstance(prompt, str) or not prompt.strip():
            raise GameError("EMPTY_TEXT", "提问内容不能为空")
        self._refresh_asks()
        pending = [a for a in self.asks if a["user"] == user and a["status"] == "pending"]
        if pending:
            raise GameError("ASK_PENDING", f"{user} 还有一个没回答的问题（{pending[-1]['id']}）", "先等它回答或超时，再提新问题")
        phase = self._phase(phase_id) if phase_id is not None else None
        now = _now()
        deadline = None
        if timeout_s is not None:
            if not _is_number(timeout_s) or timeout_s <= 0:
                raise GameError("BAD_DURATION", "timeout_s 必须是正数（秒）")
            deadline = round(now + timeout_s, 3)
            if phase is None:
                phase = self.latest_open_phase()
        else:
            if phase is None:
                phase = self.latest_open_phase()
            if phase is not None and phase["status"] == "open":
                deadline = phase["deadline"]
        ask = {
            "id": f"q{len(self.asks) + 1}",
            "user": user,
            "prompt": prompt,
            "phase_id": phase["id"] if phase else None,
            "created_at": now,
            "deadline": deadline,
            "status": "pending",
            "reply": None,
            "answered_at": None,
            "closed_at": None,
        }
        self.asks.append(ask)
        self._event("ask_user", ask_id=ask["id"], user=user, prompt=prompt, deadline=deadline)
        return self._ask_view(ask)

    def ask_timeout(self, ask_id=None, user=None) -> dict:
        """Give up on a pending question (host timed out waiting for the answer)."""
        self._refresh_asks()
        if ask_id is not None:
            ask = self._find_ask(ask_id=ask_id)
            if ask["status"] == "timeout":
                return self._ask_view(ask)  # already timed out (deadline raced the host): idempotent
            if ask["status"] != "pending":
                raise GameError("ASK_CLOSED", f"提问 {ask_id} 已是 {ask['status']} 状态，不能再标记超时")
        else:
            pending = [a for a in self.asks if a["status"] == "pending" and (user is None or a["user"] == user)]
            if not pending:
                raise GameError("NO_PENDING_ASK", "没有待回答的提问")
            ask = pending[-1]
        ask["status"] = "timeout"
        ask["closed_at"] = _now()
        self._event("ask_timeout", ask_id=ask["id"], user=ask["user"])
        return self._ask_view(ask)

    def user_reply(self, user: str, text: str, ask_id=None) -> dict:
        """Record a user's answer to the pending (or explicitly named) question."""
        self._player(user)
        if not isinstance(text, str) or not text.strip():
            raise GameError("EMPTY_TEXT", "回复内容不能为空")
        self._refresh_asks()
        if ask_id is not None:
            ask = self._find_ask(ask_id=ask_id)
            if ask["user"] != user:
                raise GameError("ASK_FOR_OTHER_USER", f"提问 {ask_id} 是问 {ask['user']} 的，不是问 {user} 的")
            if ask["status"] != "pending":
                raise GameError("ASK_CLOSED", f"提问 {ask_id} 已是 {ask['status']} 状态，不能再回复", "需要的话重新 ask_user")
        else:
            pending = [a for a in self.asks if a["user"] == user and a["status"] == "pending"]
            if pending:
                ask = pending[-1]
            else:
                last = [a for a in self.asks if a["user"] == user]
                if last and last[-1]["status"] == "timeout":
                    raise GameError("ASK_TIMEOUT", f"{user} 的上一个提问已超时，不能再补答", "玩家主动发言请用 player_input(player, text)")
                raise GameError("NO_PENDING_ASK", f"{user} 当前没有待回答的提问", "玩家主动发言请用 player_input(player, text)")
        ask["status"] = "answered"
        ask["reply"] = text
        ask["answered_at"] = _now()
        self._event("user_reply", ask_id=ask["id"], user=user, text=text)
        return self._ask_view(ask)

    def user_inbox(self, user: str, mark_read: bool = True) -> dict:
        """User-facing inbox: unread tell_user messages addressed to `user` + their pending questions."""
        p = self._player(user)
        self._refresh_asks()
        cursor = int(p.get("user_read") or 0)
        msgs, last_seq = [], cursor
        for rec in self.user_messages:
            if rec["seq"] <= cursor:
                continue
            last_seq = rec["seq"]
            if rec["users"] is None or user in rec["users"]:
                msgs.append({"seq": rec["seq"], "ts": rec["ts"], "text": rec["text"]})
        if mark_read and last_seq > cursor:
            p["user_read"] = last_seq
        return {
            "user": user,
            "messages": msgs,
            "pending_asks": [self._ask_view(a) for a in self.asks if a["user"] == user and a["status"] == "pending"],
        }

    def player_input(self, player: str, text: str, channel=None) -> dict:
        """A human player typed something: auto-route it to the right channel and record who can see it.

        Night: faction channel -> own private channel (auto-creating ``私-<player>``).
        Day: public.  Dead: dead.  Explicit `channel` overrides (membership still enforced by say()).
        """
        self._require_running()
        p = self._player(player)
        if not isinstance(text, str) or not text.strip():
            raise GameError("EMPTY_TEXT", "输入内容不能为空")
        dest = channel or self.auto_channel(player, create_private=True)
        if dest is None:
            raise GameError("NO_CHANNEL", f"{player} 现在没有可以发言的频道", "用 channel_create 建一个包含该玩家的频道")
        phase = self.latest_open_phase()
        res = self.say(dest, player, text)
        self._event("player_input", player=player, channel=dest, text=text, phase_id=phase["id"] if phase else None)
        return {
            "player": player,
            "channel": dest,
            "channel_kind": self.channels[dest]["kind"],
            "channel_members": self.channels[dest]["members"],
            "visible_to": self.channels[dest]["members"] if self.channels[dest]["members"] is not None else "all",
            "phase_id": phase["id"] if phase else None,
            "seq": res["seq"],
        }

    # ----------------------------------------------------------- setup / flow
    def deal_roles(self, counts: dict, initial_props=None, seed=None) -> dict:
        """Shuffle roles by counts ({role name: how many}) onto all players.  Any role name is accepted."""
        if self.state != "lobby":
            raise GameError("ALREADY_STARTED", "开局后不能再发牌")
        if not isinstance(counts, dict) or not counts:
            raise GameError("BAD_COUNTS", "counts 必须是 {角色名: 数量} 对象")
        pool = []
        for role, n in counts.items():
            if not isinstance(role, str) or not role.strip():
                raise GameError("BAD_ROLE", "角色名必须是非空字符串")
            if isinstance(n, bool) or not isinstance(n, int) or n < 0:
                raise GameError("BAD_COUNTS", f"角色“{role}”的数量必须是非负整数")
            pool += [role] * n
        names = list(self.players)
        if len(pool) != len(names):
            raise GameError("COUNT_MISMATCH", f"角色数量合计 {len(pool)} 与玩家数 {len(names)} 不一致", "让两者相等")
        import random as _random

        rng = _random.Random(seed)
        rng.shuffle(names)
        assignments = dict(zip(names, pool))
        res = self.assign_roles(assignments, initial_props or {})
        self._event("roles_dealt", counts=dict(counts), seed=seed)
        res["counts"] = dict(counts)
        return res

    def setup_channels(self, faction_channels=None, private_channels: bool = True) -> dict:
        """Provision channels generically: faction channels from {channel: [players]} plus a solo private line per player."""
        created, updated = {}, {}
        fc = faction_channels if faction_channels is not None else {}
        if not isinstance(fc, dict):
            raise GameError("BAD_CHANNELS", "faction_channels 必须是 {频道名: [玩家名]} 对象")
        for cname, members in fc.items():
            if not isinstance(cname, str) or not cname.strip():
                raise GameError("BAD_CHANNEL", "频道名不能为空")
            members = list(dict.fromkeys(members or []))
            if cname in self.channels:
                ch = self.channels[cname]
                if ch["kind"] != "faction" or ch["members"] is None:
                    raise GameError("CHANNEL_CONFLICT", f"频道“{cname}”已存在但不是成员受限的 faction 频道", "换一个频道名")
                for m in members:
                    self._player(m)
                    if m not in ch["members"]:
                        ch["members"].append(m)
                        updated.setdefault(cname, []).append(m)
            else:
                for m in members:
                    self._player(m)
                self.channel_create(cname, "faction", members)
                created[cname] = members
        privates = []
        if private_channels:
            for name in self.players:
                cname = PRIVATE_CHANNEL_PREFIX + name
                if cname not in self.channels:
                    self.channel_create(cname, "private", [name])
                privates.append(cname)
        return {"faction_created": created, "faction_updated": updated, "private_channels": privates}

    # ----------------------------------------------------------- setup / flow
    def assign_roles(self, assignments: dict, initial_props=None) -> dict:
        """Bind role names to players; role semantics come from the pack text."""
        if self.state != "lobby":
            raise GameError("ALREADY_STARTED", "开局后不能再改身份")
        if not isinstance(assignments, dict):
            raise GameError("BAD_ASSIGNMENTS", "assignments 必须是 {玩家名: 角色名} 对象")
        for player, role in assignments.items():
            self._player(player)
            if not isinstance(role, str) or not role.strip():
                raise GameError("BAD_ROLE", f"玩家 {player} 的角色名无效")
        initial_props = initial_props or {}
        for player, role in assignments.items():
            p = self.players[player]
            p["role"] = role
            for key, value in (initial_props.get(role) or {}).items():
                old = p["properties"].get(key)
                p["properties"][key] = value
                p["prop_log"].append({"seq": len(p["prop_log"]) + 1, "ts": _now(), "key": key, "op": "init", "old": old, "new": value, "phase_id": None})
            self._event("role_assigned", player=player, role=role)
        return {"assigned": dict(assignments), "all_assigned": all(p["role"] for p in self.players.values())}

    def game_start(self):
        if self.state != "lobby":
            raise GameError("ALREADY_STARTED", f"当前状态为 {self.state}，不能重复开始")
        missing = [n for n, p in self.players.items() if not p["role"]]
        if missing:
            raise GameError("ROLE_MISSING", "以下玩家还没有身份：" + "、".join(missing), "先 assign_roles 分配全部身份")
        self.state = "running"
        self._event("game_started")
        return {"state": self.state, "players": list(self.players)}

    def phase_open(self, name: str, duration_s: float, kind: str = "other", note: str = "") -> dict:
        """Open a timed window.  After deadline every act/vote is rejected."""
        self._require_running()
        if not isinstance(name, str) or not name.strip():
            raise GameError("BAD_PHASE", "阶段名不能为空")
        if not _is_number(duration_s) or duration_s <= 0:
            raise GameError("BAD_DURATION", "duration_s 必须是正数（秒）")
        pid = f"p{len(self.phases) + 1}"
        now = _now()
        phase = {
            "id": pid,
            "name": name,
            "kind": kind,
            "note": note,
            "opened_at": now,
            "duration_s": duration_s,
            "deadline": round(now + duration_s, 3),
            "status": "open",
            "closed_at": None,
            "actions": [],
            "late_actions": [],
            "votes": {},
        }
        self.phases.append(phase)
        self._event("phase_opened", phase_id=pid, name=name, phase_kind=kind, duration_s=duration_s, deadline=phase["deadline"], note=note)
        return self._phase_view(phase)

    def _phase_view(self, phase: dict) -> dict:
        view = {
            "phase_id": phase["id"],
            "name": phase["name"],
            "kind": phase["kind"],
            "note": phase["note"],
            "status": phase["status"],
            "opened_at": phase["opened_at"],
            "deadline": phase["deadline"],
            "duration_s": phase["duration_s"],
            "server_now": _now(),
        }
        if phase["status"] == "open":
            view["seconds_left"] = round(max(0.0, phase["deadline"] - _now()), 3)
            view["expired"] = _now() > phase["deadline"]
        return view

    def phase_status(self, phase_id=None) -> dict:
        if phase_id is not None:
            return {"phase": self._phase(phase_id)}
        opens = [self._phase_view(p) for p in self.phases if p["status"] == "open"]
        return {"server_now": _now(), "open_phases": opens}

    def act(self, actor: str, text: str, target=None, phase_id=None) -> dict:
        """Record a player's action inside an open, unexpired phase."""
        self._require_running()
        p = self._player(actor)
        if not p["alive"]:
            raise GameError("DEAD_ACTOR", f"{actor} 已出局，不能行动")
        phase = self._phase(phase_id)
        if phase["status"] != "open":
            raise GameError("PHASE_CLOSED", f"阶段 {phase['id']}（{phase['name']}）已关闭", "请联系法官在下一个阶段行动")
        if target is not None and target != "":
            self._player(target)
        else:
            target = None
        now = _now()
        rec = {"actor": actor, "text": text, "target": target, "ts": now}
        if now > phase["deadline"]:
            phase["late_actions"].append(rec)
            self._event("late_action", phase_id=phase["id"], actor=actor, text=text, target=target)
            raise GameError(
                "LATE_ACTION",
                f"已超过阶段截止时间（超时 {round(now - phase['deadline'], 3)} 秒），{actor} 的动作未生效",
                "按该角色文本里的“超时”规则处理（如视为放弃/空刀/弃票），可用 prop_set 标记超时等属性",
            )
        phase["actions"].append(rec)
        self._event("action", phase_id=phase["id"], actor=actor, text=text, target=target)
        return {"phase_id": phase["id"], "accepted": True, **rec}

    def phase_close(self, phase_id=None) -> dict:
        phase = self._phase(phase_id) if phase_id else None
        if phase is None:
            opens = [p for p in self.phases if p["status"] == "open"]
            if not opens:
                raise GameError("NO_OPEN_PHASE", "当前没有打开的阶段")
            phase = opens[-1]
        if phase["status"] != "open":
            raise GameError("PHASE_CLOSED", f"阶段 {phase['id']} 已经关闭")
        phase["status"] = "closed"
        phase["closed_at"] = _now()
        acted = list(dict.fromkeys(a["actor"] for a in phase["actions"]))
        not_acted = [n for n, p in self.players.items() if p["alive"] and n not in acted]
        voted = list(phase["votes"].keys())
        not_voted = [n for n, p in self.players.items() if p["alive"] and n not in voted]
        self._event("phase_closed", phase_id=phase["id"], name=phase["name"], acted=acted, not_acted=not_acted, late=[a["actor"] for a in phase["late_actions"]])
        view = self._phase_view(phase)
        view.update(
            {
                "closed_at": phase["closed_at"],
                "acted": acted,
                "not_acted": not_acted,
                "voted": voted,
                "not_voted": not_voted,
                "actions": phase["actions"],
                "late_actions": phase["late_actions"],
                "votes": phase["votes"],
            }
        )
        return view

    # ------------------------------------------------------------- properties
    def _record_prop(self, p: dict, key: str, op: str, old, new):
        p["prop_log"].append(
            {"seq": len(p["prop_log"]) + 1, "ts": _now(), "key": key, "op": op, "old": old, "new": new, "phase_id": self.phases[-1]["id"] if self.phases else None}
        )

    def prop_set(self, player: str, key: str, value) -> dict:
        p = self._player(player)
        key = self._check_key(key)
        if value is None:
            return self.prop_modify(player, key, "delete")
        try:
            import json

            json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            raise GameError("BAD_VALUE", "属性值必须是可 JSON 序列化的数据（字符串/数字/布尔/列表/对象/null）")
        old = p["properties"].get(key)
        p["properties"][key] = value
        self._record_prop(p, key, "set", old, value)
        self._event("prop_changed", player=player, key=key, op="set", old=old, new=value)
        return {"player": player, "key": key, "old": old, "value": value}

    def prop_modify(self, player: str, key: str, op: str = "set", value=None) -> dict:
        p = self._player(player)
        key = self._check_key(key)
        props = p["properties"]
        old = props.get(key)
        if op == "set":
            if value is None:
                op = "delete"
            else:
                props[key] = value
                self._record_prop(p, key, "set", old, value)
                self._event("prop_changed", player=player, key=key, op="set", old=old, new=value)
                return {"player": player, "key": key, "old": old, "value": value}
        if op == "add":
            if not _is_number(value):
                raise GameError("BAD_VALUE", "add 操作的 value 必须是数字")
            base = old if old is not None else 0
            if not _is_number(base):
                raise GameError("BAD_VALUE", f"属性 {key} 当前值 {base!r} 不是数字，不能直接累加", "可先用 prop_set 改成数字，或改用 set")
            new = base + value
            if isinstance(new, float) and new.is_integer():
                new = int(new)
            props[key] = new
            self._record_prop(p, key, "add", old, new)
            self._event("prop_changed", player=player, key=key, op="add", old=old, new=new)
            return {"player": player, "key": key, "old": old, "value": new}
        if op == "append":
            base = old if old is not None else []
            if not isinstance(base, list):
                raise GameError("BAD_VALUE", f"属性 {key} 当前值不是列表，不能 append")
            base = base + [value]
            props[key] = base
            self._record_prop(p, key, "append", old, base)
            self._event("prop_changed", player=player, key=key, op="append", old=old, new=base)
            return {"player": player, "key": key, "old": old, "value": base}
        if op == "remove":
            if not isinstance(old, list):
                raise GameError("BAD_VALUE", f"属性 {key} 当前值不是列表，不能 remove")
            base = list(old)
            removed = False
            if value in base:
                base.remove(value)
                removed = True
            props[key] = base
            self._record_prop(p, key, "remove", old, base)
            self._event("prop_changed", player=player, key=key, op="remove", old=old, new=base)
            return {"player": player, "key": key, "removed": removed, "value": base}
        if op == "delete":
            existed = key in props
            if existed:
                props.pop(key)
            self._record_prop(p, key, "delete", old, None)
            self._event("prop_changed", player=player, key=key, op="delete", old=old, new=None)
            return {"player": player, "key": key, "deleted": existed}
        raise GameError("BAD_OP", f"未知属性操作 {op}", "可选：set / add / append / remove / delete")

    def _check_key(self, key) -> str:
        if not isinstance(key, str) or not key.strip():
            raise GameError("BAD_KEY", "属性名必须是非空字符串")
        return key

    def prop_get(self, player: str, key=None) -> dict:
        p = self._player(player)
        if key is None:
            return {"player": player, "role": p["role"], "alive": p["alive"], "properties": p["properties"]}
        return {"player": player, "key": key, "exists": key in p["properties"], "value": p["properties"].get(key)}

    def prop_history(self, player: str, key=None) -> dict:
        p = self._player(player)
        log = [e for e in p["prop_log"] if key is None or e["key"] == key]
        return {"player": player, "history": log}

    # ----------------------------------------------------------------- voting
    def vote_cast(self, voter: str, target=None, phase_id=None, weight=None) -> dict:
        self._require_running()
        p = self._player(voter)
        if not p["alive"]:
            raise GameError("DEAD_VOTER", f"{voter} 已出局，没有投票权")
        phase = self._phase(phase_id)
        if phase["status"] != "open":
            raise GameError("PHASE_CLOSED", f"阶段 {phase['id']} 已关闭，不能再投票")
        now = _now()
        if target not in (None, "") and target not in ABSTAIN_LABELS:
            self._player(target)
        label = "弃票" if target in (None, "") or target in ABSTAIN_LABELS else target
        if weight is None:
            weight = p["properties"].get("vote_weight", 1)
            if not _is_number(weight):
                weight = 1
        if not _is_number(weight) or weight < 0:
            raise GameError("BAD_WEIGHT", "票权必须是非负数字")
        if isinstance(weight, float) and weight.is_integer():
            weight = int(weight)
        rec = {"voter": voter, "target": label, "weight": weight, "ts": now}
        if now > phase["deadline"]:
            self._event("late_vote", phase_id=phase["id"], voter=voter, target=label)
            raise GameError(
                "LATE_VOTE",
                f"已超过投票截止时间，{voter} 的票未生效",
                "按规则文本里的超时规则处理（通常视为弃票）",
            )
        phase["votes"][voter] = rec
        self._event("vote_cast", phase_id=phase["id"], voter=voter, target=label, weight=weight)
        return {"phase_id": phase["id"], **rec}

    def vote_tally(self, phase_id=None) -> dict:
        if phase_id is None:
            with_votes = [p for p in self.phases if p.get("votes")]
            if not with_votes:
                raise GameError("NO_VOTES", "还没有任何投票记录")
            phase = with_votes[-1]
        else:
            phase = self._phase(phase_id)
        votes = phase.get("votes", {})
        counts, abstain = {}, 0
        for v in votes.values():
            if v["target"] == "弃票":
                abstain += v["weight"]
            else:
                counts[v["target"]] = counts.get(v["target"], 0) + v["weight"]
        for k, v in list(counts.items()):
            if isinstance(v, float) and v.is_integer():
                counts[k] = int(v)
        ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        if isinstance(abstain, float) and abstain.is_integer():
            abstain = int(abstain)
        return {
            "phase_id": phase["id"],
            "counts": dict(ranked),
            "ranking": [{"target": k, "weight": v} for k, v in ranked],
            "abstain_weight": abstain,
            "ballots": [votes[k] for k in votes],
        }

    # ------------------------------------------------------- life and ending
    def kill(self, player: str, cause: str = "未说明", note: str = "") -> dict:
        p = self._player(player)
        if not p["alive"]:
            raise GameError("ALREADY_DEAD", f"{player} 已经出局")
        p["alive"] = False
        dead = self.channels.get("dead")
        if dead is not None and dead["members"] is not None and player not in dead["members"]:
            dead["members"].append(player)
        self._event("player_killed", player=player, cause=cause, note=note)
        return {"player": player, "alive": False, "cause": cause}

    def revive(self, player: str, reason: str = "") -> dict:
        p = self._player(player)
        if p["alive"]:
            raise GameError("ALREADY_ALIVE", f"{player} 还活着")
        p["alive"] = True
        dead = self.channels.get("dead")
        if dead is not None and dead["members"] and player in dead["members"]:
            dead["members"].remove(player)
        self._event("player_revived", player=player, reason=reason)
        return {"player": player, "alive": True}

    def end_game(self, winner: str, reason: str = "") -> dict:
        if self.state == "ended":
            raise GameError("GAME_ENDED", "游戏已经结束")
        self.state = "ended"
        self.winner = winner
        self.end_reason = reason
        self._event("game_ended", winner=winner, reason=reason)
        return {"state": "ended", "winner": winner, "reason": reason}

    def journal(self, since: int = 0, kind=None) -> dict:
        events = [e for e in self.log if e["seq"] > since and (kind is None or e["kind"] == kind)]
        return {"events": events, "next_seq": self._seq}

    # ------------------------------------------------------------ persistence
    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "pack": self.pack,
            "created_at": self.created_at,
            "state": self.state,
            "winner": self.winner,
            "end_reason": self.end_reason,
            "players": self.players,
            "channels": self.channels,
            "phases": self.phases,
            "seats": self.seats,
            "user_messages": self.user_messages,
            "asks": self.asks,
            "log": self.log,
            "seq": self._seq,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Game":
        g = cls.__new__(cls)
        g.id = data["id"]
        g.pack = data["pack"]
        g.created_at = data.get("created_at", _now())
        g.state = data.get("state", "lobby")
        g.winner = data.get("winner")
        g.end_reason = data.get("end_reason")
        g.players = data["players"]
        g.channels = data["channels"]
        g.phases = data.get("phases", [])
        g.seats = data.get("seats", {})
        g.user_messages = data.get("user_messages", [])
        g.asks = data.get("asks", [])
        g.log = data.get("log", [])
        g._seq = data.get("seq", len(g.log))
        return g
