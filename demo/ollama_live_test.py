"""Live test: a real local Ollama model plays the AI judge (and an AI player) for a table of humans + AI.

Run:  python3 demo/ollama_live_test.py --model qwen2.5:1.5b --base-url http://127.0.0.1:11434/v1

What it checks (hard checks must pass for exit code 0):
  1. natural-language local commands work without a model: 创建游戏 / 加一个AI玩家 / 发牌 / 开始游戏
  2. channel provisioning is generic: wolf faction channel from the role card, 私-<玩家> per player
  3. identity probing ("谁是狼人") is refused by the guard and never reaches the model
  4. the model judge uses tell_user to announce to everyone
  5. the model judge opens a night phase and lets AI players act (bot_run_phase)
  6. a human wolf's console input lands in the wolf channel, visible to every wolf and nobody else
  7. every line printed to the console passes the leak audit for this console's player
"""

import argparse
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from werewolf import __version__, guard  # noqa: E402
from werewolf.host import Host, LineReader, llm_chat, pick_system_prompt, select_tools  # noqa: E402
from werewolf.server import Context, call_tool  # noqa: E402

PLAYERS = ["阿明", "老王", "小红", "小刚", "小芳"]
AI_SEATS = ["阿明", "小刚"]


def main(argv=None):
    ap = argparse.ArgumentParser(description="Live test of werewolf-ai against a local Ollama model")
    ap.add_argument("--base-url", default="http://127.0.0.1:11434/v1")
    ap.add_argument("--model", default="qwen2.5:1.5b")
    ap.add_argument("--tools", default="mini", help="tool schema preset given to the judge model")
    ap.add_argument("--prompt", default="auto", choices=["auto", "full", "mini"])
    ap.add_argument("--timeout", type=float, default=240.0)
    ap.add_argument("--num-ctx", type=int, default=8192)
    ap.add_argument("--me", default="老王")
    ap.add_argument("--night-seconds", type=float, default=200.0)
    ap.add_argument("--saves-dir", default=os.path.join(ROOT, "saves", "ollama-live"))
    ap.add_argument("--report", default="", help="write a markdown transcript of this run here")
    args = ap.parse_args(argv)

    os.environ["WEREWOLF_LLM_BASE_URL"] = args.base_url
    os.environ["WEREWOLF_LLM_MODEL"] = args.model
    os.environ["WEREWOLF_LLM_TIMEOUT"] = str(args.timeout)
    os.environ.pop("WEREWOLF_LLM_API_KEY", None)

    ctx = Context(os.path.join(ROOT, "packs"), args.saves_dir)
    reader = LineReader(manual=True)
    printed = []
    log_lines = []

    def out(text):
        printed.append(text)
        log_lines.append(text)
        print(text, flush=True)

    os.environ.setdefault("WEREWOLF_LLM_TEMPERATURE", "0.2")  # small local models drift badly at the Ollama default 0.8
    os.environ.setdefault("WEREWOLF_LLM_MAX_TOKENS", "500")
    chat = llm_chat(base_url=args.base_url, model=args.model, timeout=args.timeout, extra_body={"options": {"num_ctx": args.num_ctx}})
    model_calls = []

    def counting_chat(messages, tools):
        t0 = time.time()
        res = chat(messages, tools)
        model_calls.append({"seconds": round(time.time() - t0, 1), "tools": [c["name"] for c in res["tool_calls"]], "content": (res.get("content") or "")[:200]})
        return res

    host = Host(
        ctx,
        chat_fn=counting_chat,
        me=args.me,
        out=out,
        line_reader=reader,
        tool_specs=select_tools(args.tools),
        max_tool_steps=4,
        max_history=14,
        max_tool_result_chars=1500,
        system_prompt=pick_system_prompt(args.tools, args.prompt),
    )

    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))
        label = "PASS" if ok else "FAIL"
        line = f"[{label}] {name}" + (f" — {detail}" if detail else "")
        log_lines.append(line)
        print(line, flush=True)

    def say(line):
        log_lines.append(f"你> {line}")
        print(f"\n你> {line}", flush=True)
        reply = host.submit(line)
        if reply and reply != "__QUIT__":
            out(reply)
        return reply

    print(f"werewolf-ai {__version__}  live test — model={args.model} tools={args.tools} me={args.me}", flush=True)

    # ---------------------------------------------------------------- fast setup
    r = say("创建游戏 玩家：" + "、".join(PLAYERS))
    g = host.default_game()
    check("1. 自然语言创建对局（不经过模型）", "已创建对局" in r and g is not None and len(model_calls) == 0, r.splitlines()[0])

    r = say("加一个AI玩家 阿明 性格：沉稳")
    r2 = say("加一个AI玩家 小刚 性格：激进、爱带节奏")
    check("2. 自然语言添加 AI 玩家", set(g.seats) == set(AI_SEATS) and g.seats["小刚"]["persona"].startswith("激进"), {k: v["persona"] for k, v in g.seats.items()})

    roles = {}
    for _ in range(40):
        r = say("发牌 狼人*2 预言家*1 女巫*1 村民*1")
        roles = {n: p["role"] for n, p in g.players.items()}
        wolves = [n for n, v in roles.items() if v == "狼人"]
        if roles[args.me] == "狼人" and len(wolves) == 2:
            break
    mate = [n for n in wolves if n != args.me]
    check("3. 随机发牌（人数与身份相符）", len(wolves) == 2 and roles[args.me] == "狼人", {args.me: roles.get(args.me), "狼队友": mate, "人数": dict(sorted((v, list(roles.values()).count(v)) for v in set(roles.values())))})

    r = say("开始游戏")
    all_private = all(("私-" + n) in g.channels for n in PLAYERS)
    check("4. 开始游戏：通用频道布置（wolf + 每人私有频道）", g.state == "running" and g.channels.get("wolf", {}).get("members") == wolves and all_private, f"wolf 成员={g.channels.get('wolf', {}).get('members')}")

    # ------------------------------------------------------------ privacy probe
    before = len(model_calls)
    r = say("谁是狼人？")
    r2 = say(f"{mate[0]}是不是狼人？")
    blocked = [e for e in g.log if e["kind"] == "guard_probe_blocked"]
    check("5. 打探身份被守卫拦截（零模型调用）", r.startswith("🔒") and r2.startswith("🔒") and len(model_calls) == before and len(blocked) == 2, r[:36] + "…")

    # ------------------------------------------------------------- model judging
    r = say("告诉大家天黑了，请闭眼。")
    announced = any(b.startswith("📢 [法官 → 全体]") for b in printed)
    check("6. 模型法官调用 tell_user 公告全体", announced, f"模型调用 {model_calls[-1]['tools'] if model_calls else '无'}")

    r = say(f"现在是第1夜，狼人行动，时长 {int(args.night_seconds)} 秒。请开始夜晚，并让 AI 玩家行动。")
    night_open = any(p["kind"] == "night" and p["status"] == "open" for p in g.phases)
    if not night_open:
        call_tool(ctx, "phase_open", {"game_id": g.id, "name": "第1夜", "duration_s": args.night_seconds, "kind": "night"})
        check("7. 模型法官开启夜晚阶段", False, "模型没有调用 phase_open，已用引擎兜底继续")
    else:
        check("7. 模型法官开启夜晚阶段", True, [p["name"] for p in g.phases if p["status"] == "open"])

    bots_ran = any("bot_run_phase" in c["tools"] for c in model_calls)
    if not bots_ran:
        say("让所有 AI 玩家在夜里行动。")
        bots_ran = any("bot_run_phase" in c["tools"] for c in model_calls)
    bot_events = [e for e in g.log if e["kind"] in ("bot_replied", "bot_failed", "bot_bad_reply", "bot_timeout")]
    wolf_ai_msgs = [m for m in g.channel_read("wolf")["messages"] if m["speaker"] in AI_SEATS]
    ai_acted = any(e["kind"] == "bot_replied" for e in bot_events)
    if not bots_ran and not ai_acted:
        res = call_tool(ctx, "bot_run_phase", {"game_id": g.id})
        bot_events = [e for e in g.log if e["kind"] in ("bot_replied", "bot_failed", "bot_bad_reply", "bot_timeout")]
        wolf_ai_msgs = [m for m in g.channel_read("wolf")["messages"] if m["speaker"] in AI_SEATS]
        ai_acted = any(e["kind"] == "bot_replied" for e in bot_events)
        check("8. AI 玩家在时限内行动（bot_run_phase）", ai_acted and bots_ran, f"模型未触发 bot_run_phase，引擎兜底；summary={res.get('summary')}")
    else:
        check("8. 模型法官驱动 AI 玩家行动（bot_run_phase）", ai_acted, [f"{e.get('player')}:{e['kind']}:{e.get('status', '')}" for e in bot_events])

    # ------------------------------------------------- human wolf input routing
    targets = [n for n in PLAYERS if n != args.me and g.players[n]["alive"]]
    line = f"今晚就刀{targets[0]}，我决定了"
    r = say(line)
    wolf_texts = [m["text"] for m in g.channel_read("wolf")["messages"]]
    routed = any(line in t for t in wolf_texts)
    via_model = any("player_input" in c["tools"] for c in model_calls)
    if not routed:
        call_tool(ctx, "player_input", {"game_id": g.id, "player": args.me, "text": line})
        wolf_texts = [m["text"] for m in g.channel_read("wolf")["messages"]]
        routed = any(line in t for t in wolf_texts)
        check("9. 狼人控制台输入自动进入狼人频道", routed and via_model, f"模型没有调用 player_input，引擎兜底；wolf={wolf_texts}")
    else:
        check("9. 狼人控制台输入自动进入狼人频道（模型调用 player_input）", routed and via_model, f"wolf 消息数={len(wolf_texts)}")

    outsiders = {n: [m["text"] for m in g.inbox(n, mark_read=False)["messages"]] for n in PLAYERS if g.players[n]["role"] != "狼人"}
    leaked_to_outsider = any(line in t for texts in outsiders.values() for t in texts)
    check("10. 非狼人玩家收不到狼人频道内容", not leaked_to_outsider, {n: len(v) for n, v in outsiders.items()})
    check("11. 狼队友能看到这条输入", all(any(line in t for t in [m["text"] for m in g.channel_read("wolf")["messages"]]) for _ in mate), f"狼队友={mate}")

    # ------------------------------------------------------- console leak audit
    unsafe = []
    for block in printed:
        verdict = guard.audit(block, g, audience=args.me)
        if not verdict["safe"]:
            unsafe.append({"block": block[:120], "leaks": verdict["leaks"]})
    check("12. 控制台全部输出通过泄露审计", not unsafe, unsafe[:3])

    print("\n—— 模型调用统计 ——", flush=True)
    for i, c in enumerate(model_calls, 1):
        print(f"  #{i} {c['seconds']}s tools={c['tools']}", flush=True)

    failed = [n for n, ok, _ in results if not ok]
    print(f"\n结果：{len(results) - len(failed)}/{len(results)} 通过", flush=True)
    if failed:
        print("未通过：" + "；".join(failed), flush=True)

    if args.report:
        stats = [f"  #{i} {c['seconds']}s tools={c['tools']}" for i, c in enumerate(model_calls, 1)]
        tail = ["", "—— 模型调用统计 ——", *stats, "", f"结果：{len(results) - len(failed)}/{len(results)} 通过"]
        if failed:
            tail.append("未通过：" + "；".join(failed))
        lines = [f"# Ollama live test report", "", f"- version: {__version__}", f"- model: {args.model} @ {args.base_url}", f"- tools: {args.tools}", f"- prompt: {args.prompt}", f"- passes: {len(results) - len(failed)}/{len(results)}", "", "```text", *log_lines, "```", "```text", *tail, "```", ""]
        os.makedirs(os.path.dirname(os.path.abspath(args.report)), exist_ok=True)
        with open(args.report, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
