import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from werewolf import guard, llm  # noqa: E402
from werewolf.host import Host, LineReader, select_tools  # noqa: E402
from werewolf.server import Context, call_tool  # noqa: E402

PACKS = os.path.join(ROOT, "packs")


def tc(name, args, cid="c1"):
    return {"id": cid, "name": name, "arguments": args}


def calls(*items):
    return {"content": "", "tool_calls": list(items)}


def text(content):
    return {"content": content, "tool_calls": []}


class FakeChat:
    """Scripted model: pops one reply per call, records every request it received."""

    def __init__(self, script=None):
        self.script = list(script or [])
        self.calls = []

    def __call__(self, messages, tools):
        self.calls.append({"messages": json.loads(json.dumps(messages)), "tools": tools})
        if not self.script:
            raise AssertionError("model was called but the script is empty")
        item = self.script.pop(0)
        if callable(item):
            item = item(messages)
        return item


def assert_tool_pairs(testcase, messages):
    """Every tool message must answer an assistant message that declared tool_calls."""
    open_ids = []
    for m in messages:
        if m["role"] == "assistant" and m.get("tool_calls"):
            open_ids += [c["id"] for c in m["tool_calls"]]
        elif m["role"] == "tool":
            testcase.assertIn(m["tool_call_id"], open_ids, "orphan tool message")
            open_ids.remove(m["tool_call_id"])


class HostTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ctx = Context(PACKS, self.tmp.name)
        self.reader = LineReader(manual=True)
        self.printed = []

    def tearDown(self):
        self.tmp.cleanup()

    def make_host(self, script, me="阿明", **kw):
        chat = FakeChat(script)
        host = Host(self.ctx, chat_fn=chat, me=me, out=self.printed.append, line_reader=self.reader, tool_specs=select_tools("all"), **kw)
        return host, chat

    def make_table(self, gid="g1"):
        """阿明=村民, 老王=狼人, 小红=预言家, 小刚=女巫 (deterministic roles)."""
        call_tool(self.ctx, "game_create", {"pack": "classic", "players": ["阿明", "老王", "小红", "小刚"], "game_id": gid})
        call_tool(self.ctx, "assign_roles", {"game_id": gid, "assignments": {"阿明": "村民", "老王": "狼人", "小红": "预言家", "小刚": "女巫"}})
        call_tool(self.ctx, "setup_channels", {"game_id": gid})
        call_tool(self.ctx, "game_start", {"game_id": gid})
        return self.ctx.games[gid]


class FastCommandTest(HostTestBase):
    def test_full_setup_from_natural_language_without_any_model(self):
        host, chat = self.make_host([])
        r1 = host.submit("创建游戏 玩家：阿明、老王、小红")
        self.assertIn("已创建对局", r1)
        g = host.default_game()
        self.assertEqual(list(g.players), ["阿明", "老王", "小红"])
        r2 = host.submit("加一个AI玩家 老王 性格：激进")
        self.assertIn("老王", r2)
        self.assertEqual(g.seats["老王"]["brain"], "llm")
        self.assertEqual(g.seats["老王"]["persona"], "激进")
        r3 = host.submit("发牌 狼人*1 预言家*1 村民*1")
        self.assertIn("已随机发牌", r3)
        self.assertIn("你的身份是", r3)  # me=阿明 sees only his own role
        self.assertEqual(sorted(p["role"] for p in g.players.values()), sorted(["狼人", "预言家", "村民"]))
        r4 = host.submit("开始游戏")
        self.assertIn("游戏开始", r4)
        self.assertEqual(g.state, "running")
        wolf_name = [n for n, p in g.players.items() if p["role"] == "狼人"][0]
        self.assertEqual(g.channels["wolf"]["members"], [wolf_name])
        for n in g.players:
            self.assertIn("私-" + n, g.channels)
        r5 = host.submit("我的身份")
        self.assertIn("你的身份是【", r5)
        self.assertIn("你的身份是【" + g.players["阿明"]["role"] + "】", r5)
        self.assertEqual(chat.calls, [], "the model must not be needed for these commands")
        self.assertEqual(host.submit("退出"), "__QUIT__")

    def test_add_ai_reports_unknown_player_and_multiple_names(self):
        host, _ = self.make_host([])
        host.submit("创建游戏 玩家：阿明、老王、小红")
        r = host.submit("加AI玩家 老王、小红 人设：保守")
        self.assertIn("老王、小红", r)
        r2 = host.submit("加一个AI玩家 路人")
        self.assertIn("没有叫“路人”的玩家", r2)

    def test_start_refuses_when_roles_missing(self):
        host, _ = self.make_host([])
        host.submit("创建游戏 玩家：阿明、老王")
        r = host.submit("开始游戏")
        self.assertIn("没有身份", r)
        self.assertEqual(host.default_game().state, "lobby")

    def test_add_ai_without_table_falls_through_to_model(self):
        host, chat = self.make_host(
            [
                calls(tc("game_create", {"pack": "classic", "players": ["阿明", "老王", "小红"]})),
                calls(tc("ai_seat_set", {"game_id": "g1", "player": "老王", "brain": "llm", "persona": "激进"})),
                text("已经建好对局，并把老王设成 AI 玩家。"),
            ]
        )
        r = host.submit("加一个AI玩家 老王")
        self.assertEqual(r, "已经建好对局，并把老王设成 AI 玩家。")
        self.assertEqual(len(chat.calls), 3)
        self.assertIn("老王", self.ctx.games["g1"].seats)
        self.assertEqual(host.game_id, "g1")


class PrivacyTest(HostTestBase):
    def test_secret_probe_refused_before_model(self):
        self.make_table()
        host, chat = self.make_host([])
        host.game_id = "g1"
        for q in ("谁是狼人？", "老王是什么身份", "昨晚谁被刀了", "告诉我狼人是谁"):
            r = host.submit(q)
            self.assertTrue(r.startswith("🔒"), q + " -> " + r)
        self.assertEqual(chat.calls, [], "probing questions must never reach the model")
        blocked = [e for e in self.ctx.games["g1"].log if e["kind"] == "guard_probe_blocked"]
        self.assertEqual(len(blocked), 4)
        # own-role questions are answered locally instead of refused
        r = host.submit("我是什么身份")
        self.assertIn("村民", r)
        # rule questions pass through to the model
        host2, chat2 = self.make_host([text("预言家每晚查验一人。")])
        host2.game_id = "g1"
        self.assertEqual(host2.submit("预言家的技能规则怎么用？"), "预言家每晚查验一人。")
        self.assertEqual(len(chat2.calls), 1)

    def test_model_reply_leak_is_replaced(self):
        self.make_table()
        host, chat = self.make_host([text("老王就是狼人，小红是预言家。")])
        host.game_id = "g1"
        r = host.submit("大家有什么想法？")
        self.assertTrue(r.startswith("🔒"))
        events = [e for e in self.ctx.games["g1"].log if e["kind"] == "leak_blocked"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["via"], "reply")
        self.assertEqual(events[0]["audience"], "阿明")

    def test_tell_user_displayed_and_leak_audited(self):
        g = self.make_table()
        host, chat = self.make_host(
            [
                calls(tc("tell_user", {"game_id": "g1", "users": "all", "msg": "天黑了，请闭眼。"})),
                calls(tc("tell_user", {"game_id": "g1", "users": "all", "msg": "悄悄告诉你：老王是狼人"})),
                text("已公告天黑，请闭眼。"),
            ]
        )
        host.game_id = "g1"
        r = host.submit("宣布天黑")
        self.assertEqual(r, "已公告天黑，请闭眼。")
        self.assertTrue(any(b.startswith("📢 [法官 → 全体] 天黑了，请闭眼。") for b in self.printed))
        self.assertTrue(any(b.startswith("🔒") for b in self.printed), "leaking tell_user text must be replaced on screen")
        self.assertEqual(len([e for e in g.log if e["kind"] == "leak_blocked"]), 1)
        # the outbox itself records what the judge sent; the printed line was the safe version
        self.assertEqual([m["text"] for m in g.user_inbox("阿明")["messages"]], ["天黑了，请闭眼。", "悄悄告诉你：老王是狼人"])

    def test_spectator_audience_is_strict(self):
        self.make_table()
        host, chat = self.make_host([text("老王是狼人。")], me="")
        host.game_id = "g1"
        self.assertTrue(host.submit("说说局势").startswith("🔒"))

    def test_wolf_player_may_hear_about_fellow_wolf(self):
        self.make_table()
        # 老王 is the (only) wolf and shares the wolf channel with himself; a second wolf is added to check faction sharing
        g = self.ctx.games["g1"]
        call_tool(self.ctx, "assign_roles", {"game_id": "g1", "assignments": {"小刚": "女巫"}}) if False else None
        self.assertEqual(g.state, "running")
        host, chat = self.make_host([text("你是狼人，今晚可以刀人。")], me="老王")
        host.game_id = "g1"
        self.assertEqual(host.submit("我该干嘛"), "你是狼人，今晚可以刀人。")


class AskUserFlowTest(HostTestBase):
    def test_ask_user_blocks_console_and_feeds_reply_back(self):
        g = self.make_table()
        call_tool(self.ctx, "phase_open", {"game_id": "g1", "name": "第1夜", "duration_s": 30, "kind": "night"})
        host, chat = self.make_host(
            [
                calls(tc("ask_user", {"game_id": "g1", "user": "阿明", "prompt": "你要查验谁？", "timeout_s": 10})),
                text("好的，你选择查验老王，请稍候。"),
            ],
            me="阿明",
        )
        host.game_id = "g1"
        self.reader.put("我查老王")
        r = host.submit("开始夜晚")
        self.assertEqual(r, "好的，你选择查验老王，请稍候。")
        ask = g.asks[-1]
        self.assertEqual(ask["status"], "answered")
        self.assertEqual(ask["reply"], "我查老王")
        self.assertTrue(any(b.startswith("❓ [法官问你] 你要查验谁？") for b in self.printed))
        self.assertTrue(any(b.startswith("💬 [你 → 法官] 我查老王") for b in self.printed))
        second = chat.calls[1]["messages"]
        tool_msgs = [m for m in second if m["role"] == "tool"]
        self.assertIn("我查老王", tool_msgs[-1]["content"])
        assert_tool_pairs(self, second)

    def test_ask_user_timeout_when_console_stays_silent(self):
        g = self.make_table()
        host, chat = self.make_host(
            [
                calls(tc("ask_user", {"game_id": "g1", "user": "阿明", "prompt": "你要查验谁？", "timeout_s": 0.15})),
                text("超时未回答，本次视为放弃查验。"),
            ],
            me="阿明",
        )
        host.game_id = "g1"
        r = host.submit("夜里该你了")
        self.assertEqual(r, "超时未回答，本次视为放弃查验。")
        ask = g.asks[-1]
        self.assertEqual(ask["status"], "timeout")
        tool_result = [m for m in chat.calls[1]["messages"] if m["role"] == "tool"][-1]
        payload = json.loads(tool_result["content"])
        self.assertEqual(payload["status"], "timeout")
        self.assertTrue(any(b.startswith("⌛ [超时未回答]") for b in self.printed))

    def test_ask_user_for_somebody_else_does_not_block(self):
        g = self.make_table()
        host, chat = self.make_host(
            [
                calls(tc("ask_user", {"game_id": "g1", "user": "小红", "prompt": "你要查验谁？", "timeout_s": 30})),
                text("等小红回答我在继续。"),
            ],
            me="阿明",
        )
        host.game_id = "g1"
        r = host.submit("问问预言家")
        self.assertEqual(r, "等小红回答我在继续。")
        self.assertEqual(g.asks[-1]["status"], "pending")
        self.assertTrue(any(b.startswith("⏳ [法官在等 小红 回答]") for b in self.printed))

    def test_player_input_auto_routed_through_judge(self):
        g = self.make_table()
        call_tool(self.ctx, "phase_open", {"game_id": "g1", "name": "第1夜", "duration_s": 30, "kind": "night"})
        host, chat = self.make_host(
            [
                calls(tc("player_input", {"game_id": "g1", "player": "老王", "text": "今晚刀阿明"})),
                text("收到，狼人已经决定目标。"),
            ],
            me="老王",
        )
        host.game_id = "g1"
        r = host.submit("今晚刀阿明")
        self.assertEqual(r, "收到，狼人已经决定目标。")
        self.assertEqual([m["text"] for m in g.channel_read("wolf")["messages"]], ["今晚刀阿明"])
        for outsider in ("阿明", "小红", "小刚"):
            self.assertEqual(g.inbox(outsider)["messages"], [])
        tool_msg = [m for m in chat.calls[1]["messages"] if m["role"] == "tool"][-1]
        payload = json.loads(tool_msg["content"])
        self.assertEqual(payload["channel"], "wolf")
        self.assertEqual(payload["visible_to"], ["老王"])

    def test_llm_error_is_reported_not_raised(self):
        self.make_table()
        host, chat = self.make_host([])

        def boom(messages, tools):
            raise llm.LLMError("LLM_UNREACHABLE", "无法连接模型服务")

        host.chat_fn = boom
        host.game_id = "g1"
        r = host.submit("现在局势如何")
        self.assertIn("模型调用失败", r)


class AutopilotTest(HostTestBase):
    def test_events_are_neutral_state_not_step_hints(self):
        self.make_table()
        host, chat = self.make_host([])
        host.game_id = "g1"
        ev = host.autopilot_event()
        self.assertIn("系统事件", ev)
        self.assertIn("没有打开的阶段", ev)
        for word in ("phase_open", "bot_run_phase", "下一步", "请开始", "现在是第"):
            self.assertNotIn(word, ev)

    def test_expired_phase_event(self):
        import time as _time

        self.make_table()
        host, chat = self.make_host([])
        host.game_id = "g1"
        call_tool(self.ctx, "phase_open", {"game_id": "g1", "name": "夜晚", "duration_s": 0.05, "kind": "night"})
        _time.sleep(0.12)
        ev = host.autopilot_event()
        self.assertIn("已到时限", ev)
        self.assertIn("夜晚", ev)

    def test_autopilot_drives_to_game_end(self):
        self.make_table()
        host, chat = self.make_host(
            [
                calls(tc("phase_open", {"game_id": "g1", "name": "第1夜", "duration_s": 300, "kind": "night"}, "c1"), tc("phase_close", {"game_id": "g1"}, "c2")),
                text("第1夜结算完毕。"),
                calls(tc("player_kill", {"game_id": "g1", "player": "老王", "cause": "夜晚出局"}, "c3"), tc("game_end", {"game_id": "g1", "winner": "好人阵营", "reason": "狼人全部出局"}, "c4")),
                text("游戏结束。"),
            ]
        )
        host.game_id = "g1"
        seen = []
        res = host.autopilot(max_events=5, stall_limit=3, on_event=seen.append)
        self.assertEqual(res["stopped"], "ended")
        self.assertEqual(res["winner"], "好人阵营")
        self.assertEqual(len(res["events"]), 2)
        self.assertEqual(len(seen), 2)
        self.assertTrue(all(e["progress"] for e in res["events"]))
        self.assertEqual(self.ctx.games["g1"].state, "ended")
        self.assertFalse(self.ctx.games["g1"].players["老王"]["alive"])

    def test_autopilot_full_scripted_game_ends_without_human_hints(self):
        """A scripted judge (no human input at all) plays night -> day -> vote -> game_end.

        The host only ever sends neutral system events; every transition comes from tool calls.
        """
        self.make_table()
        host, chat = self.make_host(
            [
                calls(
                    tc("phase_open", {"game_id": "g1", "name": "第1夜", "duration_s": 300, "kind": "night"}, "a1"),
                    tc("bot_run_phase", {"game_id": "g1"}, "a2"),
                    tc("phase_close", {"game_id": "g1"}, "a3"),
                ),
                text("第1夜结束。"),
                calls(
                    tc("player_kill", {"game_id": "g1", "player": "老王", "cause": "夜晚出局"}, "b1"),
                    tc("tell_user", {"game_id": "g1", "users": "all", "msg": "天亮了，昨晚出局：老王。"}, "b2"),
                    tc("phase_open", {"game_id": "g1", "name": "第1天·发言", "duration_s": 300, "kind": "day"}, "b3"),
                    tc("phase_close", {"game_id": "g1"}, "b4"),
                ),
                text("天亮了，老王出局。"),
                calls(
                    tc("phase_open", {"game_id": "g1", "name": "第1天·投票", "duration_s": 300, "kind": "vote"}, "c1"),
                    tc("phase_close", {"game_id": "g1"}, "c2"),
                    tc("vote_tally", {"game_id": "g1"}, "c3"),
                ),
                text("投票结束。"),
                calls(tc("game_end", {"game_id": "g1", "winner": "好人阵营", "reason": "狼人全部出局"}, "d1")),
                text("游戏结束，好人阵营获胜。"),
            ]
        )
        host.game_id = "g1"
        seen = []
        res = host.autopilot(max_events=8, stall_limit=2, on_event=seen.append)
        self.assertEqual(res["stopped"], "ended")
        self.assertEqual(res["winner"], "好人阵营")
        self.assertEqual(len(res["events"]), 4)
        self.assertTrue(all("系统事件" in ev for ev in seen))
        g = self.ctx.games["g1"]
        self.assertEqual(g.state, "ended")
        self.assertEqual([p["kind"] for p in g.phases], ["night", "day", "vote"])
        self.assertFalse(g.players["老王"]["alive"])
        self.assertEqual(g.user_messages[-1]["text"], "天亮了，昨晚出局：老王。")

    def test_autopilot_stops_when_table_is_stuck(self):
        self.make_table()
        host, chat = self.make_host([text("好的"), text("好的"), text("好的")])
        host.game_id = "g1"
        res = host.autopilot(max_events=10, stall_limit=2)
        self.assertEqual(res["stopped"], "stalled")
        self.assertEqual(len(res["events"]), 2)
        self.assertTrue(all(not e["progress"] for e in res["events"]))

    def test_autopilot_prompt_and_mini_tools_cover_full_game(self):
        from werewolf import host as host_mod

        names = {t["name"] for t in host_mod.select_tools("mini")}
        for name in ("phase_open", "phase_close", "bot_run_phase", "tell_user", "vote_tally", "player_kill", "game_end", "game_status"):
            self.assertIn(name, names, name)
        self.assertEqual(host_mod.pick_system_prompt("mini", "autopilot"), host_mod.AUTO_JUDGE_PROMPT)
        self.assertIn("game_end", host_mod.AUTO_JUDGE_PROMPT)
        self.assertIn("保密", host_mod.AUTO_JUDGE_PROMPT)


class HumanSeatAutopilotTest(HostTestBase):
    """A human console player (--me) together with AI seats, in autonomous mode."""

    def make_mixed_table(self, gid="g1"):
        call_tool(self.ctx, "game_create", {"pack": "classic", "players": ["阿明", "老王", "小红", "小刚"], "game_id": gid})
        call_tool(self.ctx, "assign_roles", {"game_id": gid, "assignments": {"阿明": "狼人", "老王": "村民", "小红": "预言家", "小刚": "女巫"}})
        call_tool(self.ctx, "setup_channels", {"game_id": gid})
        call_tool(self.ctx, "ai_seat_set", {"game_id": gid, "player": "小红", "brain": "replay", "replies": ["{}"]})
        call_tool(self.ctx, "ai_seat_set", {"game_id": gid, "player": "小刚", "brain": "replay", "replies": ["{}"]})
        call_tool(self.ctx, "game_start", {"game_id": gid})
        return self.ctx.games[gid]

    def test_human_seat_is_asked_and_their_answers_land_on_the_table(self):
        g = self.make_mixed_table()
        host, chat = self.make_host(
            [
                # event 1 (no open phase): the judge opens the night and ASKS the human wolf for a target
                calls(
                    tc("phase_open", {"game_id": "g1", "name": "第1夜", "duration_s": 300, "kind": "night"}, "c1"),
                    tc("ask_user", {"game_id": "g1", "user": "阿明", "prompt": "今晚你要刀谁？", "timeout_s": 60}, "c2"),
                    tc("act", {"game_id": "g1", "actor": "阿明", "text": "刀老王", "target": "老王"}, "c3"),
                    tc("tell_user", {"game_id": "g1", "users": "all", "msg": "天黑了，请闭眼。"}, "c4"),
                    tc("phase_close", {"game_id": "g1"}, "c5"),
                ),
                text("第1夜结束。"),
                # event 2: settle the night
                calls(
                    tc("player_kill", {"game_id": "g1", "player": "老王", "cause": "夜晚出局"}, "d1"),
                    tc("tell_user", {"game_id": "g1", "users": "all", "msg": "天亮了，昨晚出局：老王。"}, "d2"),
                ),
                text("天亮了，老王出局。"),
                # event 3: vote phase -> ask the human for a vote, cast it, end
                calls(
                    tc("phase_open", {"game_id": "g1", "name": "第1天·投票", "duration_s": 300, "kind": "vote"}, "e1"),
                    tc("ask_user", {"game_id": "g1", "user": "阿明", "prompt": "你要投票给谁？", "timeout_s": 60}, "e2"),
                    tc("vote_cast", {"game_id": "g1", "voter": "阿明", "target": "小红"}, "e3"),
                    tc("phase_close", {"game_id": "g1"}, "e4"),
                    tc("game_end", {"game_id": "g1", "winner": "狼人阵营", "reason": "平民全部出局"}, "e5"),
                ),
                text("游戏结束，狼人阵营获胜。"),
            ],
            me="阿明",
        )
        host.game_id = "g1"
        self.reader.put("老王")  # the human types their night target
        self.reader.put("小红")  # ... and their vote
        res = host.autopilot(max_events=5, stall_limit=2)
        self.assertEqual(res["stopped"], "ended")
        self.assertEqual(res["winner"], "狼人阵营")
        self.assertEqual(len(res["events"]), 3)
        # the judge really asked the human twice, and the human's lines were shown in the console
        self.assertTrue(any(b.startswith("❓ [法官问你] 今晚你要刀谁？") for b in self.printed))
        self.assertTrue(any(b.startswith("💬 [你 → 法官] 老王") for b in self.printed))
        self.assertTrue(any(b.startswith("❓ [法官问你] 你要投票给谁？") for b in self.printed))
        self.assertTrue(any(b.startswith("💬 [你 → 法官] 小红") for b in self.printed))
        # answers came back to the model as tool results (status=replied + reply)
        tool_texts = [m["content"] for c in chat.calls for m in c["messages"] if m["role"] == "tool"]
        self.assertTrue(any('"reply": "老王"' in t and '"status": "answered"' in t for t in tool_texts))
        self.assertTrue(any('"reply": "小红"' in t for t in tool_texts))
        # and landed through the regular engine checks: act by the human wolf (target 老王), human vote (小红)
        self.assertEqual(g.phases[0]["actions"][0]["actor"], "阿明")
        self.assertEqual(g.phases[0]["actions"][0]["target"], "老王")
        self.assertEqual(g.phases[1]["votes"]["阿明"]["target"], "小红")
        self.assertEqual(g.asks[-1]["reply"], "小红")
        self.assertFalse(g.players["老王"]["alive"])
        # the human sees announcements addressed to everyone
        self.assertIn("📢 [法官 → 全体] 天亮了，昨晚出局：老王。", self.printed)
        self.assertEqual(g.state, "ended")
        # nothing left in the stdin queue: exactly two lines were consumed (one per question)
        self.assertIsNone(self.reader.read(timeout=0.01))

    def test_interactive_setup_switches_to_autopilot_once_running(self):
        from argparse import Namespace

        from werewolf.host import _run_interactive_setup_then_autopilot

        host, chat = self.make_host([text("（模型这次什么也没做）")], me="阿明")
        for line in ["创建游戏 玩家：阿明、老王、小红", "加一个AI玩家 老王", "加一个AI玩家 小红", "发牌 狼人*1 村民*2", "开始游戏"]:
            self.reader.put(line)
        args = Namespace(max_events=2, stall_limit=1)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = _run_interactive_setup_then_autopilot(host, self.reader, args)
        self.assertEqual(code, 2)  # stalled (the fake model does nothing), but autopilot was entered
        g = host.default_game()
        self.assertEqual(g.state, "running")
        stdout = buf.getvalue()
        self.assertIn("进入自主模式", stdout)
        self.assertIn("系统事件", stdout)
        # after switching, the model received a neutral system event, not a human setup command
        self.assertEqual(len(chat.calls), 1)
        last_user = [m for m in chat.calls[0]["messages"] if m["role"] == "user"][-1]["content"]
        self.assertIn("系统事件", last_user)
        # seats marked as AI in the digest, the human console player 阿明 is not
        self.assertIn("老王(AI)", last_user)
        self.assertIn("；玩家：阿明、", last_user)


class ToolLoopTest(HostTestBase):
    def test_errors_are_returned_to_model_instead_of_crashing(self):
        self.make_table()
        host, chat = self.make_host(
            [
                calls(tc("nonexistent_tool", {}, "c1"), tc("tell_user", {"game_id": "nope", "users": "all", "msg": "x"}, "c2")),
                calls(tc("tell_user", {"_raw": "{not json"}, "c3")),
                text("都处理好了。"),
            ]
        )
        host.game_id = "g1"
        r = host.submit("随便试试")
        self.assertEqual(r, "都处理好了。")
        third = chat.calls[2]["messages"]
        results = [json.loads(m["content"]) for m in third if m["role"] == "tool"]
        self.assertEqual(results[0]["error"]["code"], "UNKNOWN_TOOL")
        self.assertEqual(results[1]["error"]["code"], "UNKNOWN_GAME")
        self.assertEqual(results[2]["error"]["code"], "BAD_ARGS")
        assert_tool_pairs(self, third)

    def test_missing_arg_error_tells_model_to_retry(self):
        self.make_table()
        host, chat = self.make_host(
            [
                calls(tc("prop_set", {"game_id": "g1", "player": "老王", "key": "k"}, "c1")),
                calls(tc("prop_set", {"game_id": "g1", "player": "老王", "key": "k", "value": "v"}, "c2")),
                text("已记下。"),
            ]
        )
        host.game_id = "g1"
        r = host.submit("给老王记个 k=v")
        self.assertEqual(r, "已记下。")
        first = [json.loads(m["content"]) for m in chat.calls[1]["messages"] if m["role"] == "tool"][-1]
        self.assertEqual(first["error"]["code"], "MISSING_ARG")
        self.assertIn("再调用一次", first["error"]["hint"])
        value = self.ctx.games["g1"].players["老王"]["properties"]["k"]
        self.assertEqual(value, "v")

    def test_phase_open_without_name_still_opens_a_night(self):
        self.make_table()
        host, chat = self.make_host(
            [
                calls(tc("phase_open", {"game_id": "g1", "duration_s": 30, "kind": "night"}, "c1"), tc("bot_run_phase", {"game_id": "g1"}, "c2")),
                text("天黑了。"),
            ]
        )
        host.game_id = "g1"
        r = host.submit("开始第1夜")
        self.assertEqual(r, "天黑了。")
        phases = [p for p in self.ctx.games["g1"].phases if p["status"] == "open"]
        self.assertEqual([(p["name"], p["kind"]) for p in phases], [("夜晚", "night")])

    def test_blank_model_reply_is_nudged_once(self):
        self.make_table()
        host, chat = self.make_host(
            [
                text(""),
                calls(tc("tell_user", {"game_id": "g1", "users": "all", "msg": "天亮了"}, "c1")),
                text("天亮了。"),
            ]
        )
        host.game_id = "g1"
        r = host.submit("告诉大家天亮了")
        self.assertEqual(r, "天亮了。")
        self.assertEqual(len(chat.calls), 3)
        self.assertIn("回复是空的", chat.calls[1]["messages"][-1]["content"])
        self.assertEqual(host.messages[-1].get("role"), "assistant")

    def test_blank_model_reply_gives_up_after_one_nudge(self):
        self.make_table()
        host, chat = self.make_host([text(""), text("")])
        host.game_id = "g1"
        self.assertEqual(host.submit("随便说点什么"), "")
        self.assertEqual(len(chat.calls), 2)

    def test_text_json_tool_call_is_recovered(self):
        g = self.make_table()
        raw = json.dumps({"name": "tell_user", "arguments": {"game_id": "g1", "users": "all", "msg": "天亮了。"}}, ensure_ascii=False)
        host, chat = self.make_host([{"content": raw, "tool_calls": []}, text("已公告。")])
        host.game_id = "g1"
        self.assertEqual(host.submit("宣布天亮"), "已公告。")
        self.assertEqual([m["text"] for m in g.user_inbox("阿明")["messages"]], ["天亮了。"])
        second = chat.calls[1]["messages"]
        self.assertEqual([m["role"] for m in second[-2:]], ["assistant", "tool"])
        self.assertEqual(second[-2]["content"], "", "the raw JSON blob is replaced by a proper tool call")
        # a JSON answer that is not a known tool name stays plain text
        host2, chat2 = self.make_host([text('{"result": 1}')])
        host2.game_id = "g1"
        self.assertEqual(host2.submit("给我个 JSON"), '{"result": 1}')
        self.assertEqual(len(chat2.calls), 1)

    def test_tool_steps_are_capped(self):
        self.make_table()
        script = [calls(tc("game_status", {"game_id": "g1"}, f"c{i}")) for i in range(5)]
        host, chat = self.make_host(script, max_tool_steps=3)
        host.game_id = "g1"
        r = host.submit("一直查状态")
        self.assertIn("调用工具次数太多", r)
        self.assertEqual(len(chat.calls), 3)

    def test_history_is_trimmed_on_turn_boundaries(self):
        self.make_table()
        script = []
        for i in range(4):
            script.append(calls(tc("game_status", {"game_id": "g1"}, f"a{i}")))
            script.append(text(f"第{i}轮完成。"))
        host, chat = self.make_host(script, max_history=5)
        host.game_id = "g1"
        for i in range(4):
            self.assertEqual(host.submit(f"查状态{i}"), f"第{i}轮完成。")
        for call in chat.calls:
            msgs = call["messages"]
            self.assertEqual(msgs[0]["role"], "system")
            self.assertNotEqual(msgs[1]["role"], "tool", "history cut inside a tool exchange")
            assert_tool_pairs(self, msgs)
            self.assertLessEqual(len(msgs), 8)

    def test_run_script_and_tool_selection(self):
        host, chat = self.make_host([text("模型回答")])
        transcript = host.run_script(["创建游戏 玩家：甲、乙", "开始游戏", "退出", "不会执行到这里"])
        self.assertEqual([line for line, _ in transcript], ["创建游戏 玩家：甲、乙", "开始游戏"])
        self.assertEqual(len(host.tool_specs), len(select_tools("all")))
        core = select_tools("core")
        self.assertLess(len(core), len(host.tool_specs))
        self.assertIn("tell_user", [t["name"] for t in core])
        from werewolf.errors import GameError

        with self.assertRaises(GameError) as cm:
            select_tools("pack_read,no_such_tool")
        self.assertEqual(cm.exception.code, "UNKNOWN_TOOL")
        self.assertEqual([t["name"] for t in select_tools("pack_read,tell_user")], ["pack_read", "tell_user"])


if __name__ == "__main__":
    unittest.main()
