#!/usr/bin/env python3
"""Mixed table test against a real Ollama model: 1 human console seat + 4 AI players, autonomous mode.

The human seat (``--me 老王``) is driven by a *simulated keyboard*: whenever the judge calls
``ask_user(老王, ...)`` the host prints ``❓ [法官问你] ...`` and blocks on the console reader; this
script types an answer line into that same reader, just like a person at the keyboard would.
Everything else (opening phases, running the AI players, settling kills and votes, checking the win
condition) is left to the AI judge with neutral system events only.

Usage:
  python3 demo/ollama_human_seat.py --model qwen2.5:3b --base-url http://127.0.0.1:11434/v1 \
      --tools mini --num-ctx 8192 --timeout 300 --max-events 16 --report docs/ollama_human_seat_report.md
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
from werewolf.server import Context  # noqa: E402

HUMAN = "老王"
AI_SEATS = {
    "阿明": "沉稳，话不多",
    "小红": "细心，喜欢推理",
    "小刚": "激进，爱带节奏",
    "小芳": "谨慎，随大流",
}
PLAYERS = [HUMAN] + list(AI_SEATS)
DEAL = "发牌 狼人*2 预言家*1 女巫*1 村民*1"


def answer_for(prompt, g, ask_index):
    """What the simulated human types. Only looks at their own role and the table's public state."""
    alive = [n for n, p in g.players.items() if p["alive"] and n != HUMAN]
    if not alive:
        return "没有意见"
    target = alive[ask_index % len(alive)]
    if "救" in prompt:
        return "救"
    if "毒" in prompt:
        return "毒" + target
    if "发言" in prompt:
        return f"我怀疑{target}，我投他。"
    if "弃" in prompt:
        return "弃票"
    if "投票" in prompt or "投给" in prompt:
        return target
    if "刀" in prompt or "杀" in prompt:
        return "刀" + target
    if "查验" in prompt or "查" in prompt:
        return "查验" + target
    return target


def main(argv=None):
    ap = argparse.ArgumentParser(description="Human seat + AI players mixed-table test for the werewolf-ai console host")
    ap.add_argument("--base-url", default="http://127.0.0.1:11434/v1")
    ap.add_argument("--model", default="qwen2.5:3b")
    ap.add_argument("--tools", default="mini")
    ap.add_argument("--prompt", default="autopilot")
    ap.add_argument("--num-ctx", type=int, default=8192)
    ap.add_argument("--timeout", type=float, default=300)
    ap.add_argument("--max-events", type=int, default=16)
    ap.add_argument("--stall-limit", type=int, default=2)
    ap.add_argument("--max-history", type=int, default=12)
    ap.add_argument("--max-tool-chars", type=int, default=1800)
    ap.add_argument("--max-steps", type=int, default=10)
    ap.add_argument("--report", default="")
    args = ap.parse_args(argv)

    os.environ["WEREWOLF_LLM_BASE_URL"] = args.base_url
    os.environ["WEREWOLF_LLM_MODEL"] = args.model
    os.environ["WEREWOLF_LLM_TIMEOUT"] = str(args.timeout)
    os.environ.pop("WEREWOLF_LLM_API_KEY", None)
    os.environ.setdefault("WEREWOLF_LLM_TEMPERATURE", "0.2")
    os.environ.setdefault("WEREWOLF_LLM_MAX_TOKENS", "600")

    saves_dir = tempfile.mkdtemp(prefix="werewolf_human_seat_")
    ctx = Context(os.path.join(ROOT, "packs"), saves_dir)

    log_lines = []
    printed = []
    human_qa = []  # {"prompt": ..., "answer": ...} every time the judge asked the human
    started_at = time.time()

    reader = LineReader(manual=True)  # the "keyboard": only lines injected below

    def out(text):
        for line in str(text).splitlines() or [""]:
            printed.append(line)
            log_lines.append("    " + line)
            print("    " + line, flush=True)
            # simulated human: when the judge asks us something, type an answer into the keyboard
            if line.startswith("❓ [法官问你]"):
                prompt = line.split("]", 1)[1].strip()
                g = host.default_game()
                ans = answer_for(prompt, g, len(human_qa))
                human_qa.append({"prompt": prompt, "answer": ans})
                log_lines.append(f"    ⌨️ [模拟真人输入] {ans}")
                print(f"     ⌨️ [模拟真人输入] {ans}", flush=True)
                reader.put(ans)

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
        me=HUMAN,
        out=out,
        line_reader=reader,
        tool_specs=select_tools(args.tools),
        max_tool_steps=args.max_steps,
        max_tool_result_chars=args.max_tool_chars,
        max_history=args.max_history,
        system_prompt=pick_system_prompt(args.tools, args.prompt),
    )

    tool_calls = []
    orig_exec = host.exec_tool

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

    host.exec_tool = traced_exec

    def say(line, echo_to=None):
        if echo_to is not None:
            echo_to.append(f"你> {line}")
        print(f"\n你> {line}", flush=True)
        reply = host.submit(line)
        if reply and reply != "__QUIT__":
            out(reply)
        return reply

    print(f"werewolf-ai {__version__}  human({HUMAN}) + {len(AI_SEATS)} AI seats — model={args.model} tools={args.tools}", flush=True)

    # ------------------------------------------------------------------ setup
    setup_lines = [f"创建游戏 玩家：{'、'.join(PLAYERS)}"] + [f"加一个AI玩家 {n} 性格：{p}" for n, p in AI_SEATS.items()] + [DEAL, "开始游戏"]
    for line in setup_lines:
        say(line, echo_to=log_lines)
    g = host.default_game()
    setup_ok = g is not None and g.state == "running" and len(g.seats) == len(AI_SEATS) and HUMAN not in g.seats
    print(f"setup: state={g.state if g else None} ai_seats={sorted(g.seats) if g else []} human={HUMAN}", flush=True)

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

    # ------------------------------------------------- human seat bookkeeping
    asks_to_human = [a for a in (g.asks if g else []) if a.get("user") == HUMAN]
    answered = [a for a in asks_to_human if a.get("status") == "answered"]
    human_actions = []
    human_votes = []
    if g:
        for ph in g.phases:
            for a in ph.get("actions") or []:
                if a.get("actor") == HUMAN:
                    human_actions.append({"phase": ph["name"], "action": a.get("text"), "target": a.get("target")})
            v = (ph.get("votes") or {}).get(HUMAN)
            if v is not None:
                human_votes.append({"phase": ph["name"], "target": v.get("target") if isinstance(v, dict) else str(v)})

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
    players = [{"name": n, "role": p["role"], "alive": p["alive"], "seat": "人类" if n == HUMAN else "AI"} for n, p in g.players.items()] if g else []

    print("\n—— 混合对局结束 ——", flush=True)
    print(
        f"stopped={result['stopped']} state={result['state']} winner={result['winner']} events={len(result['events'])} "
        f"asks_to_human={len(asks_to_human)} (answered={len(answered)}) human_actions={len(human_actions)} human_votes={len(human_votes)} elapsed={elapsed}s",
        flush=True,
    )

    if args.report:
        md = [
            "# Ollama 混合对局实测报告（1 位真人席位 + 4 个 AI 玩家，--autopilot 自主模式）",
            "",
            f"- 版本：{__version__}",
            f"- 模型：`{args.model}` @ {args.base_url}",
            f"- 真人席位：`{HUMAN}`（`--me {HUMAN}`，不在 AI 席位里）；AI 玩家：{'、'.join(AI_SEATS)}",
            f"- 参数：tools={args.tools}, prompt={args.prompt}, num_ctx={args.num_ctx}, timeout={args.timeout}s, max_events={args.max_events}, stall_limit={args.stall_limit}, max_history={args.max_history}",
            "- 真人输入方式：脚本模拟敲键盘——法官调用 `ask_user` 问真人时，宿主打印 `❓ [法官问你] …` 并阻塞在控制台读入；脚本按问题类型（刀/查验/救/毒/投票/发言）向同一个读入队列注入一行回答，等同于控制台输入。",
            "- 驱动方式：开局只跑快指令，之后只给 AI 法官发中性系统事件，**不提示下一步**。",
            "",
            "## 结论",
            "",
            f"- 自主模式停止原因：**{result['stopped']}**（ended / stalled / max_events）",
            f"- 对局状态：**{result['state']}**" + (f"，获胜方：**{result['winner']}**" if result["winner"] else ""),
            f"- 真人是否被法官问到：**{'是' if asks_to_human else '否'}**（共 {len(asks_to_human)} 次，已回答 {len(answered)} 次）",
            f"- 真人经 `user_reply` 落地的行动：{len(human_actions)} 条；投票：{len(human_votes)} 张" + (f"（{json.dumps(human_actions + human_votes, ensure_ascii=False)}）" if (human_actions or human_votes) else ""),
            f"- 系统事件数：{len(result['events'])}；模型调用 {len(chat_calls)} 次（共 {sum(c['seconds'] for c in chat_calls)} 秒）；工具调用 {len(tool_calls)} 次（失败 {sum(1 for t in tool_calls if not t['ok'])} 次）",
            f"- 总耗时：{elapsed} 秒",
            f"- 开局：真人席位未混入 AI 席位 = {setup_ok}",
            f"- 控制台输出泄露审计（旁观者最严口径）：{'全部通过' if not unsafe else f'{len(unsafe)} 条不合格：' + json.dumps(unsafe[:3], ensure_ascii=False)}",
            "",
            "## 真人席位问答记录（模拟键盘）",
            "",
            "| # | 法官提问 | 真人输入 |",
            "| --- | --- | --- |",
            *([f"| {i} | {q['prompt']} | {q['answer']} |" for i, q in enumerate(human_qa, 1)] or ["| — | （法官本局没有用 `ask_user` 问真人） | — |"]),
            "",
            "## 对局状态（最终）",
            "",
            "| 玩家 | 席位 | 身份 | 存活 |",
            "| --- | --- | --- | --- |",
            *[f"| {p['name']} | {p['seat']} | {p['role']} | {'存活' if p['alive'] else '出局'} |" for p in players],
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
