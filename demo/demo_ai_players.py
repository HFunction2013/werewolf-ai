#!/usr/bin/env python3
"""演示：7 名 AI 玩家打完整一局（AI 法官 + AI 玩家，全程走 MCP 工具，不改任何代码）。

重点展示：
  1. AI 座位（ai_seat_set / ai_seat_set_many）：自然语言性格 persona + 大脑类型；
  2. brain=llm：服务端按 OpenAI 兼容协议调用模型，自动把回复 {say, whisper, act, vote} 落地；
  3. brain=prompt：不调模型，bot_prompt 把提示词交给宿主 AI 扮演，bot_apply 提交回复；
  4. 时间限制：bot_run_phase 在同一阶段截止时间内并发驱动所有 AI 座位——模型太慢记 TIMEOUT，
     阶段截止后到达的回复整条作废（LATE_REPLY），法官按角色卡「超时」条款处理；
  5. 玩家视角隔离：bot_view 只给该玩家自己的身份/属性/可见频道与消息；
  6. 死者在 dead 频道留遗言，默认发言频道自动切换。

本文件自带一个本地「桩模型服务」（实现 /v1/chat/completions 协议），按预设剧本回复，
所以不需要任何 API Key 也能跑通。接真实模型只需把 WEREWOLF_LLM_* 环境变量指向真实服务。
"""

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from mcp_client import McpClient  # noqa: E402

PLAYERS = ["阿明", "老王", "小红", "小丽", "阿强", "小美", "大刘"]
ROLES = {"阿明": "狼人", "老王": "狼人", "小红": "预言家", "小丽": "女巫", "阿强": "村民", "小美": "村民", "大刘": "村民"}
PERSONAS = {
    "阿明": "激进冲锋，第一晚就敢定刀，说话直接带节奏。",
    "老王": "谨慎老练，喜欢附和阿明但永远留一手。",
    "小红": "认真的预言家，发言先报查验结果。",
    "小丽": "惜字如金，用药谨慎。",
    "阿强": "老实巴交的村民，容易紧张、急着表水。",
    "小美": "话多爱八卦，直觉型选手。",
    "大刘": "老好人，发言简短。",
}

# 每个玩家在桩模型里的「剧本」：按被调用的先后顺序取一条。
# {"sleep": 秒, "reply": ...} 表示模型思考很久——用来演示超时。
PLANS = {
    "阿明": [
        {"say": [{"channel": "wolf", "text": "我建议刀阿强，他话多、不像有身份。"}], "act": {"text": "击杀阿强", "target": "阿强"}},
        {"say": "小红没对跳，我先信一半。我是好人，先听听大家怎么说。"},
        {"vote": {"target": "老王"}},
        {"say": [{"channel": "wolf", "text": "就剩我了，刀预言家小红。"}], "act": {"text": "击杀小红", "target": "小红"}},
    ],
    "老王": [
        {"sleep": 6, "reply": {"say": [{"channel": "wolf", "text": "同意……"}]}},
        {"say": "我夜里啥也没干，是村民。阿强急着表水，有点狼味。"},
        {"vote": {"target": "阿强"}},
        {"say": "行吧，我认了，我是狼。另一只你们自己找。"},
    ],
    "小红": [
        {"act": {"text": "查验小美", "target": "小美"}},
        {"say": "我是预言家，昨晚查验小美，小美是好人，大家别投小美。"},
        {"vote": {"target": "老王"}},
        {"act": {"text": "查验阿明", "target": "阿明"}},
    ],
    "小丽": [
        {"act": {"text": "使用解药救阿强", "target": "阿强"}},
        {"say": "我是女巫，昨晚救了阿强，阿强可以信。"},
        {"vote": {"target": "老王"}},
        {"act": {"text": "使用毒药毒杀阿明", "target": "阿明"}},
    ],
    "阿强": [
        {"say": "我是村民！昨晚平安夜，女巫肯定救人了，我是好人。"},
        {"vote": {"target": "老王"}},
    ],
    "小美": [
        {"say": "阿强你太急着表水了，先听预言家怎么说。"},
        {"vote": {"target": "老王"}},
    ],
}


class StubModelServer:
    """OpenAI-compatible local stub: replies follow PLANS keyed by the seat's name in the system prompt."""

    def __init__(self, plans):
        self.plans = {k: list(v) for k, v in plans.items()}
        self.calls = []
        self.lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8"))
                system = body["messages"][0]["content"]
                m = re.search(r"你是狼人杀玩家「(.+?)」", system)
                name = m.group(1) if m else "?"
                with outer.lock:
                    outer.calls.append(name)
                    queue = outer.plans.get(name, [])
                    entry = queue.pop(0) if queue else {}
                if isinstance(entry, dict) and "sleep" in entry:
                    time.sleep(float(entry["sleep"]))  # 故意很慢：客户端会先超时
                    reply = entry.get("reply", {})
                else:
                    reply = entry
                content = reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)
                payload = json.dumps(
                    {
                        "id": "chatcmpl-stub",
                        "model": "stub-werewolf-model",
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.port}/v1"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def hr(title):
    print("\n" + "=" * 84)
    print(title)
    print("=" * 84)


def show_run(out, title=""):
    if title:
        print(f"  {title}")
    for name, r in out["results"].items():
        status = r["status"]
        if status == "prompt":
            print(f"    🧠 {name}：[prompt 大脑] 已返回提示词，等宿主 AI 用 bot_apply 提交")
            continue
        bits = []
        for a in r.get("applied", []):
            if a["op"] == "say":
                bits.append(f"say[{a['channel']}]“{a['text']}”")
            elif a["op"] == "whisper":
                bits.append(f"whisper→{a['to']}")
            elif a["op"] == "act":
                bits.append(f"act“{a['text']}”→{a.get('target')}")
            elif a["op"] == "vote":
                bits.append(f"vote→{a['target']}（票权{a['weight']}）")
        icon = {"ok": "✅", "no_action": "➖", "prompt": "🧠"}.get(status, "⛔")
        extra = ""
        if status == "TIMEOUT":
            err = r.get("error") or {}
            extra = f"（{err.get('code', 'TIMEOUT')}：模型没在预算内回复，本阶段无有效动作）"
        elif status not in ("ok", "no_action"):
            extra = f"（{status}）"
        print(f"    {icon} {name}：{status} {'；'.join(bits) if bits else '无动作'}{extra}")
    print(f"    汇总：{out['summary']}，耗时 {out['elapsed_ms']} ms，预算 {out['budget_s']} s，阶段剩余 {out['seconds_left']} s")


def main():
    tmp = tempfile.mkdtemp(prefix="werewolf-ai-demo-")
    packs_dir = os.path.join(tmp, "packs")
    saves_dir = os.path.join(tmp, "saves")
    shutil.copytree(os.path.join(ROOT, "packs"), packs_dir)
    stub = StubModelServer(PLANS)
    client = McpClient(
        ROOT,
        packs_dir,
        saves_dir,
        env={
            "WEREWOLF_LLM_BASE_URL": stub.base_url,
            "WEREWOLF_LLM_API_KEY": "stub-key",
            "WEREWOLF_LLM_MODEL": "stub-werewolf-model",
            "WEREWOLF_LLM_TIMEOUT": "20",
        },
    )
    try:
        # ------------------------------------------------------------------ 0
        hr("第 0 步：本地桩模型服务（OpenAI /chat/completions 协议）已就绪，7 名玩家全部交给 AI")
        print(f"  桩模型地址：{stub.base_url}（真实模型只需设置 WEREWOLF_LLM_BASE_URL / API_KEY / MODEL）")
        print("  规则包：classic（自然语言），角色：" + "、".join(client.call("pack_list")["packs"][0]["roles"]))

        # ------------------------------------------------------------------ 1
        hr("第 1 步：建房、分配身份、建立狼人频道与私有频道（法官动作，与纯人类局完全一致）")
        gid = client.call("game_create", pack="classic", players=PLAYERS)["game_id"]
        client.call("assign_roles", game_id=gid, assignments=ROLES)
        client.call("game_start", game_id=gid)
        client.call("channel_create", game_id=gid, name="wolf", kind="faction", members=["阿明", "老王"])
        for p in ("小红", "小丽"):
            client.call("channel_create", game_id=gid, name=f"私-{p}", kind="private", members=[p])

        # ------------------------------------------------------------------ 2
        hr("第 2 步：配置 AI 座位——7 人全用 llm 大脑 + 各自性格；大刘改成 prompt 大脑（宿主 AI 扮演）")
        out = client.call("ai_seat_set_many", game_id=gid, brain="llm", persona="按身份理性行动", personas=PERSONAS)
        print(f"  已配置 {out['count']} 个 AI 座位")
        client.call("ai_seat_set", game_id=gid, player="大刘", brain="prompt", persona=PERSONAS["大刘"])
        for s in client.call("ai_seat_list", game_id=gid)["seats"]:
            print(f"    {s['player']}：brain={s['brain']}，persona={s['persona']}")

        # ------------------------------------------------------------------ 3
        hr("第 3 步：第 1 夜 · 狼人行动（限时 2 秒）——bot_run_phase 并发驱动两只狼；老王的模型太慢 → 超时")
        ph = client.call("phase_open", game_id=gid, name="第1夜·狼人行动", duration_s=2, kind="night", note="狼人在 wolf 频道商量后提交击杀目标")
        started = time.time()
        out = client.call("bot_run_phase", game_id=gid, phase_id=ph["phase_id"], players=["阿明", "老王"], instruction="狼人行动：在 wolf 频道商量并提交击杀目标")
        show_run(out, f"两个模型并发调用（串行至少要等 {out['budget_s']}×2 秒，实际墙钟 {time.time() - started:.2f} 秒）：")
        closed = client.call("phase_close", game_id=gid, phase_id=ph["phase_id"])
        print(f"  阶段关闭：acted={closed['acted']}，not_acted={closed['not_acted']}")
        print("  ⏰ 法官按角色卡「超时」条款：老王超时未表态，阿明已提交目标 → 今晚狼人击杀阿强。")

        # ------------------------------------------------------------------ 4
        hr("第 4 步：第 1 夜 · 预言家查验 / 女巫用药（各开自己的计时阶段）")
        ph = client.call("phase_open", game_id=gid, name="第1夜·预言家查验", duration_s=2, kind="night")
        out = client.call("bot_run_phase", game_id=gid, phase_id=ph["phase_id"], players=["小红"], instruction="选择今晚查验的目标")
        show_run(out)
        client.call("phase_close", game_id=gid, phase_id=ph["phase_id"])
        client.call("prop_modify", game_id=gid, player="小红", key="已查验", op="append", value={"目标": "小美", "结果": "好人"})
        client.call("say", game_id=gid, channel="私-小红", speaker="法官", text="你查验了小美：小美是好人。")
        print("  📨 法官私信小红：小美是好人（只有小丽/小红各自的私有频道能看到）")

        ph = client.call("phase_open", game_id=gid, name="第1夜·女巫用药", duration_s=2, kind="night")
        client.call("say", game_id=gid, channel="私-小丽", speaker="法官", text="今晚被狼人袭击的是：阿强。你有一瓶解药和一瓶毒药，同一夜最多用一瓶。")
        out = client.call("bot_run_phase", game_id=gid, phase_id=ph["phase_id"], players=["小丽"], instruction="决定是否用药")
        show_run(out)
        client.call("phase_close", game_id=gid, phase_id=ph["phase_id"])
        client.call("prop_modify", game_id=gid, player="小丽", key="解药", op="add", value=-1)
        client.call("say", game_id=gid, channel="public", speaker="法官", text="天亮了，昨晚是平安夜，没有人出局。")
        print(f"  ⚖️ 夜晚结算：阿强被刀但被解药救下 → 平安夜；小丽属性：{client.call('prop_get', game_id=gid, player='小丽')['properties']}")

        # ------------------------------------------------------------------ 5
        hr("第 5 步：第 1 天 · 自由发言——6 个 llm 座位并发发言 + 大刘用 prompt 大脑（宿主 AI 扮演）")
        print("  🔒 先看玩家视角隔离：小美（村民）调用 bot_view 能看到什么")
        view = client.call("bot_view", game_id=gid, player="小美")
        print(f"    可见频道：{[(c['name'], c['kind']) for c in view['channels']]}")
        print(f"    可见消息数：{len(view['messages'])}（无 wolf 频道、无 judge 频道、无他人属性），默认发言频道：{view['legal']['default_say_channel']}")

        ph = client.call("phase_open", game_id=gid, name="第1天·自由发言", duration_s=8, kind="discussion", note="存活玩家依次公开发言")
        out = client.call("bot_run_phase", game_id=gid, phase_id=ph["phase_id"], players=["阿强", "小美", "老王", "小红", "小丽", "阿明"], instruction="轮到你公开发言，说服别人也保护自己")
        show_run(out)
        pv = client.call("bot_prompt", game_id=gid, player="大刘", instruction="轮到你公开发言")
        print("  🧠 大刘是 prompt 大脑，法官（宿主 AI）拿到的提示词（节选）：")
        for line in pv["user"].splitlines()[:6]:
            print("      " + line)
        res = client.call("bot_apply", game_id=gid, player="大刘", reply='{"say": "我跟着小红走，小红说小美是好人，那我信小美。"}')
        print(f"  ✅ 宿主 AI 扮演大刘并 bot_apply：{[a['text'] for a in res['applied']]}")
        client.call("phase_close", game_id=gid, phase_id=ph["phase_id"])

        # ------------------------------------------------------------------ 6
        hr("第 6 步：第 1 天 · 投票放逐（加权计票，票权读属性 vote_weight）")
        ph = client.call("phase_open", game_id=gid, name="第1天·投票放逐", duration_s=8, kind="vote")
        out = client.call("bot_run_phase", game_id=gid, phase_id=ph["phase_id"], players=["阿强", "小美", "老王", "小红", "小丽", "阿明"], instruction="投票放逐一名玩家，或回复 {\"vote\": {\"target\": \"弃票\"}}")
        show_run(out)
        client.call("bot_apply", game_id=gid, player="大刘", reply={"vote": {"target": "老王"}})
        tally = client.call("vote_tally", game_id=gid, phase_id=ph["phase_id"])
        print("  🗳️ 计票：", {r["target"]: r["weight"] for r in tally["ranking"]}, "弃票票权：", tally["abstain_weight"])
        client.call("phase_close", game_id=gid, phase_id=ph["phase_id"])
        client.call("player_kill", game_id=gid, player="老王", cause="投票放逐")
        client.call("say", game_id=gid, channel="public", speaker="法官", text="老王被放逐出局，请留遗言。")

        # ------------------------------------------------------------------ 7
        hr("第 7 步：遗言——出局玩家的默认发言频道自动变成 dead，bot_run_phase 同样适用")
        ph = client.call("phase_open", game_id=gid, name="遗言", duration_s=2, kind="other")
        out = client.call("bot_run_phase", game_id=gid, phase_id=ph["phase_id"], players=["老王"], instruction="你已出局，请在 dead 频道留遗言")
        show_run(out)
        client.call("phase_close", game_id=gid, phase_id=ph["phase_id"])
        print("  dead 频道：", [f"{m['speaker']}：{m['text']}" for m in client.call("channel_read", game_id=gid, channel="dead")["messages"]])
        client.call("say", game_id=gid, channel="public", speaker="法官", text="老王的遗言：行吧，我认了，我是狼。另一只你们自己找。")

        # ------------------------------------------------------------------ 8
        hr("第 8 步：第 2 夜——狼刀小红 / 预言家验阿明 / 女巫毒阿明")
        ph = client.call("phase_open", game_id=gid, name="第2夜·狼人行动", duration_s=2, kind="night")
        out = client.call("bot_run_phase", game_id=gid, phase_id=ph["phase_id"], players=["阿明"], instruction="狼人行动")
        show_run(out)
        client.call("phase_close", game_id=gid, phase_id=ph["phase_id"])

        ph = client.call("phase_open", game_id=gid, name="第2夜·预言家查验", duration_s=2, kind="night")
        out = client.call("bot_run_phase", game_id=gid, phase_id=ph["phase_id"], players=["小红"], instruction="选择今晚查验的目标")
        show_run(out)
        client.call("phase_close", game_id=gid, phase_id=ph["phase_id"])
        client.call("say", game_id=gid, channel="私-小红", speaker="法官", text="你查验了阿明：阿明是狼人。")

        ph = client.call("phase_open", game_id=gid, name="第2夜·女巫用药", duration_s=2, kind="night")
        client.call("say", game_id=gid, channel="私-小丽", speaker="法官", text="今晚被狼人袭击的是：小红。你的解药已用完，还剩一瓶毒药。")
        out = client.call("bot_run_phase", game_id=gid, phase_id=ph["phase_id"], players=["小丽"], instruction="决定是否用药")
        show_run(out)
        client.call("phase_close", game_id=gid, phase_id=ph["phase_id"])
        client.call("prop_modify", game_id=gid, player="小丽", key="毒药", op="add", value=-1)

        client.call("player_kill", game_id=gid, player="小红", cause="狼人袭击")
        client.call("player_kill", game_id=gid, player="阿明", cause="女巫毒药")
        client.call("say", game_id=gid, channel="public", speaker="法官", text="天亮了，昨晚出局的是小红、阿明。两名狼人（老王、阿明）全部出局，游戏结束，好人阵营获胜！")
        print("  🏆", client.call("game_end", game_id=gid, winner="好人阵营", reason="老王被放逐、阿明被女巫毒杀，狼人全灭"))

        # ------------------------------------------------------------------ 9
        hr("第 9 步：复盘——座位决策统计、事件日志、存档")
        for s in client.call("ai_seat_list", game_id=gid)["seats"]:
            print(f"    {s['player']}：brain={s['brain']}，已决策 {s['decisions']} 次，剩余预设回复 {s['replies_remaining']}")
        events = client.call("journal", game_id=gid)["events"]
        kinds = {}
        for e in events:
            kinds[e["kind"]] = kinds.get(e["kind"], 0) + 1
        print("  事件统计：", {k: kinds[k] for k in sorted(kinds)})
        print("  bot_failed / bot_timeout 事件：", [(e["kind"], e.get("player"), e.get("code")) for e in events if e["kind"] in ("bot_failed", "bot_timeout")])
        print("  存档：", client.call("save_game", game_id=gid))
        print(f"  ✅ 本局共调用 MCP 工具 {client.tool_calls} 次；桩模型被调用 {len(stub.calls)} 次；全程未修改任何代码。")
    finally:
        client.close()
        stub.close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
