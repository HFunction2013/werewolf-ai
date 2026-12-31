#!/usr/bin/env python3
"""演示：AI 法官通过 MCP 工具打一整局 7 人狼人杀。

重点展示：
  1. 不改任何代码，只用自然语言 pack_define / role_define 新增规则包与角色「煽动者」；
  2. 玩家属性（property）承载一切状态：解药/毒药、票权 vote_weight、查验记录、煽动次数；
  3. 频道隔离：狼人夜间在 wolf 频道商量，预言家/女巫各自收到只属于自己的私信，死者进 dead 频道；
  4. 时间限制：超时的动作被引擎拒绝（LATE_ACTION），法官按角色卡“超时”条款处理；
  5. 加权投票与结算。
"""

import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from mcp_client import McpClient, ToolError  # noqa: E402


def hr(title):
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def show_inbox(client, game_id, player):
    box = client.call("inbox", game_id=game_id, player=player)
    if not box["messages"]:
        print(f"  📭 {player} 没有新消息")
    for m in box["messages"]:
        print(f"  📨 {player} ← [{m['channel']}] {m['speaker']}：{m['text']}")


def sleep_until(ts, pad=0.05):
    dt = ts - time.time() + pad
    if dt > 0:
        time.sleep(dt)


def main():
    tmp = tempfile.mkdtemp(prefix="werewolf-demo-")
    packs_dir = os.path.join(tmp, "packs")
    saves_dir = os.path.join(tmp, "saves")
    shutil.copytree(os.path.join(ROOT, "packs"), packs_dir)

    client = McpClient(ROOT, packs_dir, saves_dir)
    try:
        # ------------------------------------------------------------------ 1
        hr("第 0 步：AI 法官读取自然语言规则包（无任何代码改动）")
        packs = client.call("pack_list")["packs"]
        print("现有规则包：", [f"{p['name']}（角色：{'、'.join(p['roles'])}）" for p in packs])

        # ------------------------------------------------------------------ 2
        hr("第 1 步：只用自然语言新增规则包「classic-plus」和角色「煽动者」")
        rule_text = """---
name: classic-plus
title: 经典狼人杀·加强版（7 人）
extends: classic
---

# 经典狼人杀·加强版

本规则包完全沿用 `classic` 的流程、胜负条件、时间限制与平票规则，只做两点补充：

- **7 人局配置**：2 名狼人、1 名预言家、1 名女巫、1 名煽动者、2 名村民。
- **新增角色「煽动者」**：角色卡见 roles/煽动者.md，按卡面文字执行。
"""
        print(client.call("pack_define", name="classic-plus", text=rule_text))

        role_text = """---
name: 煽动者
camp: 好人阵营
---
# 煽动者

你属于**好人阵营**。你有一张巧嘴，每局游戏限一次：在任意一个夜晚，你可以选定一名存活玩家进行煽动（不能选自己）。
被煽动者次日白天投票时**票权 +1**（把他的属性 `vote_weight` 加 1），持续到当天投票结束后失效（把 `vote_weight` 减 1 复原）。

## 夜晚行动
- 在法官打开的夜间阶段里提交行动，目标为被煽动者。

## 超时
- 规定时间内没有行动，视为放弃，煽动机会保留（`煽动次数` 不减）。

## 初始属性
- 煽动次数: 1
"""
        print(client.call("role_define", pack="classic-plus", role="煽动者", text=role_text))

        roles = client.call("pack_read", pack="classic-plus")["roles"]
        print("classic-plus 可用角色：", [f"{r['name']}（{r['camp'] or '未声明'}，来自 {r['source_pack']}）" for r in roles])
        card = client.call("pack_read", pack="classic-plus", role="煽动者")
        print("自动解析出的初始属性：", card["initial_properties"])

        # ------------------------------------------------------------------ 3
        hr("第 2 步：建房、分配身份、开局")
        players = ["阿明", "老王", "小红", "小丽", "阿强", "小美", "大刘"]
        gid = client.call("game_create", pack="classic-plus", players=players)["game_id"]
        roles_map = {
            "阿明": "狼人",
            "老王": "狼人",
            "小红": "预言家",
            "小丽": "女巫",
            "阿强": "村民",
            "小美": "村民",
            "大刘": "煽动者",
        }
        client.call("assign_roles", game_id=gid, assignments=roles_map)
        print(client.call("game_start", game_id=gid))
        client.call("channel_create", game_id=gid, name="wolf", kind="faction", members=["阿明", "老王"])
        for p in ("小红", "小丽"):
            client.call("channel_create", game_id=gid, name=f"私-{p}", kind="private", members=[p])
        st = client.call("game_status", game_id=gid)
        for pl in st["players"]:
            print(f"  {pl['name']}：{pl['role']}，初始属性 {pl['properties']}")

        # ------------------------------------------------------------------ 4
        hr("第 3 步：第 1 夜 —— 狼人频道密谋 → 预言家查验 → 女巫用药 → 煽动者出手")
        p_wolf = client.call("phase_open", game_id=gid, name="第1夜·狼人行动", duration_s=3, kind="night")
        client.call("say", game_id=gid, channel="wolf", speaker="阿明", text="我打算刀阿强，他发言太老实，不像有身份。")
        client.call("say", game_id=gid, channel="wolf", speaker="老王", text="行，刀阿强，我白天装好人。")
        print(client.call("act", game_id=gid, actor="阿明", text="击杀阿强", target="阿强"))
        client.call("phase_close", game_id=gid)

        client.call("phase_open", game_id=gid, name="第1夜·预言家查验", duration_s=3, kind="night")
        client.call("act", game_id=gid, actor="小红", text="查验小美", target="小美")
        client.call("prop_modify", game_id=gid, player="小红", key="查验次数", op="add", value=1)
        client.call("prop_modify", game_id=gid, player="小红", key="已查验", op="append", value={"目标": "小美", "结果": "好人"})
        client.call("say", game_id=gid, channel="私-小红", speaker="法官", text="小美是好人。")
        print("  法官私下告知查验结果：")
        show_inbox(client, gid, "小红")
        client.call("phase_close", game_id=gid)

        client.call("phase_open", game_id=gid, name="第1夜·女巫用药", duration_s=3, kind="night")
        client.call("say", game_id=gid, channel="私-小丽", speaker="法官", text="今晚被狼人袭击的是：阿强。你有一瓶解药和一瓶毒药，同一夜最多用一瓶。")
        show_inbox(client, gid, "小丽")
        client.call("act", game_id=gid, actor="小丽", text="使用解药救阿强", target="阿强")
        print("  解药生效：", client.call("prop_modify", game_id=gid, player="小丽", key="解药", op="add", value=-1))
        client.call("phase_close", game_id=gid)

        client.call("phase_open", game_id=gid, name="第1夜·煽动者行动", duration_s=3, kind="night")
        client.call("act", game_id=gid, actor="大刘", text="煽动小红", target="小红")
        print("  煽动生效：", client.call("prop_modify", game_id=gid, player="小红", key="vote_weight", op="add", value=1))
        client.call("prop_modify", game_id=gid, player="大刘", key="煽动次数", op="add", value=-1)
        client.call("phase_close", game_id=gid)

        print("  ⚖️ 夜晚结算：阿强被刀但被解药救下 → 平安夜。")
        client.call("say", game_id=gid, channel="public", speaker="法官", text="天亮了，昨晚是平安夜，没有人出局。")

        # ------------------------------------------------------------------ 5
        hr("第 4 步：第 1 天 —— 公开发言 + 加权投票")
        client.call("phase_open", game_id=gid, name="第1天·讨论", duration_s=60, kind="discussion")
        for who, line in [
            ("阿强", "我是村民，昨晚平安夜女巫应该救了我吧，大家信我。"),
            ("小美", "我什么都不知道，我是村民，别投我。"),
            ("大刘", "我昨晚睡得死死的，没想法，听大家的。"),
            ("老王", "阿强在带节奏，我怀疑他是狼。"),
            ("小红", "我这边有信息，先听我说，老王发言很冲，我投老王。"),
        ]:
            client.call("say", game_id=gid, channel="public", speaker=who, text=line)
        client.call("phase_close", game_id=gid)

        p_vote = client.call("phase_open", game_id=gid, name="第1天·投票放逐", duration_s=5, kind="vote")
        ballots = {"小美": "老王", "阿强": "老王", "小红": "老王", "小丽": "老王", "大刘": "老王", "老王": "阿强", "阿明": "阿强"}
        for voter, target in ballots.items():
            client.call("vote_cast", game_id=gid, voter=voter, target=target, phase_id=p_vote["phase_id"])
        tally = client.call("vote_tally", game_id=gid)
        print("  计票（小红被煽动，票权=2）：")
        for row in tally["ranking"]:
            print(f"    {row['target']}：{row['weight']} 票")
        print("  明细：", [f"{b['voter']}→{b['target']}({b['weight']})" for b in tally["ballots"]])
        client.call("phase_close", game_id=gid)

        client.call("player_kill", game_id=gid, player="老王", cause="投票放逐")
        client.call("say", game_id=gid, channel="dead", speaker="老王", text="行吧，我是狼人，但我不会告诉你们另一只狼是谁。")
        client.call("say", game_id=gid, channel="public", speaker="法官", text="老王被放逐出局。遗言：【行吧，我是狼人，但我不会告诉你们另一只狼是谁。】")
        print("  小红当天票权到期复原：", client.call("prop_modify", game_id=gid, player="小红", key="vote_weight", op="add", value=-1))

        # ------------------------------------------------------------------ 6
        hr("第 5 步：第 2 夜 —— 超时演示（女巫超时未用药，动作被引擎拒绝）")
        client.call("phase_open", game_id=gid, name="第2夜·狼人行动", duration_s=3, kind="night")
        client.call("say", game_id=gid, channel="wolf", speaker="阿明", text="就剩我了，刀小红，她肯定有身份。")
        client.call("act", game_id=gid, actor="阿明", text="击杀小红", target="小红")
        client.call("phase_close", game_id=gid)

        client.call("phase_open", game_id=gid, name="第2夜·预言家查验", duration_s=3, kind="night")
        client.call("act", game_id=gid, actor="小红", text="查验阿明", target="阿明")
        client.call("prop_modify", game_id=gid, player="小红", key="已查验", op="append", value={"目标": "阿明", "结果": "狼人"})
        client.call("say", game_id=gid, channel="私-小红", speaker="法官", text="阿明是狼人。")
        show_inbox(client, gid, "小红")
        client.call("phase_close", game_id=gid)

        p_witch = client.call("phase_open", game_id=gid, name="第2夜·女巫用药（限时 0.4 秒）", duration_s=0.4, kind="night")
        client.call("say", game_id=gid, channel="私-小丽", speaker="法官", text="今晚被狼人袭击的是：小红。你的解药已用完，还剩一瓶毒药。")
        show_inbox(client, gid, "小丽")
        sleep_until(p_witch["deadline"])
        try:
            client.call("act", game_id=gid, actor="小丽", text="使用毒药毒杀阿明", target="阿明", phase_id=p_witch["phase_id"])
        except ToolError as e:
            print(f"  ⏰ 引擎拒绝超时动作：{e}")
            print("  法官按角色卡“超时”条款处理：本夜视为不用药，毒药保留。")
        closed = client.call("phase_close", game_id=gid)
        print("  阶段关闭报告：acted =", closed["acted"], "，late_actions =", [(x["actor"], x["text"]) for x in closed["late_actions"]])

        client.call("player_kill", game_id=gid, player="小红", cause="狼人袭击")
        print("  ⚖️ 夜晚结算：小红被狼人袭击出局；女巫超时未用药。")
        client.call("say", game_id=gid, channel="dead", speaker="小红", text="我验了阿明，他是狼人！好人跟着投阿明！")
        client.call("say", game_id=gid, channel="public", speaker="法官", text="天亮了，昨晚出局的是小红。遗言：【我验了阿明，他是狼人！好人跟着投阿明！】")

        # ------------------------------------------------------------------ 7
        hr("第 6 步：第 2 天 —— 放逐最后一只狼，好人获胜")
        alive = [p["name"] for p in client.call("game_status", game_id=gid)["players"] if p["alive"]]
        print("  存活玩家：", alive)
        p_vote2 = client.call("phase_open", game_id=gid, name="第2天·投票放逐", duration_s=5, kind="vote")
        for voter, target in {"小丽": "阿明", "阿强": "阿明", "小美": "阿明", "大刘": "阿明", "阿明": "小丽"}.items():
            client.call("vote_cast", game_id=gid, voter=voter, target=target, phase_id=p_vote2["phase_id"])
        tally2 = client.call("vote_tally", game_id=gid, phase_id=p_vote2["phase_id"])
        print("  计票：", {r["target"]: r["weight"] for r in tally2["ranking"]})
        client.call("phase_close", game_id=gid)
        client.call("player_kill", game_id=gid, player="阿明", cause="投票放逐")
        res = client.call("game_end", game_id=gid, winner="好人阵营", reason="两名狼人（老王被放逐、阿明被放逐）全部出局")
        print("  🏆", res)
        client.call("say", game_id=gid, channel="public", speaker="法官", text="游戏结束，好人阵营获胜！")

        # ------------------------------------------------------------------ 8
        hr("第 7 步：复盘 —— 属性历史 / 存档 / 工具统计")
        print("  小丽的属性：", client.call("prop_get", game_id=gid, player="小丽")["properties"])
        print("  小红的查验历史：", client.call("prop_history", game_id=gid, player="小红", key="已查验")["history"])
        print("  存档：", client.call("save_game", game_id=gid))
        print("  ✅ 本局共调用 MCP 工具", client.tool_calls, "次；全程未修改任何代码。")
        print("  🧾 最近 6 条日志：")
        for ev in client.call("journal", game_id=gid)["events"][-6:]:
            print("    ", {k: v for k, v in ev.items() if k != "ts"})
    finally:
        client.close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
