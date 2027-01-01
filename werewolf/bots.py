"""AI player seats: safe player view -> prompt -> brain -> validated table ops.

An AI player only ever sees ``Game.player_view(player)`` (own role/properties,
channels it belongs to, visible messages, the phase clock).  Its reply is a
small JSON object ``{say, whisper, act, vote}`` which is applied through the
very same engine methods the judge uses, so membership, aliveness and
phase-deadline checks still hold.  This module is rule-agnostic: the role card
text inside the prompt is the only source of role semantics.

Brains:
  llm     call an OpenAI-compatible /chat/completions endpoint (werewolf.llm)
  prompt  do not call a model; hand system+user prompt back to the caller, who
          answers with ``apply_reply`` (the host AI role-plays the seat)
  replay  pop the next canned reply from the seat's queue (offline demo / tests)
"""

import json
import time
from concurrent.futures import ThreadPoolExecutor, wait
from string import Template

from . import llm
from .errors import GameError

MARGIN_S = 0.15  # reserved so a reply reaches the table before the deadline
MIN_BUDGET_S = 0.05
REPLY_KEYS = {"say", "whisper", "act", "vote", "pass", "reason", "thinking", "thought", "analysis"}
DEFAULT_INSTRUCTION = "请根据以上信息做出你此刻的决定，只输出 JSON。"

SYSTEM_TEMPLATE = Template(
    """你是狼人杀玩家「$name」，正在参加一局由 AI 法官主持的狼人杀。你不是法官：只能依据下面给你的信息做决定，不能查看别人的身份或属性。

# 你的性格与打法
$persona

# 规则包（自然语言规则，照此行动）
$rules

# 你的角色卡
$role_card

# 回复格式（只输出一个 JSON 对象，不要输出任何 JSON 以外的文字）
- "say"：发言。可以是字符串（使用默认频道 $default_channel），也可以是 {"channel": "频道名", "text": "内容"}，或它们的数组。你当前可发言的频道：$say_channels
- "whisper"：只对一名存活玩家说的悄悄话，如 {"to": "玩家名", "text": "内容"}（或其数组）。
- "act"：在当前打开的阶段提交行动，如 {"text": "查验阿明", "target": "阿明"}；没有目标就省略 target。
- "vote"：投票，如 {"target": "玩家名"}；弃票写 {"target": "弃票"}。
- 多个键可以同时出现。只有在你确实无话可说、当前阶段也无需行动时才回复 {}；轮到你还活着时，尽量给出至少一条 say / act / vote。
- 目标只能是存活玩家（除非你的角色卡另有说明）。你有严格的时间限制：必须在阶段截止前回复，超时或迟到的行动一律无效。
"""
)

USER_TEMPLATE = Template(
    """# 当前阶段
$phase

# 局势
存活玩家：$alive
已出局玩家：$dead
你是「$name」，身份：$role，状态：$status

# 你的属性（property）
$properties

# 你能看到的全部消息（按时间顺序）
$messages

# 现在请你决定
$instruction
"""
)


# --------------------------------------------------------------------- helpers
def _ms(started: float) -> int:
    return int(round((time.time() - started) * 1000))


def _seconds_left(phase) -> float:
    if phase is None:
        return float("inf")
    return max(0.0, float(phase["deadline"]) - time.time())


def _current_phase(game, phase_id=None):
    if phase_id is not None:
        return game._phase(phase_id)
    return game.latest_open_phase()


def _budget(timeout_s, phase) -> float:
    if timeout_s is not None:
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or timeout_s <= 0:
            raise GameError("BAD_VALUE", "timeout_s 必须是正数（秒）")
        budget = float(timeout_s)
    else:
        budget = float(llm.default_timeout())
    if phase is not None:
        budget = min(budget, max(MIN_BUDGET_S, _seconds_left(phase) - MARGIN_S))
    return budget


def _phase_line(phase) -> str:
    if phase is None:
        return "当前没有打开的阶段（不能 act / vote；是否可以发言看下面列出的可发言频道）。"
    expired = phase.get("expired") or _seconds_left(phase) <= 0
    status = "已截止 —— 不要行动，超时的回复无效" if expired else "进行中"
    line = f"{phase['name']}（phase_id={phase['phase_id']}，kind={phase['kind']}，{status}，剩余 {round(_seconds_left(phase), 1)} 秒）"
    if phase.get("note"):
        line += f"\n阶段说明：{phase['note']}"
    return line


def _messages_text(messages) -> str:
    if not messages:
        return "（暂无消息）"
    return "\n".join(f"[{m['channel']}] {m['speaker']}：{m['text']}" for m in messages)


# --------------------------------------------------------------------- prompts
def build_messages(packs, game, player: str, instruction: str = "", view=None) -> dict:
    """Build the (system, user) prompt pair an LLM needs to play this seat."""
    view = view or game.player_view(player)
    seat = game.seats.get(player) or {}
    you = view["you"]
    role = you["role"] or "（未分配）"
    rules = "（规则包不可读）"
    role_card = "（没有角色卡：请只按规则正文与常识行动）"
    try:
        rules = packs.get_pack(game.pack)["rules"].strip() or rules
    except GameError:
        pass
    if you["role"]:
        try:
            role_card = packs.get_role(game.pack, you["role"])["text"].strip()
        except GameError:
            role_card = f"规则包里没有「{you['role']}」的角色卡，请只按规则正文行动。"
    legal = view["legal"]
    persona = seat.get("persona") or "没有特别设定：按你的身份与当前局势理性行动。"
    system = SYSTEM_TEMPLATE.safe_substitute(
        name=player,
        persona=persona,
        rules=rules,
        role_card=role_card,
        default_channel=legal["default_say_channel"] or "（当前无可发言频道）",
        say_channels="、".join(legal["say_channels"]) or "（当前无可发言频道）",
    )
    user = USER_TEMPLATE.safe_substitute(
        phase=_phase_line(view["phase"]),
        alive="、".join(view["alive_players"]) or "（无）",
        dead="、".join(view["dead_players"]) or "（无）",
        name=player,
        role=role,
        status="存活" if you["alive"] else "已出局",
        properties=json.dumps(you["properties"], ensure_ascii=False),
        messages=_messages_text(view["messages"]),
        instruction=(instruction or "").strip() or DEFAULT_INSTRUCTION,
    )
    return {"system": system, "user": user, "view": view}


# --------------------------------------------------------------- reply parsing
def _extract_json(text: str):
    s = text.strip()
    if s.startswith("```"):
        nl = s.find("\n")
        if nl != -1:
            s = s[nl + 1 :]
        if s.rstrip().endswith("```"):
            s = s.rstrip()[:-3]
        s = s.strip()
    try:
        return json.loads(s)
    except ValueError:
        pass
    dec = json.JSONDecoder()
    for i, ch in enumerate(s):
        if ch == "{":
            try:
                obj, _ = dec.raw_decode(s[i:])
                return obj
            except ValueError:
                continue
    raise GameError("BAD_REPLY", "AI 玩家的回复不是合法 JSON", '期望形如 {"say": [{"channel": "public", "text": "..."}], "act": {"text": "...", "target": "..."}, "vote": {"target": "..."}}')


def normalize_reply(reply) -> dict:
    """Turn an LLM reply (dict or JSON string) into normalized op lists.

    Returns {"say": [...], "whisper": [...], "act": [...], "vote": [...], "invalid": [...]}.
    Malformed single items land in ``invalid`` instead of failing the whole reply.
    """
    if isinstance(reply, str):
        obj = _extract_json(reply)
    elif isinstance(reply, dict):
        obj = reply
    else:
        raise GameError("BAD_REPLY", "回复必须是 JSON 对象")
    if not isinstance(obj, dict):
        raise GameError("BAD_REPLY", "回复必须是 JSON 对象")
    out = {"say": [], "whisper": [], "act": [], "vote": [], "invalid": []}

    def as_items(value):
        if value is None:
            return []
        return value if isinstance(value, list) else [value]

    for item in as_items(obj.get("say")):
        if isinstance(item, str) and item.strip():
            out["say"].append({"channel": None, "text": item})
        elif isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip():
            ch = item.get("channel")
            out["say"].append({"channel": ch.strip() if isinstance(ch, str) and ch.strip() else None, "text": item["text"]})
        else:
            out["invalid"].append({"op": "say", "item": item, "reason": "say 需要文本字符串，或含 text 的对象"})
    for item in as_items(obj.get("whisper")):
        to = item.get("to") or item.get("target") or item.get("recipient") if isinstance(item, dict) else None
        if isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip() and isinstance(to, str) and to.strip():
            out["whisper"].append({"to": to.strip(), "text": item["text"]})
        else:
            out["invalid"].append({"op": "whisper", "item": item, "reason": 'whisper 需要 {"to": "玩家名", "text": "内容"}'})
    for item in as_items(obj.get("act")):
        if isinstance(item, str) and item.strip():
            out["act"].append({"text": item, "target": None})
        elif isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip():
            tgt = item.get("target")
            tgt = str(tgt).strip() if tgt is not None else ""
            out["act"].append({"text": item["text"], "target": tgt or None})
        elif isinstance(item, dict) and isinstance(item.get("target"), str) and item["target"].strip():
            out["act"].append({"text": f"行动目标：{item['target'].strip()}", "target": item["target"].strip()})
        else:
            out["invalid"].append({"op": "act", "item": item, "reason": 'act 需要 {"text": "动作说明", "target": "玩家名"}（target 可省略）'})
    vote_items = obj["vote"] if isinstance(obj.get("vote"), list) else ([obj["vote"]] if "vote" in obj else [])
    for item in vote_items:
        if item is None or item == "":
            out["vote"].append({"target": "弃票"})
        elif isinstance(item, str):
            out["vote"].append({"target": item.strip() or "弃票"})
        elif isinstance(item, dict) and "target" in item:
            t = item.get("target")
            out["vote"].append({"target": (str(t).strip() if t is not None else "") or "弃票"})
        else:
            out["invalid"].append({"op": "vote", "item": item, "reason": 'vote 需要 {"target": "玩家名"}，或直接写玩家名/弃票'})
    return out


# ----------------------------------------------------------------- reply apply
def apply_reply(game, player: str, reply, phase_id=None) -> dict:
    """Apply one reply on behalf of an AI player.

    If a phase is open (or phase_id is given) and it is already closed/expired,
    the WHOLE reply is discarded (LATE_REPLY) — nothing half lands on the table.
    """
    norm = normalize_reply(reply)
    view = game.player_view(player)  # validates the player name too
    gate = _current_phase(game, phase_id)
    reply_clean = {k: norm[k] for k in ("say", "whisper", "act", "vote")}
    if gate is not None and (gate["status"] != "open" or time.time() > gate["deadline"]):
        game.note("bot_reply_late", player=player, phase_id=gate["id"], ops=sum(len(v) for v in reply_clean.values()))
        return {
            "player": player,
            "late": True,
            "applied": [],
            "errors": [{"op": "reply", "code": "LATE_REPLY", "message": "回复到达时阶段已截止或已关闭，整条回复作废"}],
            "invalid": norm["invalid"],
            "reply": reply_clean,
        }
    applied, errors = [], []
    default_channel = view["legal"]["default_say_channel"]
    for item in norm["say"]:
        channel = item["channel"] or default_channel
        try:
            if not channel:
                raise GameError("NO_CHANNEL", "回复里没有指定 channel，且当前没有默认发言频道", "当前可发言频道：" + ("、".join(view["legal"]["say_channels"]) or "无"))
            res = game.say(channel, player, item["text"])
            applied.append({"op": "say", "channel": channel, "text": item["text"], "seq": res["seq"]})
        except GameError as e:
            errors.append({"op": "say", "channel": channel, "code": e.code, "message": e.message})
    for item in norm["whisper"]:
        try:
            res = game.whisper(player, item["to"], item["text"])
            applied.append({"op": "whisper", "to": item["to"], "channel": res["channel"]})
        except GameError as e:
            errors.append({"op": "whisper", "to": item["to"], "code": e.code, "message": e.message})
    for item in norm["act"]:
        try:
            res = game.act(player, item["text"], target=item["target"], phase_id=phase_id)
            applied.append({"op": "act", "text": item["text"], "target": item["target"], "phase_id": res["phase_id"]})
        except GameError as e:
            errors.append({"op": "act", "code": e.code, "message": e.message})
    for item in norm["vote"]:
        try:
            res = game.vote_cast(player, target=item["target"], phase_id=phase_id)
            applied.append({"op": "vote", "target": res["target"], "weight": res["weight"], "phase_id": res["phase_id"]})
        except GameError as e:
            errors.append({"op": "vote", "code": e.code, "message": e.message})
    for item in norm["invalid"]:
        errors.append({"op": item["op"], "code": "BAD_REPLY_ITEM", "message": item["reason"]})
    return {"player": player, "late": False, "applied": applied, "errors": errors, "invalid": norm["invalid"], "reply": reply_clean}


# ---------------------------------------------------------------------- brains
def _replay_pop(seat):
    replies = seat.get("replies") or []
    if not replies:
        return None, False
    return replies.pop(0), True


def _call_llm(seat, built, budget):
    return llm.chat_completion(
        [{"role": "system", "content": built["system"]}, {"role": "user", "content": built["user"]}],
        model=seat.get("model", ""),
        base_url=seat.get("base_url", ""),
        api_key_env=seat.get("api_key_env", ""),
        temperature=seat.get("temperature"),
        timeout=max(MIN_BUDGET_S, budget),
    )


def _status_from_apply(res: dict) -> str:
    if res["late"]:
        return "late"
    n_ops = len(res["applied"])
    n_err = len(res["errors"])
    if n_ops and not n_err:
        return "ok"
    if n_ops and n_err:
        return "partial"
    if not n_ops and not n_err:
        return "no_action"
    return "rejected"


def think(packs, game, player: str, instruction: str = "", timeout_s=None) -> dict:
    """Let one AI seat decide and apply its reply, within the phase deadline."""
    started = time.time()
    seat = game.seats.get(player)
    if seat is None:
        raise GameError("NO_SEAT", f"{player} 不是 AI 座位", "先用 ai_seat_set / ai_seat_set_many 把玩家配置成 AI 玩家")
    view = game.player_view(player)
    built = build_messages(packs, game, player, instruction, view=view)
    phase = view["phase"]
    brain = seat["brain"]
    base = {"player": player, "brain": brain}
    if brain == "prompt":
        return {
            **base,
            "status": "prompt",
            "needs_reply": True,
            "system": built["system"],
            "user": built["user"],
            "seconds_left": None if phase is None else round(_seconds_left(phase), 3),
            "applied": [],
            "errors": [],
        }
    if phase is not None and _seconds_left(phase) <= 0:
        game.note("bot_skipped", player=player, reason="PHASE_EXPIRED")
        return {**base, "status": "PHASE_EXPIRED", "applied": [], "errors": [], "elapsed_ms": 0, "seconds_left": 0}
    budget = _budget(timeout_s, phase)
    if brain == "llm":
        try:
            reply_obj = _call_llm(seat, built, budget)["content"]
        except llm.LLMError as e:
            status = "TIMEOUT" if e.code == "LLM_TIMEOUT" else "LLM_ERROR"
            game.note("bot_failed", player=player, code=e.code, message=e.message, elapsed_ms=_ms(started))
            return {**base, "status": status, "error": e.to_dict(), "applied": [], "errors": [], "elapsed_ms": _ms(started), "seconds_left": None if phase is None else round(_seconds_left(phase), 3)}
    else:  # replay
        reply_obj, ok = _replay_pop(seat)
        if not ok:
            return {**base, "status": "NO_MORE_REPLIES", "applied": [], "errors": [], "elapsed_ms": _ms(started)}
    # the model answered, but too late: discard as a whole
    if phase is not None and _seconds_left(phase) <= 0:
        game.note("bot_timeout", player=player, elapsed_ms=_ms(started))
        return {
            **base,
            "status": "TIMEOUT",
            "reply": reply_obj,
            "applied": [],
            "errors": [{"op": "reply", "code": "LATE_REPLY", "message": "回复到达时阶段已截止，整条回复作废"}],
            "elapsed_ms": _ms(started),
            "seconds_left": 0,
        }
    try:
        res = apply_reply(game, player, reply_obj, phase_id=phase["phase_id"] if phase else None)
    except GameError as e:
        game.note("bot_bad_reply", player=player, code=e.code, elapsed_ms=_ms(started))
        return {
            **base,
            "status": "BAD_REPLY",
            "reply": reply_obj if isinstance(reply_obj, dict) else str(reply_obj),
            "error": e.to_dict(),
            "applied": [],
            "errors": [{"op": "reply", "code": e.code, "message": e.message}],
            "elapsed_ms": _ms(started),
        }
    seat["decisions"] = int(seat.get("decisions", 0)) + 1
    status = _status_from_apply(res)
    game.note("bot_replied", player=player, brain=brain, status=status, applied=len(res["applied"]), errors=len(res["errors"]), elapsed_ms=_ms(started))
    return {
        **base,
        "status": status,
        "reply": res["reply"],
        "applied": res["applied"],
        "errors": res["errors"],
        "late": res["late"],
        "elapsed_ms": _ms(started),
        "seconds_left": None if phase is None else round(_seconds_left(phase), 3),
    }


def prompt_only(packs, game, player: str, instruction: str = "") -> dict:
    """Return the ready-to-send prompt for a seat without calling any model."""
    game._player(player)
    built = build_messages(packs, game, player, instruction)
    phase = built["view"]["phase"]
    return {
        "player": player,
        "system": built["system"],
        "user": built["user"],
        "view": built["view"],
        "seconds_left": None if phase is None else round(_seconds_left(phase), 3),
    }


def run_phase(packs, game, phase_id=None, players=None, instruction: str = "", timeout_s=None) -> dict:
    """Drive every AI seat of an open phase concurrently, then apply replies in order.

    Model calls run in parallel threads (each bounded by the remaining phase
    time); the resulting ops are applied sequentially on the calling thread, and
    any reply that arrives after the deadline is discarded as a whole.
    """
    started = time.time()
    phase = _current_phase(game, phase_id)
    if phase is None:
        raise GameError("NO_OPEN_PHASE", "当前没有打开的阶段", "先 phase_open，再 bot_run_phase")
    if phase["status"] != "open":
        raise GameError("PHASE_CLOSED", f"阶段 {phase['id']} 已关闭，不能再行动")
    if players is None:
        targets = [n for n in game.seats if n in game.players]
    else:
        targets = list(dict.fromkeys(players))
        for n in targets:
            game._player(n)
    remaining = _seconds_left(phase)
    if remaining <= 0:
        results = {n: {"player": n, "status": "PHASE_EXPIRED", "applied": [], "errors": []} for n in targets}
        return {"phase_id": phase["id"], "deadline": phase["deadline"], "late": True, "elapsed_ms": 0, "results": results, "summary": {"ran": 0, "expired": len(targets)}}
    budget = _budget(timeout_s, phase)
    results, jobs = {}, {}
    for name in targets:
        seat = game.seats.get(name)
        if seat is None:
            results[name] = {"player": name, "status": "NOT_AI", "applied": [], "errors": []}
            continue
        if seat["brain"] == "prompt":
            built = build_messages(packs, game, name, instruction)
            results[name] = {"player": name, "brain": "prompt", "status": "prompt", "needs_reply": True, "system": built["system"], "user": built["user"], "applied": [], "errors": []}
            continue
        jobs[name] = build_messages(packs, game, name, instruction)

    raw = {}
    if jobs:
        def _decide(name, built):
            seat = game.seats[name]
            if seat["brain"] == "llm":
                try:
                    return {"ok": True, "reply": _call_llm(seat, built, budget)["content"]}
                except llm.LLMError as e:
                    return {"ok": False, "status": "TIMEOUT" if e.code == "LLM_TIMEOUT" else "LLM_ERROR", "error": e.to_dict()}
            reply, ok = _replay_pop(seat)
            if not ok:
                return {"ok": False, "status": "NO_MORE_REPLIES"}
            return {"ok": True, "reply": reply}

        pool = ThreadPoolExecutor(max_workers=min(8, len(jobs)))
        try:
            futures = {pool.submit(_decide, n, b): n for n, b in jobs.items()}
            wait(futures, timeout=budget + 0.3)
            for fut, name in futures.items():
                if not fut.done():
                    raw[name] = {"ok": False, "status": "TIMEOUT", "error": {"code": "LLM_TIMEOUT", "message": "模型在时间预算内没有返回"}}
                    continue
                try:
                    raw[name] = fut.result()
                except Exception as e:  # noqa: BLE001 - isolate one bot's failure from the rest
                    raw[name] = {"ok": False, "status": "LLM_ERROR", "error": {"code": "BOT_INTERNAL", "message": f"{type(e).__name__}: {e}"}}
        finally:
            pool.shutdown(wait=False)

    for name in targets:
        if name in results:  # NOT_AI or prompt brain
            continue
        seat = game.seats[name]
        outcome = raw.get(name, {"ok": False, "status": "LLM_ERROR", "error": {"code": "BOT_INTERNAL", "message": "没有拿到决策结果"}})
        if not outcome["ok"]:
            game.note("bot_failed", player=name, code=outcome["status"], elapsed_ms=_ms(started))
            results[name] = {"player": name, "brain": seat["brain"], "status": outcome["status"], "error": outcome.get("error"), "applied": [], "errors": []}
            continue
        reply = outcome["reply"]
        if _seconds_left(phase) <= 0:
            game.note("bot_timeout", player=name, elapsed_ms=_ms(started))
            results[name] = {
                "player": name,
                "brain": seat["brain"],
                "status": "TIMEOUT",
                "reply": reply if isinstance(reply, dict) else str(reply),
                "applied": [],
                "errors": [{"op": "reply", "code": "LATE_REPLY", "message": "回复到达时阶段已截止，整条回复作废"}],
            }
            continue
        try:
            res = apply_reply(game, name, reply, phase_id=phase["id"])
        except GameError as e:
            game.note("bot_bad_reply", player=name, code=e.code)
            results[name] = {"player": name, "brain": seat["brain"], "status": "BAD_REPLY", "error": e.to_dict(), "applied": [], "errors": [{"op": "reply", "code": e.code, "message": e.message}]}
            continue
        seat["decisions"] = int(seat.get("decisions", 0)) + 1
        status = _status_from_apply(res)
        game.note("bot_replied", player=name, brain=seat["brain"], status=status, applied=len(res["applied"]), errors=len(res["errors"]))
        results[name] = {"player": name, "brain": seat["brain"], "status": status, "reply": res["reply"], "applied": res["applied"], "errors": res["errors"]}

    failed = [n for n, r in results.items() if r["status"] not in ("ok", "no_action", "prompt")]
    summary = {
        "ran": len(jobs),
        "ok": sum(1 for r in results.values() if r["status"] in ("ok", "no_action")),
        "failed": len(failed),
        "failed_players": failed,
        "prompt_players": [n for n, r in results.items() if r["status"] == "prompt"],
    }
    return {
        "phase_id": phase["id"],
        "deadline": phase["deadline"],
        "seconds_left": round(_seconds_left(phase), 3),
        "elapsed_ms": _ms(started),
        "budget_s": round(budget, 3),
        "results": results,
        "summary": summary,
    }
