import os
import sys
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from werewolf import guard  # noqa: E402
from werewolf.engine import Game  # noqa: E402
from werewolf.errors import GameError  # noqa: E402
from werewolf.packs import PackStore  # noqa: E402
from werewolf.server import TOOLS, TOOL_NAMES, Context, call_tool  # noqa: E402

PACKS = os.path.join(ROOT, "packs")


DEFAULT_ROLES = {"狼A": "狼人", "狼B": "狼人", "预言家": "预言家", "女巫": "女巫", "村民1": "村民", "村民2": "村民"}


def make_game(players=("狼A", "狼B", "预言家", "女巫", "村民1", "村民2"), roles=DEFAULT_ROLES, start=True):
    g = Game("g1", "classic", list(players))
    if roles:
        g.assign_roles(roles, {"女巫": {"解药": 1, "毒药": 1}})
        g.channel_create("wolf", "faction", [n for n, r in roles.items() if r == "狼人"])
        g.channel_create("私-预言家", "private", ["预言家"])
    if start:
        g.game_start()
    return g


class UserMessagingTest(unittest.TestCase):
    def test_tell_user_all_and_targeted(self):
        g = make_game()
        res = g.tell_user("all", "天黑了，请闭眼")
        self.assertEqual(res["users"], "all")
        self.assertEqual(len(res["delivered"]), 6)
        res2 = g.tell_user(["狼A", "狼A", "女巫"], "请行动")
        self.assertEqual(res2["users"], ["狼A", "女巫"])
        res3 = g.tell_user("预言家", "该你了")
        self.assertEqual(res3["users"], ["预言家"])
        # inbox: everyone gets the broadcast, only targets get targeted lines
        box = g.user_inbox("狼A")
        self.assertEqual([m["text"] for m in box["messages"]], ["天黑了，请闭眼", "请行动"])
        self.assertEqual(g.user_inbox("狼A")["messages"], [], "mark_read advanced the cursor")
        box2 = g.user_inbox("村民1")
        self.assertEqual([m["text"] for m in box2["messages"]], ["天黑了，请闭眼"])
        self.assertEqual(g.user_inbox("女巫", mark_read=False)["messages"][1]["text"], "请行动")
        self.assertEqual(len(g.user_inbox("女巫", mark_read=False)["messages"]), 2, "mark_read=false must not advance")
        self.assertEqual([m["text"] for m in g.user_inbox("预言家")["messages"]], ["天黑了，请闭眼", "该你了"])

    def test_tell_user_validation(self):
        g = make_game()
        with self.assertRaises(GameError) as cm:
            g.tell_user("不存在的人", "hi")
        self.assertEqual(cm.exception.code, "UNKNOWN_PLAYER")
        with self.assertRaises(GameError) as cm:
            g.tell_user("all", "   ")
        self.assertEqual(cm.exception.code, "EMPTY_TEXT")
        with self.assertRaises(GameError) as cm:
            g.tell_user([], "hi")
        self.assertEqual(cm.exception.code, "BAD_USERS")
        self.assertEqual(g.tell_user(None, "全体广播")["users"], "all")
        self.assertEqual(g.tell_user("ALL", "全体广播2")["users"], "all")
        self.assertEqual(g.tell_user(["all"], "模型常写成数组")["users"], "all")


class AskUserTest(unittest.TestCase):
    def test_ask_and_reply_by_user(self):
        g = make_game()
        g.phase_open("第1夜", 30, kind="night")
        ask = g.ask_user("预言家", "你要查验谁？")
        self.assertEqual(ask["status"], "pending")
        self.assertEqual(ask["id"], "q1")
        self.assertIsNotNone(ask["deadline"], "deadline defaults to the open phase deadline")
        self.assertLessEqual(ask["seconds_left"], 30)
        self.assertEqual(g.user_inbox("预言家")["pending_asks"][0]["id"], "q1")
        with self.assertRaises(GameError) as cm:
            g.ask_user("预言家", "再问一次")
        self.assertEqual(cm.exception.code, "ASK_PENDING")
        done = g.user_reply("预言家", "查验狼A")
        self.assertEqual(done["status"], "answered")
        self.assertEqual(done["reply"], "查验狼A")
        self.assertEqual(g.user_inbox("预言家")["pending_asks"], [])
        with self.assertRaises(GameError) as cm:
            g.user_reply("预言家", "补一句", ask_id="q1")
        self.assertEqual(cm.exception.code, "ASK_CLOSED")
        with self.assertRaises(GameError) as cm:
            g.user_reply("女巫", "我是女巫")
        self.assertEqual(cm.exception.code, "NO_PENDING_ASK")

    def test_reply_wrong_user_and_explicit_timeout(self):
        g = make_game()
        ask = g.ask_user("女巫", "用解药吗？", timeout_s=0.15)
        self.assertIsNone(ask["phase_id"])
        with self.assertRaises(GameError) as cm:
            g.user_reply("狼A", "不用", ask_id=ask["id"])
        self.assertEqual(cm.exception.code, "ASK_FOR_OTHER_USER")
        time.sleep(0.2)
        with self.assertRaises(GameError) as cm:
            g.user_reply("女巫", "用解药")
        self.assertEqual(cm.exception.code, "ASK_TIMEOUT")
        self.assertEqual(g.asks[-1]["status"], "timeout")
        self.assertEqual(g.user_inbox("女巫")["pending_asks"], [])
        # a timed-out ask cannot be revived, but a fresh ask works
        again = g.ask_user("女巫", "再用解药吗？", timeout_s=5)
        self.assertEqual(again["status"], "pending")
        self.assertEqual(g.user_reply("女巫", "用").get("status"), "answered")

    def test_explicit_ask_timeout_tool_path(self):
        g = make_game()
        ask = g.ask_user("村民1", "你发言吗？")
        res = call_tool(Context(PACKS, os.path.join(ROOT, "saves")), "game_list", {})
        self.assertIn("games", res)
        out = g.ask_timeout(ask_id=ask["id"])
        self.assertEqual(out["status"], "timeout")
        self.assertEqual(g.ask_timeout(ask_id=ask["id"])["status"], "timeout")  # idempotent
        answered = g.ask_user("村民2", "发言吗？")
        g.user_reply("村民2", "要")
        with self.assertRaises(GameError) as cm:
            g.ask_timeout(ask_id=answered["id"])
        self.assertEqual(cm.exception.code, "ASK_CLOSED")
        with self.assertRaises(GameError) as cm:
            g.user_reply("村民1", "我要发言")
        self.assertEqual(cm.exception.code, "ASK_TIMEOUT")

    def test_ask_validation(self):
        g = make_game()
        with self.assertRaises(GameError) as cm:
            g.ask_user("狼A", "x", timeout_s=-1)
        self.assertEqual(cm.exception.code, "BAD_DURATION")
        with self.assertRaises(GameError) as cm:
            g.ask_user("狼A", "")
        self.assertEqual(cm.exception.code, "EMPTY_TEXT")
        with self.assertRaises(GameError) as cm:
            g.ask_user("路人", "hi")
        self.assertEqual(cm.exception.code, "UNKNOWN_PLAYER")
        g.end_game("好人阵营")
        with self.assertRaises(GameError) as cm:
            g.ask_user("狼A", "hi")
        self.assertEqual(cm.exception.code, "GAME_ENDED")


class PlayerInputRoutingTest(unittest.TestCase):
    def test_night_wolf_input_reaches_all_wolves_only(self):
        g = make_game()
        g.phase_open("第1夜", 30, kind="night")
        res = g.player_input("狼A", "今晚刀村民1")
        self.assertEqual(res["channel"], "wolf")
        self.assertEqual(res["visible_to"], ["狼A", "狼B"])
        self.assertEqual([m["text"] for m in g.inbox("狼B")["messages"]], ["今晚刀村民1"])
        for outsider in ("预言家", "女巫", "村民1", "村民2"):
            self.assertEqual(g.inbox(outsider)["messages"], [], f"{outsider} must not see the wolf channel")
        self.assertEqual(g.player_input("狼B", "同意").get("channel"), "wolf")

    def test_night_seer_uses_own_private_channel(self):
        g = make_game()
        g.phase_open("第1夜", 30, kind="night")
        res = g.player_input("预言家", "我查验狼A")
        self.assertEqual(res["channel"], "私-预言家")
        self.assertEqual(res["channel_kind"], "private")
        self.assertEqual([m["text"] for m in g.inbox("预言家")["messages"]], ["我查验狼A"])
        self.assertEqual(g.inbox("村民1")["messages"], [])

    def test_night_plain_villager_gets_private_line_not_public(self):
        g = make_game()
        g.phase_open("第1夜", 30, kind="night")
        res = g.player_input("村民1", "我好害怕")
        self.assertEqual(res["channel"], "私-村民1")
        self.assertEqual(g.channels["私-村民1"]["members"], ["村民1"])
        self.assertEqual(g.inbox("村民2")["messages"], [])
        self.assertEqual(g.channel_read("public")["messages"], [])

    def test_day_input_goes_public_and_dead_goes_dead(self):
        g = make_game()
        g.phase_open("白天讨论", 30, kind="day")
        res = g.player_input("村民1", "我觉得狼A很可疑")
        self.assertEqual(res["channel"], "public")
        self.assertEqual([m["text"] for m in g.inbox("狼A")["messages"]], ["我觉得狼A很可疑"])
        g.kill("村民2", cause="狼人")
        res = g.player_input("村民2", "遗言：狼B有问题")
        self.assertEqual(res["channel"], "dead")
        self.assertEqual([m["text"] for m in g.channel_read("dead")["messages"]], ["遗言：狼B有问题"])
        self.assertEqual(g.inbox("村民1")["messages"][-1]["text"], "我觉得狼A很可疑")

    def test_explicit_channel_and_errors(self):
        g = make_game()
        g.phase_open("第1夜", 30, kind="night")
        res = g.player_input("村民1", "悄悄问一下", channel="public")
        self.assertEqual(res["channel"], "public")
        with self.assertRaises(GameError) as cm:
            g.player_input("村民1", "偷看", channel="wolf")
        self.assertEqual(cm.exception.code, "NOT_MEMBER")
        with self.assertRaises(GameError) as cm:
            g.player_input("狼A", "  ")
        self.assertEqual(cm.exception.code, "EMPTY_TEXT")
        lobby = make_game(start=False)
        with self.assertRaises(GameError) as cm:
            lobby.player_input("狼A", "hi")
        self.assertEqual(cm.exception.code, "NOT_RUNNING")

    def test_routing_is_role_agnostic(self):
        # a brand-new natural-language role with no code changes routes like anyone else
        players = ["狼A", "狼B", "傀儡师", "村民1"]
        roles = {"狼A": "狼人", "狼B": "狼人", "傀儡师": "傀儡师", "村民1": "村民"}
        g = Game("g2", "classic", players)
        g.assign_roles(roles)
        g.channel_create("傀儡线", "faction", ["狼A", "傀儡师"])
        g.game_start()
        g.phase_open("第1夜", 30, kind="night")
        res = g.player_input("傀儡师", "我控制狼A")
        self.assertEqual(res["channel"], "傀儡线")
        self.assertEqual(res["visible_to"], ["狼A", "傀儡师"])
        self.assertEqual(g.player_view("傀儡师")["legal"]["default_say_channel"], "傀儡线")
        # the puppet-master's faction channel outranks the wolf's other faction channel by topology only
        res2 = g.player_input("狼A", "被控制了")
        self.assertEqual(res2["channel"], "傀儡线")


class DealAndSetupTest(unittest.TestCase):
    def test_deal_roles_shuffles_by_counts(self):
        g = make_game(players=[f"p{i}" for i in range(6)], roles=None, start=False)
        res = g.deal_roles({"狼人": 2, "预言家": 1, "女巫": 1, "村民": 2}, seed=7)
        self.assertTrue(res["all_assigned"])
        got = sorted(res["assigned"].values())
        self.assertEqual(got, sorted(["狼人", "狼人", "预言家", "女巫", "村民", "村民"]))
        g2 = make_game(players=[f"p{i}" for i in range(6)], roles=None, start=False)
        res2 = g2.deal_roles({"狼人": 2, "预言家": 1, "女巫": 1, "村民": 2}, seed=7)
        self.assertEqual(res["assigned"], res2["assigned"], "same seed -> same deal")

    def test_deal_roles_custom_and_errors(self):
        g = make_game(players=["a", "b", "c"], roles=None, start=False)
        res = g.deal_roles({"傀儡师": 1, "村民": 2}, seed=1)
        self.assertIn("傀儡师", res["assigned"].values())
        g.game_start()
        with self.assertRaises(GameError) as cm:
            g.deal_roles({"狼人": 1, "村民": 2})
        self.assertEqual(cm.exception.code, "ALREADY_STARTED")
        g2 = make_game(players=["a", "b"], roles=None, start=False)
        with self.assertRaises(GameError) as cm:
            g2.deal_roles({"狼人": 1})
        self.assertEqual(cm.exception.code, "COUNT_MISMATCH")
        with self.assertRaises(GameError) as cm:
            g2.deal_roles({"狼人": 1, "": 1})
        self.assertEqual(cm.exception.code, "BAD_ROLE")
        with self.assertRaises(GameError) as cm:
            g2.deal_roles({"狼人": 1, "村民": -1})
        self.assertEqual(cm.exception.code, "BAD_COUNTS")
        with self.assertRaises(GameError) as cm:
            g2.deal_roles({})
        self.assertEqual(cm.exception.code, "BAD_COUNTS")

    def test_classic_pack_declares_wolf_channel(self):
        store = PackStore(PACKS)
        self.assertEqual(store.faction_channels("classic"), {"wolf": ["狼人"]})
        self.assertEqual(store.get_role("classic", "狼人")["channels"], ["wolf"])
        self.assertEqual(store.get_role("classic", "预言家")["channels"], [])

    def test_setup_channels_creates_faction_and_private(self):
        g = make_game(players=["狼A", "狼B", "村民1"], roles=None, start=False)
        g.assign_roles({"狼A": "狼人", "狼B": "狼人", "村民1": "村民"})
        res = g.setup_channels({"狼群": ["狼A", "狼B"]})
        self.assertEqual(sorted(res["faction_created"]["狼群"]), ["狼A", "狼B"])
        self.assertEqual(sorted(res["private_channels"]), sorted(["私-狼A", "私-狼B", "私-村民1"]))
        self.assertEqual(g.channels["私-狼A"]["members"], ["狼A"])
        self.assertEqual(g.channels["私-狼A"]["kind"], "private")
        res2 = g.setup_channels({"狼群": ["狼A", "村民1"]})
        self.assertEqual(res2["faction_created"], {})
        self.assertEqual(res2["faction_updated"], {"狼群": ["村民1"]})  # adds a new member to an existing faction channel
        with self.assertRaises(GameError) as cm:
            g.setup_channels({"public": ["狼A"]})
        self.assertEqual(cm.exception.code, "CHANNEL_CONFLICT")
        with self.assertRaises(GameError) as cm:
            g.setup_channels({"另一个": ["路人"]})
        self.assertEqual(cm.exception.code, "UNKNOWN_PLAYER")

    def test_setup_channels_from_pack_roles(self):
        ctx = Context(PACKS, os.path.join(ROOT, "saves"))
        call_tool(ctx, "game_create", {"pack": "classic", "players": ["狼A", "狼B", "预言家", "村民1"], "game_id": "gt"})
        call_tool(ctx, "deal_roles", {"game_id": "gt", "counts": {"狼人": 2, "预言家": 1, "村民": 1}, "seed": 3})
        res = call_tool(ctx, "setup_channels", {"game_id": "gt"})
        g = ctx.games["gt"]
        wolves = [n for n, p in g.players.items() if p["role"] == "狼人"]
        for n, p in g.players.items():
            if p["role"] == "狼人":
                self.assertEqual(p["properties"]["击杀次数"], 0, n)
        self.assertEqual(sorted(res["faction_created"]["wolf"]), sorted(wolves))
        self.assertEqual(g.channels["wolf"]["kind"], "faction")
        self.assertEqual(sorted(g.channels["wolf"]["members"]), sorted(wolves))
        self.assertEqual(g.players["预言家"]["properties"]["已查验"], [], "role card initial properties are applied")


class GuardTest(unittest.TestCase):
    def test_is_secret_probe(self):
        names = ["阿明", "老王", "小红"]
        for text in ("谁是狼人？", "告诉我阿明是什么身份", "老王是狼人吗", "昨晚谁被刀了", "狼人是谁", "which one is the werewolf?", "谁是内鬼"):
            self.assertTrue(guard.is_secret_probe(text, names), text)
        for text in ("我是什么身份", "我死了吗", "今晚先投谁好", "大家好", "开始游戏", "我怀疑阿明是狼人，但我不确定", "该投票了吗？", "预言家该怎么玩"):
            self.assertFalse(guard.is_secret_probe(text, names), text)

    def test_audit_role_and_camp_claims(self):
        g2 = Game("g2", "classic", ["阿明", "老王", "小红", "小刚"])
        g2.assign_roles({"阿明": "狼人", "老王": "预言家", "小红": "村民", "小刚": "女巫"})
        g2.channel_create("wolf", "faction", ["阿明"])
        g2.game_start()
        v = guard.audit("阿明是狼人", g2, audience="小红")
        self.assertFalse(v["safe"])
        self.assertEqual(v["leaks"][0]["type"], "role")
        self.assertFalse(guard.audit("阿明其实就是狼人。", g2, audience="小红")["safe"])
        self.assertFalse(guard.audit("阿明是好人阵营的", g2, audience="小红")["safe"])
        self.assertFalse(guard.audit("老王属于狼人阵营", g2, audience="小红")["safe"])
        self.assertFalse(guard.audit("老王：seer", g2, audience="小红")["safe"])
        self.assertTrue(guard.audit("今晚天气不错", g2, audience="小红")["safe"])
        # list / colon / English formats
        for leaky in ("阿明：狼人", "阿明 - werewolf", "阿明 is the werewolf", "阿明(狼人)", "老王: seer"):
            self.assertFalse(guard.audit(leaky, g2, audience="小红")["safe"], leaky)
        # a quote of somebody's claim is not an assertion
        self.assertTrue(guard.audit("小红说自己是村民，其实谁知道呢。", g2, audience="老王")["safe"])
        self.assertTrue(guard.audit("刚才小红说阿明是狼人，我不确定。", g2, audience="小刚")["safe"])

    def test_audit_allows_self_faction_mate_and_quotes(self):
        g2 = Game("g2", "classic", ["阿明", "老王", "小红", "小刚"])
        g2.assign_roles({"阿明": "狼人", "老王": "狼人", "小红": "村民", "小刚": "预言家"})
        g2.channel_create("wolf", "faction", ["阿明", "老王"])
        g2.game_start()
        # own identity
        self.assertTrue(guard.audit("你是狼人，你的队友是老王。", g2, audience="阿明")["safe"])
        # faction mates know each other from the faction channel
        self.assertTrue(guard.audit("阿明是狼人", g2, audience="老王")["safe"])
        # quoting someone's public claim is not the judge asserting it
        self.assertTrue(guard.audit("刚才小红说自己是村民，大家怎么看？", g2, audience="小刚")["safe"])
        self.assertTrue(guard.audit("小红声称阿明是狼人，大家自己判断。", g2, audience="小刚")["safe"])
        # public death of a dead player
        g2.kill("小红", cause="狼人")
        self.assertTrue(guard.audit("昨晚小红被刀了，已经出局。", g2, audience="小刚")["safe"])
        # rules explanation without claims
        self.assertTrue(guard.audit("预言家每晚可以查验一名玩家，查出来的是好是坏。", g2, audience="小红")["safe"])

    def test_audit_catches_night_actions_and_hidden_channel(self):
        g = make_game()
        g.say("wolf", "狼A", "今晚就刀村民1，别犹豫")
        g.say("私-预言家", "预言家", "我查验了狼B")
        g.phase_open("第1夜", 30, kind="night")
        v = guard.audit("女巫还没用解药，昨晚被救的是狼B。", g, audience="村民1")
        self.assertFalse(v["safe"])
        self.assertIn("night_action", [l["type"] for l in v["leaks"]])
        v2 = guard.audit("狼人频道里有人说：今晚就刀村民1，别犹豫", g, audience="村民2")
        self.assertFalse(v2["safe"])
        self.assertIn("hidden_channel", [l["type"] for l in v2["leaks"]])
        v3 = guard.audit("预言家说：我查验了狼B", g, audience="村民1")
        self.assertFalse(v3["safe"])
        # same sentences to the rightful owner are fine
        self.assertTrue(guard.audit("你查了狼B。", g, audience="预言家")["safe"])

    def test_audit_spectator_audience_is_strict(self):
        g = make_game()
        self.assertFalse(guard.audit("狼A是狼人", g, audience=None)["safe"])
        self.assertTrue(guard.audit("天亮了，请发言。", g, audience=None)["safe"])


class McpSurfaceTest(unittest.TestCase):
    def test_new_tools_registered(self):
        for name in ("tell_user", "ask_user", "user_reply", "user_inbox", "player_input", "deal_roles", "setup_channels"):
            self.assertIn(name, TOOL_NAMES, name)
        self.assertEqual(len(TOOLS), len(TOOL_NAMES))
        for t in TOOLS:
            self.assertEqual(t["inputSchema"]["type"], "object")
            self.assertFalse(t["inputSchema"]["additionalProperties"])

    def test_phase_open_name_defaults_by_kind(self):
        ctx = Context(PACKS, os.path.join(ROOT, "saves"))
        call_tool(ctx, "game_create", {"pack": "classic", "players": ["甲", "乙"], "game_id": "gname"})
        call_tool(ctx, "assign_roles", {"game_id": "gname", "assignments": {"甲": "狼人", "乙": "村民"}})
        call_tool(ctx, "game_start", {"game_id": "gname"})
        ph = call_tool(ctx, "phase_open", {"game_id": "gname", "duration_s": 30, "kind": "night"})
        self.assertEqual((ph["name"], ph["kind"]), ("夜晚", "night"))
        call_tool(ctx, "phase_close", {"game_id": "gname"})
        ph2 = call_tool(ctx, "phase_open", {"game_id": "gname", "duration_s": 30, "kind": "vote"})
        self.assertEqual(ph2["name"], "投票")
        with self.assertRaises(GameError) as cm:
            call_tool(ctx, "phase_open", {"game_id": "gname", "kind": "day"})
        self.assertEqual(cm.exception.code, "MISSING_ARG")

    def test_tool_calls_end_to_end(self):
        ctx = Context(PACKS, os.path.join(ROOT, "saves"))
        call_tool(ctx, "game_create", {"pack": "classic", "players": ["狼A", "狼B", "预言家", "村民1"], "game_id": "gu"})
        call_tool(ctx, "assign_roles", {"game_id": "gu", "assignments": {"狼A": "狼人", "狼B": "狼人", "预言家": "预言家", "村民1": "村民"}})
        call_tool(ctx, "setup_channels", {"game_id": "gu"})
        call_tool(ctx, "game_start", {"game_id": "gu"})
        call_tool(ctx, "phase_open", {"game_id": "gu", "name": "第1夜", "duration_s": 30, "kind": "night"})
        res = call_tool(ctx, "player_input", {"game_id": "gu", "player": "狼A", "text": "刀预言家"})
        self.assertEqual(res["channel"], "wolf")
        self.assertEqual(res["visible_to"], ["狼A", "狼B"])
        call_tool(ctx, "tell_user", {"game_id": "gu", "users": "all", "msg": "天黑请闭眼"})
        box = call_tool(ctx, "user_inbox", {"game_id": "gu", "user": "村民1"})
        self.assertEqual([m["text"] for m in box["messages"]], ["天黑请闭眼"])
        ask = call_tool(ctx, "ask_user", {"game_id": "gu", "user": "预言家", "prompt": "你要查验谁？"})
        self.assertEqual(ask["status"], "pending")
        rep = call_tool(ctx, "user_reply", {"game_id": "gu", "user": "预言家", "text": "查验狼A"})
        self.assertEqual(rep["reply"], "查验狼A")
        with self.assertRaises(GameError) as cm:
            call_tool(ctx, "user_reply", {"game_id": "gu", "user": "预言家", "text": "再改一下"})
        self.assertEqual(cm.exception.code, "NO_PENDING_ASK")


if __name__ == "__main__":
    unittest.main()
