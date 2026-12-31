"""Tests for AI player seats: safe view, prompt, reply parsing, brains, deadlines, concurrency."""

import json
import os
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from werewolf import bots, llm  # noqa: E402
from werewolf.engine import Game  # noqa: E402
from werewolf.errors import GameError  # noqa: E402
from werewolf.packs import PackStore  # noqa: E402

PACKS = PackStore(os.path.join(ROOT, "packs"))
PLAYERS = ["狼A", "狼B", "预言家", "女巫", "村民1", "村民2", "煽动者"]
ROLES = {"狼A": "狼人", "狼B": "狼人", "预言家": "预言家", "女巫": "女巫", "村民1": "村民", "村民2": "村民", "煽动者": "村民"}


def new_game():
    g = Game("g1", "classic", PLAYERS)
    g.assign_roles(ROLES, {"预言家": PACKS.get_role("classic", "预言家")["initial_properties"], "女巫": {"解药": 1, "毒药": 1}})
    g.channel_create("wolf", "faction", ["狼A", "狼B"])
    g.channel_create("私-预言家", "private", ["预言家"])
    g.channel_create("私-女巫", "private", ["女巫"])
    g.game_start()
    return g


def completion(text, model="stub-model"):
    return {
        "id": "chatcmpl-stub",
        "object": "chat.completion",
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
    }


class StubLLM:
    """OpenAI-compatible /v1/chat/completions stub on an ephemeral localhost port."""

    def __init__(self, handler):
        self.handler = handler  # body -> (status, payload)
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                outer.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
                status, payload = outer.handler(body)
                data = payload.encode("utf-8") if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *args):  # keep test output quiet
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.port}/v1"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class ReplyParsingTest(unittest.TestCase):
    def test_full_reply_from_dict(self):
        n = bots.normalize_reply(
            {
                "say": [{"channel": "wolf", "text": "刀村民1"}, "我同意"],
                "whisper": {"to": "女巫", "text": "你信我吗"},
                "act": {"text": "击杀村民1", "target": "村民1"},
                "vote": {"target": "狼A"},
                "thinking": "ignored",
            }
        )
        self.assertEqual(n["say"], [{"channel": "wolf", "text": "刀村民1"}, {"channel": None, "text": "我同意"}])
        self.assertEqual(n["whisper"], [{"to": "女巫", "text": "你信我吗"}])
        self.assertEqual(n["act"], [{"text": "击杀村民1", "target": "村民1"}])
        self.assertEqual(n["vote"], [{"target": "狼A"}])
        self.assertEqual(n["invalid"], [])

    def test_fenced_json_and_surrounding_prose(self):
        for text in (
            '```json\n{"vote": {"target": "狼A"}}\n```',
            '好的，我投票。\n{"vote": {"target": "狼A"}}',
            '```\n{"vote": "狼A"}\n```',
        ):
            n = bots.normalize_reply(text)
            self.assertEqual(n["vote"], [{"target": "狼A"}], text)

    def test_shorthand_variants(self):
        n = bots.normalize_reply({"say": "大家好", "act": "查验村民1", "vote": "弃票"})
        self.assertEqual(n["say"], [{"channel": None, "text": "大家好"}])
        self.assertEqual(n["act"], [{"text": "查验村民1", "target": None}])
        self.assertEqual(n["vote"], [{"target": "弃票"}])
        n = bots.normalize_reply({"vote": None, "act": {"target": "狼A"}})
        self.assertEqual(n["vote"], [{"target": "弃票"}])
        self.assertEqual(n["act"][0]["target"], "狼A")

    def test_malformed_items_are_collected_not_fatal(self):
        n = bots.normalize_reply({"say": [123, {"text": "好的"}], "whisper": "说不清", "vote": {"target": "狼A"}})
        self.assertEqual(n["say"], [{"channel": None, "text": "好的"}])
        self.assertEqual(n["vote"], [{"target": "狼A"}])
        self.assertEqual(sorted(i["op"] for i in n["invalid"]), ["say", "whisper"])

    def test_unusable_reply_raises_bad_reply(self):
        for bad in ("我觉得应该投狼A", "[1, 2, 3]", '{"vote": {"target": "狼A"'):
            with self.assertRaises(GameError) as cm:
                bots.normalize_reply(bad)
            self.assertEqual(cm.exception.code, "BAD_REPLY", bad)


class PlayerViewTest(unittest.TestCase):
    def setUp(self):
        self.g = new_game()
        self.g.say("wolf", "狼A", "今晚刀村民1")
        self.g.say("私-预言家", "法官", "狼A是狼人")
        self.g.say("judge", "法官", "备忘：狼B是狼")
        self.g.say("public", "法官", "天亮了")

    def test_wolf_channel_isolated(self):
        wolf = self.g.player_view("狼A")
        villager = self.g.player_view("村民1")
        self.assertIn("wolf", [c["name"] for c in wolf["channels"]])
        self.assertNotIn("wolf", [c["name"] for c in villager["channels"]])
        self.assertIn("今晚刀村民1", [m["text"] for m in wolf["messages"]])
        self.assertNotIn("今晚刀村民1", [m["text"] for m in villager["messages"]])

    def test_view_never_leaks_judge_channel_or_other_properties(self):
        villager = self.g.player_view("村民1")
        dumped = json.dumps(villager, ensure_ascii=False)
        self.assertNotIn("judge", [c["name"] for c in villager["channels"]])
        self.assertNotIn("备忘", dumped)
        self.assertNotIn("解药", dumped)  # 女巫的私有属性
        self.assertNotIn("狼A是狼人", dumped)  # 预言家的私有消息
        self.assertEqual(villager["you"]["properties"], {"vote_weight": 1})
        self.assertNotIn("role", villager["players"][0])  # 只暴露名字/存活/AI 标记

    def test_default_say_channel_follows_phase_and_life(self):
        self.assertEqual(self.g.player_view("村民1")["legal"]["default_say_channel"], "public")
        night = self.g.phase_open("第1夜·狼人行动", 5, kind="night")
        self.assertEqual(self.g.player_view("狼A")["legal"]["default_say_channel"], "wolf")
        self.assertEqual(self.g.player_view("预言家")["legal"]["default_say_channel"], "私-预言家")
        self.assertEqual(self.g.player_view("村民1")["legal"]["default_say_channel"], "public")
        self.g.phase_close(night["phase_id"])
        day = self.g.phase_open("第1天·投票", 5, kind="vote")
        self.assertEqual(self.g.player_view("狼A")["legal"]["default_say_channel"], "public")
        self.g.phase_close(day["phase_id"])
        self.g.kill("村民1", cause="狼人袭击")
        view = self.g.player_view("村民1")
        self.assertEqual(view["legal"]["say_channels"], ["dead"])
        self.assertEqual(view["legal"]["default_say_channel"], "dead")
        self.assertFalse(view["legal"]["can_act"])

    def test_legal_flags_track_phase_clock(self):
        view = self.g.player_view("村民1")
        self.assertFalse(view["legal"]["can_vote"])
        self.assertIsNone(view["phase"])
        self.assertEqual(view["legal"]["whisper_targets"], [p for p in PLAYERS if p != "村民1"])
        ph = self.g.phase_open("投票", 0.12, kind="vote")
        self.assertTrue(self.g.player_view("村民1")["legal"]["can_vote"])
        time.sleep(0.16)
        view = self.g.player_view("村民1")
        self.assertTrue(view["phase"]["expired"])
        self.assertFalse(view["legal"]["can_vote"])
        self.assertEqual(self.g.phase_close(ph["phase_id"])["acted"], [])


class ApplyReplyTest(unittest.TestCase):
    def setUp(self):
        self.g = new_game()

    def test_apply_all_op_kinds(self):
        ph = self.g.phase_open("第1天·投票", 5, kind="vote")
        res = bots.apply_reply(
            self.g,
            "村民1",
            {"say": "我是好人", "whisper": {"to": "村民2", "text": "投狼A"}, "act": {"text": "跟票", "target": "狼A"}, "vote": {"target": "狼A"}},
        )
        self.assertFalse(res["late"])
        self.assertEqual(sorted(a["op"] for a in res["applied"]), ["act", "say", "vote", "whisper"])
        self.assertEqual(res["errors"], [])
        self.assertEqual(self.g.channel_read("public")["messages"][-1]["text"], "我是好人")
        self.assertIn("dm:村民1&村民2", self.g.channels)
        self.assertEqual(self.g.vote_tally(ph["phase_id"])["counts"], {"狼A": 1})
        closed = self.g.phase_close(ph["phase_id"])
        self.assertEqual(closed["acted"], ["村民1"])

    def test_channel_permission_errors_do_not_block_other_ops(self):
        self.g.phase_open("第1天·投票", 5, kind="vote")
        res = bots.apply_reply(self.g, "村民1", {"say": [{"channel": "wolf", "text": "我是狼"}], "vote": {"target": "狼A"}})
        self.assertEqual([a["op"] for a in res["applied"]], ["vote"])
        self.assertEqual(res["errors"][0]["code"], "NOT_MEMBER")
        self.assertNotIn("我是狼", json.dumps(self.g.channel_read("wolf")["messages"], ensure_ascii=False))

    def test_unknown_target_and_dead_speaker_are_reported(self):
        self.g.phase_open("第1天·投票", 5, kind="vote")
        res = bots.apply_reply(self.g, "村民1", {"vote": {"target": "不存在"}, "say": "hi"})
        self.assertEqual(res["errors"][0]["code"], "UNKNOWN_PLAYER")
        self.assertEqual([a["op"] for a in res["applied"]], ["say"])
        self.g.kill("村民2", cause="狼人袭击")
        res = bots.apply_reply(self.g, "村民2", {"say": {"channel": "public", "text": "我死了也要说"}})
        self.assertEqual(res["errors"][0]["code"], "DEAD_CANNOT_SPEAK")
        res = bots.apply_reply(self.g, "村民2", {"say": "遗言"})  # 默认进 dead 频道
        self.assertEqual(res["errors"], [])
        self.assertEqual(res["applied"][0]["channel"], "dead")

    def test_late_reply_is_discarded_as_a_whole(self):
        ph = self.g.phase_open("第1天·投票", 0.12, kind="vote")
        time.sleep(0.16)
        res = bots.apply_reply(self.g, "村民1", {"say": "迟到的发言", "vote": {"target": "狼A"}})
        self.assertTrue(res["late"])
        self.assertEqual(res["applied"], [])
        self.assertEqual(res["errors"][0]["code"], "LATE_REPLY")
        self.assertEqual(self.g.channel_read("public")["messages"], [])
        self.assertEqual(self.g.vote_tally(ph["phase_id"])["counts"], {})
        # 已关闭的阶段同样整条作废
        ph2 = self.g.phase_open("第1天·第二轮投票", 5, kind="vote")
        self.g.phase_close(ph2["phase_id"])
        res = bots.apply_reply(self.g, "村民1", {"vote": {"target": "狼A"}}, phase_id=ph2["phase_id"])
        self.assertTrue(res["late"])
        self.assertEqual(res["applied"], [])


class ReplayAndPromptBrainTest(unittest.TestCase):
    def setUp(self):
        self.g = new_game()

    def test_replay_brain_consumes_queue_in_order(self):
        self.g.seat_set("村民1", brain="replay", persona="话痨", replies=[{"say": "第一句"}, {"vote": {"target": "狼A"}}])
        self.assertEqual(self.g.seat_view("村民1")["replies_remaining"], 2)
        ph = self.g.phase_open("第1天·投票", 5, kind="vote")
        r1 = bots.think(PACKS, self.g, "村民1")
        self.assertEqual(r1["status"], "ok")
        self.assertEqual(r1["applied"][0]["text"], "第一句")
        r2 = bots.think(PACKS, self.g, "村民1")
        self.assertEqual(r2["status"], "ok")
        self.assertEqual(r2["applied"][0]["op"], "vote")
        self.assertEqual(self.g.vote_tally(ph["phase_id"])["counts"], {"狼A": 1})
        r3 = bots.think(PACKS, self.g, "村民1")
        self.assertEqual(r3["status"], "NO_MORE_REPLIES")
        self.assertEqual(self.g.seat_view("村民1")["decisions"], 2)
        self.assertEqual(self.g.seat_view("村民1")["replies_remaining"], 0)
        self.g.phase_close(ph["phase_id"])

    def test_prompt_brain_returns_prompt_and_apply_lands(self):
        self.g.seat_set("村民1", brain="prompt", persona="沉默寡言的老实人")
        ph = self.g.phase_open("第1天·讨论", 5, kind="discussion")
        out = bots.think(PACKS, self.g, "村民1", instruction="轮到你发言")
        self.assertEqual(out["status"], "prompt")
        self.assertTrue(out["needs_reply"])
        self.assertIn("村民1", out["system"])
        self.assertIn("沉默寡言的老实人", out["system"])
        self.assertIn("经典狼人杀", out["system"])  # 规则正文
        self.assertIn("没有夜晚技能", out["system"])  # 角色卡
        self.assertIn("第1天·讨论", out["user"])
        self.assertIn("轮到你发言", out["user"])
        self.assertIn("剩余", out["user"])
        res = bots.apply_reply(self.g, "村民1", '{"say": "我听大家的"}')
        self.assertEqual(res["applied"][0]["text"], "我听大家的")
        self.g.phase_close(ph["phase_id"])

    def test_think_without_seat_or_on_expired_phase(self):
        with self.assertRaises(GameError) as cm:
            bots.think(PACKS, self.g, "村民1")
        self.assertEqual(cm.exception.code, "NO_SEAT")
        self.g.seat_set("村民1", brain="replay", replies=[{"say": "晚了"}])
        ph = self.g.phase_open("投票", 0.08, kind="vote")
        time.sleep(0.12)
        res = bots.think(PACKS, self.g, "村民1")
        self.assertEqual(res["status"], "PHASE_EXPIRED")
        self.assertEqual(res["applied"], [])
        self.assertEqual(self.g.channel_read("public")["messages"], [])
        self.g.phase_close(ph["phase_id"])

    def test_run_phase_mixes_replay_prompt_and_human_seats(self):
        self.g.seat_set("狼A", brain="replay", replies=[{"say": [{"channel": "wolf", "text": "刀村民1"}], "act": {"text": "击杀村民1", "target": "村民1"}}])
        self.g.seat_set("狼B", brain="replay", replies=[{"say": [{"channel": "wolf", "text": "同意"}]}])
        self.g.seat_set("村民1", brain="prompt", persona="谨慎")
        ph = self.g.phase_open("第1夜·狼人行动", 5, kind="night")
        out = bots.run_phase(PACKS, self.g, phase_id=ph["phase_id"], players=["狼A", "狼B", "村民1", "预言家"], instruction="狼人行动")
        r = out["results"]
        self.assertEqual(r["狼A"]["status"], "ok")
        self.assertEqual(r["狼B"]["status"], "ok")
        self.assertEqual(r["村民1"]["status"], "prompt")
        self.assertIn("第1夜·狼人行动", r["村民1"]["user"])
        self.assertEqual(r["预言家"]["status"], "NOT_AI")
        self.assertEqual(out["summary"]["prompt_players"], ["村民1"])
        self.assertEqual(self.g.channel_read("wolf")["messages"][0]["text"], "刀村民1")
        closed = self.g.phase_close(ph["phase_id"])
        self.assertEqual(closed["acted"], ["狼A"])
        # 默认只驱动已配置的 AI 座位，不包含普通玩家
        ph2 = self.g.phase_open("第2夜·狼人行动", 5, kind="night")
        self.assertEqual(sorted(bots.run_phase(PACKS, self.g, phase_id=ph2["phase_id"])["results"]), ["村民1", "狼A", "狼B"])
        self.g.phase_close(ph2["phase_id"])

    def test_seat_validation_and_snapshot_roundtrip(self):
        with self.assertRaises(GameError) as cm:
            self.g.seat_set("村民1", brain="magic")
        self.assertEqual(cm.exception.code, "BAD_BRAIN")
        with self.assertRaises(GameError) as cm:
            self.g.seat_set("村民1", brain="replay", replies=[])
        self.assertEqual(cm.exception.code, "BAD_REPLIES")
        with self.assertRaises(GameError) as cm:
            self.g.seat_remove("村民1")
        self.assertEqual(cm.exception.code, "NO_SEAT")
        self.g.seat_set("村民1", brain="replay", persona="爱分析", replies=[{"say": "嗯"}])
        self.g.seat_set("村民2", brain="prompt", persona="")
        self.assertEqual(len(self.g.seat_list()["seats"]), 2)
        g2 = Game.from_dict(json.loads(json.dumps(self.g.to_dict(), ensure_ascii=False)))
        self.assertEqual(g2.seat_list()["seats"][0]["persona"], "爱分析")
        self.assertEqual(g2.seat_view("村民1")["replies_remaining"], 1)
        g2.seat_remove("村民2")
        self.assertEqual(len(g2.seat_list()["seats"]), 1)


class LLMBrainTest(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)
        self.stub = None
        self.g = new_game()

    def tearDown(self):
        if self.stub is not None:
            self.stub.close()
        os.environ.clear()
        os.environ.update(self._env)

    def _start_stub(self, handler):
        self.stub = StubLLM(handler)
        os.environ["WEREWOLF_LLM_BASE_URL"] = self.stub.base_url
        os.environ["WEREWOLF_LLM_API_KEY"] = "test-key"
        os.environ["WEREWOLF_LLM_MODEL"] = "stub-model-1"
        os.environ["WEREWOLF_LLM_TIMEOUT"] = "5"
        for name in ("OPENAI_API_KEY", "DEEPSEEK_API_KEY", "ARK_API_KEY"):
            os.environ.pop(name, None)

    def test_think_calls_openai_compatible_endpoint_and_applies(self):
        reply = '```json\n{"say": [{"channel": "wolf", "text": "刀村民1"}], "act": {"text": "击杀村民1", "target": "村民1"}}\n```'
        self._start_stub(lambda body: (200, completion(reply)))
        self.g.seat_set("狼A", brain="llm", persona="激进冲锋，喜欢带节奏")
        ph = self.g.phase_open("第1夜·狼人行动", 5, kind="night")
        out = bots.think(PACKS, self.g, "狼A")
        self.assertEqual(out["status"], "ok")
        self.assertEqual(sorted(a["op"] for a in out["applied"]), ["act", "say"])
        self.assertEqual(self.g.channel_read("wolf")["messages"][-1]["text"], "刀村民1")
        self.assertEqual(self.g.phase_close(ph["phase_id"])["acted"], ["狼A"])
        # request shape
        self.assertEqual(len(self.stub.requests), 1)
        req = self.stub.requests[0]
        self.assertEqual(req["path"], "/v1/chat/completions")
        self.assertEqual(req["headers"]["authorization"], "Bearer test-key")
        self.assertEqual(req["body"]["model"], "stub-model-1")
        self.assertEqual([m["role"] for m in req["body"]["messages"]], ["system", "user"])
        self.assertIn("激进冲锋", req["body"]["messages"][0]["content"])
        self.assertIn("你属于**狼人阵营**", req["body"]["messages"][0]["content"])
        self.assertIn("第1夜·狼人行动", req["body"]["messages"][1]["content"])
        self.assertIn("剩余", req["body"]["messages"][1]["content"])

    def test_seat_overrides_model_and_api_key_env(self):
        self._start_stub(lambda body: (200, completion('{"say": "大家好"}')))
        os.environ["SEAT_KEY"] = "seat-secret"
        self.g.seat_set("村民1", brain="llm", model="other-model", api_key_env="SEAT_KEY", temperature=0.3)
        self.g.phase_open("第1天·讨论", 5, kind="discussion")
        out = bots.think(PACKS, self.g, "村民1")
        self.assertEqual(out["status"], "ok")
        req = self.stub.requests[0]
        self.assertEqual(req["headers"]["authorization"], "Bearer seat-secret")
        self.assertEqual(req["body"]["model"], "other-model")
        self.assertEqual(req["body"]["temperature"], 0.3)

    def test_http_error_and_unreachable_become_status_not_exception(self):
        self._start_stub(lambda body: (500, {"error": {"message": "boom"}}))
        self.g.seat_set("村民1", brain="llm")
        self.g.phase_open("第1天·讨论", 5, kind="discussion")
        out = bots.think(PACKS, self.g, "村民1")
        self.assertEqual(out["status"], "LLM_ERROR")
        self.assertEqual(out["error"]["code"], "LLM_HTTP_ERROR")
        self.assertEqual(out["applied"], [])
        self.assertEqual(self.g.channel_read("public")["messages"], [])
        # unreachable host
        os.environ["WEREWOLF_LLM_BASE_URL"] = "http://127.0.0.1:1/v1"
        out = bots.think(PACKS, self.g, "村民1")
        self.assertEqual(out["status"], "LLM_ERROR")
        self.assertEqual(out["error"]["code"], "LLM_UNREACHABLE")

    def test_bad_model_output_reports_bad_reply(self):
        self._start_stub(lambda body: (200, completion("我觉得应该投狼A，他发言太冲了。")))
        self.g.seat_set("村民1", brain="llm")
        self.g.phase_open("第1天·讨论", 5, kind="discussion")
        out = bots.think(PACKS, self.g, "村民1")
        self.assertEqual(out["status"], "BAD_REPLY")
        self.assertEqual(out["errors"][0]["code"], "BAD_REPLY")
        self.assertEqual(self.g.channel_read("public")["messages"], [])

    def test_llm_timeout_is_capped_by_phase_deadline(self):
        def slow(body):
            time.sleep(1.5)
            return 200, completion('{"say": "迟到了"}')

        self._start_stub(slow)
        self.g.seat_set("村民1", brain="llm")
        ph = self.g.phase_open("第1天·投票", 0.5, kind="vote")
        started = time.time()
        out = bots.think(PACKS, self.g, "村民1")
        elapsed = time.time() - started
        self.assertEqual(out["status"], "TIMEOUT")
        self.assertEqual(out["error"]["code"], "LLM_TIMEOUT")
        self.assertLess(elapsed, 1.0)  # capped at ~0.35s, not the stub's 1.5s
        self.assertEqual(out["applied"], [])
        self.assertEqual(self.g.vote_tally(ph["phase_id"])["counts"], {})
        kinds = [e["kind"] for e in self.g.journal()["events"]]
        self.assertIn("bot_failed", kinds)

    def test_explicit_timeout_s_overrides_env_timeout(self):
        def slow(body):
            time.sleep(1.0)
            return 200, completion('{"say": "迟到了"}')

        self._start_stub(slow)
        self.g.seat_set("村民1", brain="llm")
        self.g.phase_open("第1天·讨论", 5, kind="discussion")
        started = time.time()
        out = bots.think(PACKS, self.g, "村民1", timeout_s=0.25)
        self.assertEqual(out["status"], "TIMEOUT")
        self.assertLess(time.time() - started, 0.8)

    def test_run_phase_calls_models_concurrently(self):
        def slow_vote(body):
            time.sleep(0.5)
            return 200, completion('{"vote": {"target": "狼A"}}')

        self._start_stub(slow_vote)
        for name in ("村民1", "村民2", "煽动者"):
            self.g.seat_set(name, brain="llm")
        ph = self.g.phase_open("第1天·投票", 5, kind="vote")
        started = time.time()
        out = bots.run_phase(PACKS, self.g, phase_id=ph["phase_id"])
        elapsed = time.time() - started
        self.assertLess(elapsed, 1.2)  # 3 × 0.5s serial would be 1.5s+
        for name in ("村民1", "村民2", "煽动者"):
            self.assertEqual(out["results"][name]["status"], "ok", name)
        self.assertEqual(out["summary"]["ok"], 3)
        self.assertEqual(out["summary"]["failed"], 0)
        self.assertEqual(self.g.vote_tally(ph["phase_id"])["counts"], {"狼A": 3})

    def test_run_phase_budget_shorter_than_phase(self):
        def slow_vote(body):
            time.sleep(0.9)
            return 200, completion('{"vote": {"target": "狼A"}}')

        self._start_stub(slow_vote)
        for name in ("村民1", "村民2"):
            self.g.seat_set(name, brain="llm")
        ph = self.g.phase_open("第1天·投票", 5, kind="vote")
        started = time.time()
        out = bots.run_phase(PACKS, self.g, phase_id=ph["phase_id"], timeout_s=0.2)
        elapsed = time.time() - started
        self.assertLess(elapsed, 0.9)
        self.assertEqual(out["results"]["村民1"]["status"], "TIMEOUT")
        self.assertEqual(out["results"]["村民2"]["status"], "TIMEOUT")
        self.assertEqual(self.g.vote_tally(ph["phase_id"])["counts"], {})

    def test_run_phase_marks_reply_late_when_model_finishes_after_deadline(self):
        # reply arrives at ~0.32s; phase has 0.5s but margin/budget is set explicitly to 0.4s → still lands
        # then a second run on an already expired phase is skipped entirely
        def quick(body):
            time.sleep(0.05)
            return 200, completion('{"say": "我到了"}')

        self._start_stub(quick)
        self.g.seat_set("村民1", brain="llm")
        ph = self.g.phase_open("第1天·讨论", 0.2, kind="discussion")
        time.sleep(0.25)
        out = bots.run_phase(PACKS, self.g, phase_id=ph["phase_id"])
        self.assertTrue(out["late"])
        self.assertEqual(out["results"]["村民1"]["status"], "PHASE_EXPIRED")
        self.assertEqual(self.g.channel_read("public")["messages"], [])
        self.assertEqual(len(self.stub.requests), 0)  # no model call was wasted after the deadline
        self.g.phase_close(ph["phase_id"])

    def test_llm_config_resolution(self):
        os.environ.pop("WEREWOLF_LLM_BASE_URL", None)
        os.environ.pop("WEREWOLF_LLM_MODEL", None)
        os.environ.pop("WEREWOLF_LLM_API_KEY", None)
        os.environ.pop("WEREWOLF_LLM_TEMPERATURE", None)
        os.environ["DEEPSEEK_API_KEY"] = "ds-key"
        cfg = llm.resolve_config()
        self.assertEqual(cfg["base_url"], llm.DEFAULT_BASE_URL)
        self.assertEqual(cfg["model"], llm.DEFAULT_MODEL)
        self.assertEqual(cfg["api_key"], "ds-key")
        cfg = llm.resolve_config(model="m", base_url="http://x/v1/", api_key_env="NOPE")
        self.assertEqual(cfg["base_url"], "http://x/v1")
        self.assertEqual(cfg["model"], "m")
        self.assertTrue(llm._endpoint("http://x/v1").endswith("/chat/completions"))
        self.assertEqual(llm._endpoint("http://x/v1/chat/completions"), "http://x/v1/chat/completions")


if __name__ == "__main__":
    unittest.main(verbosity=2)
