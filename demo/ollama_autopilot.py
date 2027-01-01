#!/usr/bin/env python3
"""Autonomous full-game test against a real Ollama model.

The console only runs the setup fast commands (create game / add AI players /
deal / start) and then feeds *neutral system events* to the AI judge
("no open phase", "phase deadline reached").  Nobody tells the judge what to do
next: it has to open phases, run the AI players, settle kills and votes, check
the win condition and call ``game_end`` on its own.

Usage:
  python3 demo/ollama_autopilot.py --model qwen2.5:3b --base-url http://127.0.0.1:11434/v1 \
      --tools mini --num-ctx 8192 --timeout 300 --max-events 24 --report docs/ollama_full_game_report.md
"""

import argparse
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from werewolf import __version__, guard  # noqa: E402
from werewolf.host import Host, LineReader, llm_chat, pick_system_prompt, select_tools  # noqa: E402
from werewolf.server import Context, call_tool  # noqa: E402

PLAYERS = ["阿明", "小红", "小刚", "小芳", "小美"]
SEATS = {
    "阿明": "沉稳，话不多",
    "小红": "细心，喜欢推理",
    "小刚": "激进，爱带节奏",
    "小芳": "谨慎，随大流",
    "小美": "古灵精怪",
}
DEAL = "发牌 狼人*2 预言家*1 女巫*1 村民*1"


def main(argv=None):
    ap = argparse.ArgumentParser(description="Autonomous full-game test for the werewolf-ai console host")
    ap.add_argument("--base-url", default="http://127.0.0.1:11434/v1")
    ap.add_argument("--model", default="qwen2.5:3b")
    ap.add_argument("--tools", default="mini")
    ap.add_argument("--prompt", default="autopilot")
    ap.add_argument("--num-ctx", type=int, default=8192)
    ap.add_argument("--timeout", type=float, default=300)
    ap.add_argument("--max-events", type=int, default=24)
    ap.add_argument("--stall-limit", type=int, default=3)
    ap.add_argument("--max-history", type=int, default=12)
    ap.add_argument("--max-tool-chars", type=int, default=1800)
    ap.add_argument("--max-steps", type=int, default=10)
    ap.add_argument("--report", default="")
    args = ap.parse_args(argv)

    # AI players (brain="llm") resolve their endpoint from the environment, not from the chat_fn below,
    # so the console's --base-url/--model/--timeout must be exported just like `python -m werewolf host` does.
    os.environ["WEREWOLF_LLM_BASE_URL"] = args.base_url
    os.environ["WEREWOLF_LLM_MODEL"] = args.model
    os.environ["WEREWOLF_LLM_TIMEOUT"] = str(args.timeout)
    os.environ.pop("WEREWOLF_LLM_API_KEY", None)  # local Ollama needs no key
    os.environ.setdefault("WEREWOLF_LLM_TEMPERATURE", "0.2")  # small local models drift at the Ollama default 0.8
    os.environ.setdefault("WEREWOLF_LLM_MAX_TOKENS", "600")

    saves_dir = tempfile.mkdtemp(prefix="werewolf_autopilot_")
    ctx = Context(os.path.join(ROOT, "packs"), saves_dir)

    log_lines = []
    printed = []
    started_at = time.time()

    def out(text):
        for line in str(text).splitlines() or [""]:
            printed.append(line)
            log_lines.append("    " + line)
            print("    " + line, flush=True)

    base_chat = llm_chat(base_url=args.base_url, model=args.model, timeout=args.timeout, extra_body={"options": {"num_ctx": args.num_ctx}})
    chat_calls = []

    def chat(messages, tools):
        t0 = time.time()
        res = base_chat(messages, tools)
        chat_calls.append(
            {
                "seconds": round(time.time() - t0, 1),
                "tools": [c["name"] for c in res.get("tool_calls") or []],
                "content": (res.get("content") or "")[:200],
            }
        )
        return res

    host = Host(
        ctx,
        chat_fn=chat,
        me="",
        out=out,
        line_reader=LineReader(manual=True),
        tool_specs=select_tools(args.tools),
        max_tool_steps=args.max_steps,
        max_tool_result_chars=args.max_tool_chars,
        max_history=args.max_history,
        system_prompt=pick_system_prompt(args.tools, args.prompt),
    )

    tool_calls = []

    def traced_exec(name, arguments):
        t0 = time.time()
        result, display = orig_exec(name, arguments)
        ok = not (isinstance(result, dict) and result.get("error"))
        rec = {
            "name": name,
            "arguments": arguments,
            "ok": ok,
            "error": (result.get("error") if not ok else None),
            "seconds": round(time.time() - t0, 1),
        }
        tool_calls.append(rec)
        if not ok:
            print(f"      ⚠️ {name} -> {rec['error']}", flush=True)
        return result, display

    orig_exec = host.exec_tool
    host.exec_tool = traced_exec

    def say(line, echo_to=None):
        if echo_to is not None:
            echo_to.append(f"你> {line}")
        print(f"\n你> {line}", flush=True)
        reply = host.submit(line)
        if reply and reply != "__QUIT__":
            out(reply)
        return reply

    print(f"werewolf-ai {__version__}  autonomous full game — model={args.model} tools={args.tools}", flush=True)

    # ------------------------------------------------------------------ setup
    for line in ["创建游戏 玩家：" + "、".join(PLAYERS)] + [f"加一个AI玩家 {n} 性格：{p}" for n, p in SEATS.items()] + [DEAL, "开始游戏"]:
        say(line, echo_to=log_lines)
    g = host.default_game()
    setup_ok = g is not None and g.state == "running" and len(g.seats) == len(PLAYERS)
    print(f"setup: state={g.state if g else None} seats={sorted(g.seats) if g else []} roles={ {n: p['role'] for n, p in g.players.items()} if g else {} }", flush=True)

    # -------------------------------------------------------------- autopilot
    def on_event(ev):
        log_lines.append(f"\n⚙️ {ev}")
        print(f"\n⚙️ {ev}", flush=True)

    result = host.autopilot(max_events=args.max_events, stall_limit=args.stall_limit, on_event=on_event)
    elapsed = round(time.time() - started_at, 1)

    g = host.default_game()
    ended = g is not None and g.state == "ended"

    # ------------------------------------------------------------ leak audit
    unsafe = []
    for block in printed:
        verdict = guard.audit(block, g, audience=None)
        if not verdict["safe"]:
            unsafe.append({"line": block[:160], "leaks": verdict["leaks"]})

    # ----------------------------------------------------------------- report
    phases = []
    if g is not None:
        for ph in g.phases:
            phases.append(
                {
                    "id": ph["id"],
                    "name": ph["name"],
                    "kind": ph["kind"],
                    "status": ph["status"],
                    "actions": len(ph.get("actions") or []),
                    "votes": len(ph.get("votes") or {}),
                    "actors": sorted({a["actor"] for a in (ph.get("actions") or [])}),
                    "ballot": sorted(set((v.get("target") if isinstance(v, dict) else str(v)) for v in (ph.get("votes") or {}).values())),
                }
            )
    players = [{"name": n, "role": p["role"], "alive": p["alive"]} for n, p in g.players.items()] if g else []

    print("\n—— 自主对局结束 ——", flush=True)
    print(f"stopped={result['stopped']} state={result['state']} winner={result['winner']} events={len(result['events'])} elapsed={elapsed}s", flush=True)

    if args.report:
        md = [
            "# Ollama 自主整局实测报告（--autopilot）",
            "",
            f"- 版本：{__version__}",
            f"- 模型：`{args.model}` @ {args.base_url}",
            f"- 参数：tools={args.tools}, prompt={args.prompt}, num_ctx={args.num_ctx}, timeout={args.timeout}s, max_events={args.max_events}, stall_limit={args.stall_limit}, max_history={args.max_history}",
            "- 温度：`WEREWOLF_LLM_TEMPERATURE=0.2`，`WEREWOLF_LLM_MAX_TOKENS=600`",
            "- 驱动方式：宿主只执行开局快指令（建局 / 加 AI 玩家 / 发牌 / 开始游戏），之后只向 AI 法官发送**中性系统事件**（“当前没有打开的阶段 / 阶段已到时限”），**没有任何逐步提示**；法官由 `AUTO_JUDGE_PROMPT` 自行推进。",
            "",
            "## 结论",
            "",
            f"- 自主模式停止原因：**{result['stopped']}**（ended=走到 `game_end`；stalled=连续 {args.stall_limit} 次系统事件没有进展；max_events=事件用完）",
            f"- 对局状态：**{result['state']}**" + (f"，获胜方：**{result['winner']}**" if result["winner"] else ""),
            f"- 系统事件数：{len(result['events'])}；模型调用 {len(chat_calls)} 次（共 {sum(c['seconds'] for c in chat_calls)} 秒）；工具调用 {len(tool_calls)} 次（失败 {sum(1 for t in tool_calls if not t['ok'])} 次）",
            f"- 总耗时：{elapsed} 秒（含模型加载 / 预热）",
            f"- 开局 5 名 AI 玩家是否都就座：{setup_ok}",
            f"- 控制台输出泄露审计（旁观者最严口径）：{'全部通过' if not unsafe else f'{len(unsafe)} 条不合格：' + json.dumps(unsafe[:3], ensure_ascii=False)}",
            "",
            "## 对局状态（最终）",
            "",
            "| 玩家 | 身份 | 存活 |",
            "| --- | --- | --- |",
            *[f"| {p['name']} | {p['role']} | {'存活' if p['alive'] else '出局'} |" for p in players],
            "",
            "| 阶段 | 类型 | 状态 | 动作数 | 投票数 | 行动者 | 投票目标 |",
            "| --- | --- | --- | --- | --- | --- | --- |",
            *[f"| {p['id']} {p['name']} | {p['kind']} | {p['status']} | {p['actions']} | {p['votes']} | {'、'.join(p['actors']) or '—'} | {'、'.join(p['ballot']) or '—'} |" for p in phases],
            "",
            "## 系统事件时间线",
            "",
        ]
        for i, ev in enumerate(result["events"], 1):
            md.append(f"{i}. `{ev['event']}` → {'有进展' if ev['progress'] else '无进展'}")
            if ev.get("reply"):
                md.append(f"   - 法官回复：{ev['reply']}")
        md += ["", "## 模型调用统计", ""]
        md += [f"- #{i} {c['seconds']}s tools={c['tools']}" for i, c in enumerate(chat_calls, 1)]
        md += ["", "## 工具调用明细", ""]
        md += [f"- {t['name']}({json.dumps(t['arguments'], ensure_ascii=False)[:160]}) → {'OK' if t['ok'] else 'ERROR ' + str(t['error'])}  [{t['seconds']}s]" for t in tool_calls]
        md += ["", "## 原始记录", "", "```text", *log_lines, "```", ""]
        os.makedirs(os.path.dirname(os.path.abspath(args.report)), exist_ok=True)
        with open(args.report, "w", encoding="utf-8") as f:
            f.write("\n".join(md))

    return 0 if (ended and setup_ok and not unsafe) else 1


if __name__ == "__main__":
    sys.exit(main())
