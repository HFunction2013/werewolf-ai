"""End-to-end MCP protocol test: spawn the server over stdio and talk JSON-RPC."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "demo"))
sys.path.insert(0, ROOT)

from mcp_client import McpClient, ToolError  # noqa: E402


class ProtocolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="werewolf-mcp-test-")
        self.packs_dir = os.path.join(self.tmp, "packs")
        self.saves_dir = os.path.join(self.tmp, "saves")
        shutil.copytree(os.path.join(ROOT, "packs"), self.packs_dir)
        self.c = McpClient(ROOT, self.packs_dir, self.saves_dir)

    def tearDown(self):
        self.c.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_initialize_and_tool_list(self):
        tools = self.c.request("tools/list")["tools"]
        names = {t["name"] for t in tools}
        self.assertGreaterEqual(len(names), 30)
        for expected in ("pack_read", "role_define", "pack_define", "assign_roles", "phase_open", "act", "say", "inbox", "prop_modify", "vote_tally", "player_kill"):
            self.assertIn(expected, names)
        for t in tools:
            self.assertEqual(t["inputSchema"]["type"], "object")

    def test_unknown_method_returns_rpc_error(self):
        self.c._id += 1
        rid = self.c._id
        self.c._send({"jsonrpc": "2.0", "id": rid, "method": "no/such/method", "params": {}})
        msg = json.loads(self.c.proc.stdout.readline())
        self.assertEqual(msg["id"], rid)
        self.assertEqual(msg["error"]["code"], -32601)

    def test_tool_error_is_reported_not_crashing(self):
        with self.assertRaises(ToolError) as cm:
            self.c.call("prop_get", game_id="nope", player="x")
        self.assertEqual(cm.exception.code, "UNKNOWN_GAME")
        # server is still alive
        self.assertEqual(self.c.request("ping"), {})

    def test_unknown_tool(self):
        res = self.c.request("tools/call", {"name": "hack", "arguments": {}})
        self.assertTrue(res["isError"])

    def test_natural_language_role_then_full_game_flow(self):
        self.c.call("pack_define", name="mini", text="6 人局：2 狼、1 预言家、3 村民。狼全死好人胜，好人全死狼胜。")
        self.c.call("role_define", pack="mini", role="狼人", text="每晚共同杀死一人。", camp="狼人阵营")
        self.c.call("role_define", pack="mini", role="预言家", text="每晚查验一人。\n## 初始属性\n- 查验次数: 0\n", camp="好人阵营")
        self.c.call("role_define", pack="mini", role="村民", text="没有技能。", camp="好人阵营")
        players = ["P1", "P2", "P3", "P4", "P5", "P6"]
        self.c.call("game_create", pack="mini", players=players, game_id="t1")
        with self.assertRaises(ToolError) as cm:
            self.c.call("assign_roles", game_id="t1", assignments={"P1": "不存在"})
        self.assertEqual(cm.exception.code, "UNKNOWN_ROLE")
        self.c.call(
            "assign_roles",
            game_id="t1",
            assignments={"P1": "狼人", "P2": "狼人", "P3": "预言家", "P4": "村民", "P5": "村民", "P6": "村民"},
        )
        self.assertEqual(self.c.call("prop_get", game_id="t1", player="P3")["properties"]["查验次数"], 0)
        self.c.call("game_start", game_id="t1")
        self.c.call("channel_create", game_id="t1", name="wolf", kind="faction", members=["P1", "P2"])
        self.c.call("say", game_id="t1", channel="wolf", speaker="P1", text="刀 P4")
        self.assertEqual(self.c.call("inbox", game_id="t1", player="P2")["messages"][0]["channel"], "wolf")
        self.assertEqual(self.c.call("inbox", game_id="t1", player="P4")["messages"], [])
        ph = self.c.call("phase_open", game_id="t1", name="夜", duration_s=5, kind="night")
        self.c.call("act", game_id="t1", actor="P1", text="击杀 P4", target="P4")
        closed = self.c.call("phase_close", game_id="t1", phase_id=ph["phase_id"])
        self.assertEqual(closed["acted"], ["P1"])
        self.c.call("player_kill", game_id="t1", player="P4", cause="狼人袭击")
        vp = self.c.call("phase_open", game_id="t1", name="投票", duration_s=5, kind="vote")
        for v in ("P1", "P2", "P3", "P5", "P6"):
            self.c.call("vote_cast", game_id="t1", voter=v, target="P1", phase_id=vp["phase_id"])
        self.assertEqual(self.c.call("vote_tally", game_id="t1")["counts"], {"P1": 5})
        self.c.call("game_end", game_id="t1", winner="好人阵营", reason="P1 被放逐")
        saved = self.c.call("save_game", game_id="t1", path="t1.json")
        self.assertTrue(os.path.isfile(saved["abs_path"]))
        loaded = self.c.call("load_game", path="t1.json")
        self.assertEqual(loaded["state"], "ended")

    def test_ai_seat_tools_over_mcp(self):
        names = {t["name"] for t in self.c.request("tools/list")["tools"]}
        self.assertGreaterEqual(len(names), 40)
        for expected in ("ai_seat_set", "ai_seat_set_many", "ai_seat_list", "ai_seat_remove", "bot_view", "bot_prompt", "bot_think", "bot_apply", "bot_run_phase"):
            self.assertIn(expected, names)
        players = ["P1", "P2", "P3", "P4", "P5", "P6"]
        self.c.call("game_create", pack="classic", players=players, game_id="ai1")
        self.c.call("assign_roles", game_id="ai1", assignments={"P1": "狼人", "P2": "狼人", "P3": "预言家", "P4": "女巫", "P5": "村民", "P6": "村民"})
        self.c.call("game_start", game_id="ai1")
        self.c.call("channel_create", game_id="ai1", name="wolf", kind="faction", members=["P1", "P2"])
        self.c.call("ai_seat_set_many", game_id="ai1", players=["P1", "P2"], persona="激进", personas={"P1": "带头冲锋"})
        self.c.call(
            "ai_seat_set",
            game_id="ai1",
            player="P1",
            brain="replay",
            persona="带头冲锋",
            replies=[{"say": [{"channel": "wolf", "text": "刀 P5"}], "act": {"text": "击杀 P5", "target": "P5"}}],
        )
        self.c.call("ai_seat_set", game_id="ai1", player="P2", brain="replay", replies=[{"say": [{"channel": "wolf", "text": "同意"}]}])
        self.c.call("ai_seat_set", game_id="ai1", player="P5", brain="prompt", persona="谨慎")
        self.assertEqual(len(self.c.call("ai_seat_list", game_id="ai1")["seats"]), 3)
        ph = self.c.call("phase_open", game_id="ai1", name="第1夜·狼人行动", duration_s=5, kind="night")
        out = self.c.call("bot_run_phase", game_id="ai1", phase_id=ph["phase_id"])
        self.assertEqual(out["results"]["P1"]["status"], "ok")
        self.assertEqual(out["results"]["P2"]["status"], "ok")
        self.assertEqual(out["results"]["P5"]["status"], "prompt")
        self.assertIn("第1夜·狼人行动", out["results"]["P5"]["user"])
        closed = self.c.call("phase_close", game_id="ai1", phase_id=ph["phase_id"])
        self.assertEqual(closed["acted"], ["P1"])
        # 村民视角看不到狼人频道与别人的属性
        view = self.c.call("bot_view", game_id="ai1", player="P5")
        self.assertNotIn("wolf", [c["name"] for c in view["channels"]])
        self.assertNotIn("解药", json.dumps(view, ensure_ascii=False))
        # prompt 大脑：宿主拿到提示词，用 bot_apply 以玩家身份落地
        pv = self.c.call("bot_prompt", game_id="ai1", player="P5")
        self.assertIn("P5", pv["system"])
        vote_phase = self.c.call("phase_open", game_id="ai1", name="第1天·投票", duration_s=5, kind="vote")
        res = self.c.call("bot_apply", game_id="ai1", player="P5", reply={"vote": {"target": "P1"}})
        self.assertEqual(res["applied"][0]["op"], "vote")
        self.assertEqual(self.c.call("vote_tally", game_id="ai1", phase_id=vote_phase["phase_id"])["counts"], {"P1": 1})
        self.c.call("phase_close", game_id="ai1", phase_id=vote_phase["phase_id"])
        self.assertTrue(self.c.call("ai_seat_remove", game_id="ai1", player="P5")["removed"])
        with self.assertRaises(ToolError) as cm:
            self.c.call("bot_think", game_id="ai1", player="P5")
        self.assertEqual(cm.exception.code, "NO_SEAT")


if __name__ == "__main__":
    unittest.main(verbosity=2)
