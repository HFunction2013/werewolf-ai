import os
import shutil
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from werewolf.engine import Game  # noqa: E402
from werewolf.errors import GameError  # noqa: E402
from werewolf.packs import PackStore  # noqa: E402


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.g = Game("g1", "classic", ["狼A", "狼B", "预言家", "女巫", "村民1", "村民2", "煽动者"])
        self.g.assign_roles(
            {
                "狼A": "狼人",
                "狼B": "狼人",
                "预言家": "预言家",
                "女巫": "女巫",
                "村民1": "村民",
                "村民2": "村民",
                "煽动者": "煽动者",
            },
            {"女巫": {"解药": 1, "毒药": 1}, "预言家": {"已查验": []}},
        )
        self.g.channel_create("wolf", "faction", ["狼A", "狼B"])
        self.g.channel_create("私-预言家", "private", ["预言家"])
        self.g.game_start()

    def test_default_vote_weight(self):
        self.assertEqual(self.g.prop_get("村民1", "vote_weight")["value"], 1)

    def test_channel_isolation(self):
        self.g.say("wolf", "狼A", "刀村民1")
        self.assertEqual(self.g.inbox("狼B")["messages"][0]["text"], "刀村民1")
        self.assertEqual(self.g.inbox("村民1")["messages"], [])
        self.assertEqual(self.g.inbox("预言家")["messages"], [])
        with self.assertRaises(GameError) as cm:
            self.g.say("wolf", "村民1", "我不是狼")
        self.assertEqual(cm.exception.code, "NOT_MEMBER")
        with self.assertRaises(GameError) as cm:
            self.g.say("judge", "狼A", "写笔记")
        self.assertEqual(cm.exception.code, "JUDGE_CHANNEL")
        # 法官可以在任何频道发言
        self.g.say("public", "法官", "天亮了")
        self.assertEqual(self.g.inbox("村民1")["messages"][-1]["speaker"], "法官")

    def test_judge_speaks_everywhere_and_inbox_cursor(self):
        self.g.say("私-预言家", "法官", "狼A是狼人")
        box = self.g.inbox("预言家")
        self.assertEqual([m["text"] for m in box["messages"]], ["狼A是狼人"])
        self.assertEqual(self.g.inbox("预言家")["messages"], [])  # cursor advanced
        self.assertEqual(len(self.g.inbox("预言家", mark_read=False)["messages"]), 0)

    def test_dead_players_only_speak_in_dead_channel(self):
        self.g.kill("村民1", cause="狼人袭击")
        with self.assertRaises(GameError) as cm:
            self.g.say("public", "村民1", "遗言")
        self.assertEqual(cm.exception.code, "DEAD_CANNOT_SPEAK")
        self.g.say("dead", "村民1", "遗言")
        self.assertEqual(self.g.channel_read("dead")["messages"][0]["speaker"], "村民1")
        with self.assertRaises(GameError) as cm:
            self.g.act("村民1", "查验狼A")
        self.assertEqual(cm.exception.code, "DEAD_ACTOR")

    def test_properties_ops_and_history(self):
        g = self.g
        g.prop_modify("女巫", "解药", "add", -1)
        self.assertEqual(g.prop_get("女巫", "解药")["value"], 0)
        g.prop_modify("预言家", "已查验", "append", {"目标": "狼A", "结果": "狼人"})
        self.assertEqual(g.prop_get("预言家", "已查验")["value"], [{"目标": "狼A", "结果": "狼人"}])
        g.prop_set("村民1", "被守护", True)
        self.assertTrue(g.prop_get("村民1", "被守护")["value"])
        g.prop_modify("村民1", "被守护", "delete")
        self.assertFalse(g.prop_get("村民1", "被守护")["exists"])
        with self.assertRaises(GameError) as cm:
            g.prop_modify("女巫", "毒药", "add", "一")
        self.assertEqual(cm.exception.code, "BAD_VALUE")
        hist = g.prop_history("女巫", "解药")["history"]
        self.assertEqual([h["op"] for h in hist[-1:]], ["add"])
        self.assertEqual([h["op"] for h in g.prop_history("预言家")["history"]][0], "init")

    def test_time_limit_rejects_late_action_and_vote(self):
        g = self.g
        ph = g.phase_open("狼人行动", 0.15, kind="night")
        g.act("狼A", "击杀村民1", target="村民1")
        time.sleep(0.2)
        with self.assertRaises(GameError) as cm:
            g.act("狼B", "击杀村民2", target="村民2")
        self.assertEqual(cm.exception.code, "LATE_ACTION")
        closed = g.phase_close(ph["phase_id"])
        self.assertEqual(closed["acted"], ["狼A"])
        self.assertIn("狼B", closed["not_acted"])
        self.assertEqual([a["actor"] for a in closed["late_actions"]], ["狼B"])

        vph = g.phase_open("投票", 0.1, kind="vote")
        g.vote_cast("村民1", "狼A")
        time.sleep(0.15)
        with self.assertRaises(GameError) as cm:
            g.vote_cast("村民2", "狼A")
        self.assertEqual(cm.exception.code, "LATE_VOTE")
        closed = g.phase_close(vph["phase_id"])
        self.assertEqual(closed["voted"], ["村民1"])
        self.assertIn("村民2", closed["not_voted"])
        with self.assertRaises(GameError) as cm:
            g.act("狼A", "补刀", target="村民2", phase_id=vph["phase_id"])
        self.assertEqual(cm.exception.code, "PHASE_CLOSED")

    def test_weighted_vote_and_abstain(self):
        g = self.g
        ph = g.phase_open("投票", 5, kind="vote")
        g.prop_set("煽动者", "vote_weight", 2)  # 属性改票权
        g.vote_cast("煽动者", "狼A")
        g.vote_cast("村民1", "狼A")
        g.vote_cast("村民2", "狼B")
        g.vote_cast("预言家", "狼B")
        g.vote_cast("女巫", "")  # 弃票
        g.vote_cast("狼A", "村民1")
        g.vote_cast("狼B", "村民1")
        t = g.vote_tally(ph["phase_id"])
        self.assertEqual(t["counts"]["狼A"], 3)
        self.assertEqual(t["counts"]["狼B"], 2)
        self.assertEqual(t["counts"]["村民1"], 2)
        self.assertEqual(t["ranking"][0], {"target": "狼A", "weight": 3})
        self.assertEqual(t["abstain_weight"], 1)
        # 重新投票覆盖自己的上一票
        g.vote_cast("狼B", "狼A")
        t = g.vote_tally(ph["phase_id"])
        self.assertEqual(t["counts"]["狼A"], 4)
        self.assertEqual(t["counts"]["狼B"], 2)
        self.assertEqual(t["counts"]["村民1"], 1)
        with self.assertRaises(GameError) as cm:
            g.vote_cast("狼A", "不存在的玩家")
        self.assertEqual(cm.exception.code, "UNKNOWN_PLAYER")

    def test_vote_weight_can_be_given_by_role_skill(self):
        g = self.g
        g.phase_open("投票", 5, kind="vote")
        g.prop_modify("村民2", "vote_weight", "add", 1)  # 煽动：票权 +1
        g.vote_cast("村民2", "狼A")
        self.assertEqual(g.vote_tally()["counts"], {"狼A": 2})

    def test_kill_and_end_game_locks_table(self):
        g = self.g
        g.kill("狼A", cause="放逐")
        g.kill("狼B", cause="放逐")
        g.end_game("好人阵营", "狼人全灭")
        self.assertEqual(g.state, "ended")
        with self.assertRaises(GameError) as cm:
            g.vote_cast("村民1", "狼A")
        self.assertEqual(cm.exception.code, "GAME_ENDED")
        g.say("public", "法官", "游戏结束")  # 法官仍可发言

    def test_snapshot_roundtrip(self):
        g = self.g
        g.phase_open("夜", 5, kind="night")
        g.act("狼A", "刀狼B", target="狼B")
        data = g.to_dict()
        g2 = Game.from_dict(data)
        self.assertEqual(g2.phase_close()["acted"], ["狼A"])
        self.assertEqual(g2.prop_get("村民2")["properties"]["vote_weight"], 1)


class PackStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="werewolf-pack-test-")
        shutil.copytree(os.path.join(ROOT, "packs"), os.path.join(self.tmp, "packs"))
        self.store = PackStore(os.path.join(self.tmp, "packs"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_classic_pack(self):
        names = self.store.role_names("classic")
        for r in ("狼人", "预言家", "女巫", "猎人", "村民"):
            self.assertIn(r, names)
        card = self.store.get_role("classic", "女巫")
        self.assertEqual(card["camp"], "好人阵营")
        self.assertEqual(card["initial_properties"], {"解药": 1, "毒药": 1})
        seer = self.store.get_role("classic", "预言家")
        self.assertEqual(seer["initial_properties"], {"查验次数": 0, "已查验": []})

    def test_define_role_natural_language_only(self):
        text = "你属于好人阵营。每天夜里你可以守护一名玩家。\n## 超时\n视为放弃。\n## 初始属性\n- 守护次数: 3\n- 可自守: false\n"
        res = self.store.define_role("classic", "守卫", text, camp="好人阵营")
        self.assertEqual(res["initial_properties"], {"守护次数": 3, "可自守": False})
        self.assertIn("守卫", self.store.role_names("classic"))
        # 覆盖同名角色不会产生第二个文件
        self.store.define_role("classic", "守卫", text + "\n每夜限一次。", camp="好人阵营")
        files = [f for f in os.listdir(os.path.join(self.tmp, "packs", "classic", "roles")) if f.endswith(".md")]
        self.assertEqual(len([f for f in files if "守" in f]), 1)

    def test_define_pack_with_extends_inherits_roles(self):
        self.store.define_pack(
            "custom",
            "自定义",
            "---\nname: custom\nextends: classic\n---\n本包沿用经典规则，只加入一个自定义角色。",
        )
        self.store.define_role("custom", "炸弹人", "被放逐时带走所有投票给他的玩家。")
        roles = self.store.role_names("custom")
        self.assertIn("炸弹人", roles)
        self.assertIn("狼人", roles)  # inherited
        card = self.store.get_role("custom", "炸弹人")
        self.assertEqual(card["source_pack"], "custom")

    def test_unknown_role_raises(self):
        with self.assertRaises(GameError) as cm:
            self.store.get_role("classic", "不存在的角色")
        self.assertEqual(cm.exception.code, "UNKNOWN_ROLE")


if __name__ == "__main__":
    unittest.main(verbosity=2)
