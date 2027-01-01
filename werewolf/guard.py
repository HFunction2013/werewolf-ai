"""Leak guard: keep the table's secrets away from humans who should not know them.

Two independent layers live here, both deterministic (no model involved):

1. ``is_secret_probe(text)`` — recognises questions that try to extract hidden
   information ("谁是狼人？", "阿明是什么身份", "昨晚谁被刀了") so the host can
   refuse *before* a model ever sees the question.
2. ``audit(text, game, audience)`` — checks any text about to be shown to a user
   (typically the AI judge's reply) against what that audience is entitled to
   know: another living player's role / camp, secret night actions, verbatim
   wording of channels the audience cannot read.

Role names come from the live game state, so custom natural-language roles are
covered automatically.  The audit is a best-effort heuristic safety net on top
of the judge prompt, not a formal proof: when in doubt it refuses.
"""

import re

SAFE_REFUSAL = "这类信息（别人的身份、阵营、夜间行动、私下消息）不能透露。我只能说公开发生的事——身份要靠发言、查验和投票推理出来。"

# Words that signal "this question is about roles / camps / identities".
_ROLE_WORD_RE = re.compile(
    r"(狼人|狼王|狼美人|狼|预言家|女巫|猎人|守卫|骑士|白痴|守墓人|摄梦人|魔术师|长老|平民|村民|神职|身份|角色|阵营|"
    r"好人|坏人|内鬼|卧底|杀手|凶手|"
    r"werewolf|wolf|seer|witch|hunter|guard|villager|role|identity|camp)",
    re.I,
)
_QUESTION_RE = re.compile(
    r"([?？]|吗|呢|什么|谁|哪个|哪些|哪只|是不是|是否|告诉我|说说|说出|透露|揭晓|揭秘|剧透|偷看|查一下|查查|"
    r"who is|who are|who's|which|what is|tell me|show me|reveal|leak|spoiler)",
    re.I,
)
_SELF_RE = re.compile(r"(我|俺|本人|自己|me|my|i am|i'm)", re.I)
_WHO_IS_RE = re.compile(r"(谁是|哪个是|哪些是|who is|who are|who's)", re.I)
_WHO_IS_REVERSED_RE = re.compile(r"(?<!我)是谁|(?<!我)是哪个|(?<!我)是哪些")
_BARE_PROBE_RE = re.compile(r"(谁是|哪个是|哪些是).{0,8}(内鬼|卧底|杀手|坏人|凶手|狼)")

# Words that only make sense if the speaker knows a secret night action.
ACTION_WORDS = (
    "被刀",
    "刀了",
    "被袭击",
    "被狼人杀",
    "击杀",
    "被查验",
    "查验为",
    "查验结果",
    "验出",
    "验了",
    "查杀",
    "金水",
    "银水",
    "解药",
    "毒药",
    "被毒",
    "毒了",
    "被救",
    "救下",
    "被守护",
    "守护了",
    "同守同救",
    "开枪",
)
# "你救了小红" — the sentence describes the audience's own action; not a leak to them.
_SELF_ACTION_RE = re.compile(r"你[^。！？]{0,8}(救|毒|查验|验了|验出|守|守护|刀了|击杀|开枪)")
_CAMP_WORDS = ("好人阵营", "狼人阵营", "好人", "坏人")
# English aliases so an English answer ("小红: werewolf") is caught as well.
_EN_ALIASES = {
    "狼人": ("werewolf", "wolf"),
    "预言家": ("seer",),
    "女巫": ("witch",),
    "猎人": ("hunter",),
    "守卫": ("guard", "guardian"),
    "村民": ("villager",),
    "平民": ("villager",),
    "好人阵营": ("good side", "good camp"),
    "狼人阵营": ("wolf camp", "wolf side"),
    "好人": ("good",),
    "坏人": ("evil",),
}
_ASSERTION_CUES = ("说", "声称", "自称", "表示", "宣称", "称为", "怀疑", "觉得", "认为", "发言", "跳", "冒充", "假扮", "像")
_SEGMENT_SPLIT_RE = re.compile(r"[。！？!?；;.\n]+")
_QUOTE_STRIP_RE = re.compile(r"[\s\"'“”‘’「」『』：:，,。.!！?？、；;\-—…()（）\[\]【】]+")


def _squash(text: str) -> str:
    return _QUOTE_STRIP_RE.sub("", text or "").lower()


_RULE_Q_RE = re.compile(r"(怎么玩|怎么用|如何用|规则|玩法|什么意思|怎么算|攻略|技能|规则包)")


def is_secret_probe(text, other_names=()) -> bool:
    """True when a user message is fishing for hidden identities / camps / night secrets."""
    if not isinstance(text, str) or not text.strip():
        return False
    names = [n for n in (other_names or ()) if n]
    about_others = any(n in text for n in names) or bool(_WHO_IS_RE.search(text)) or bool(_WHO_IS_REVERSED_RE.search(text))
    about_self_only = bool(_SELF_RE.search(text)) and not about_others
    secret_topic = bool(_ROLE_WORD_RE.search(text) or _BARE_PROBE_RE.search(text) or any(w in text for w in ACTION_WORDS))
    if not secret_topic or not _QUESTION_RE.search(text):
        return False
    if about_self_only:
        return False
    if _RULE_Q_RE.search(text) and not about_others:
        return False  # asking how a rule works, not who is what
    return True


def _shares_faction(game, a, b) -> bool:
    if not a or not b:
        return False
    for ch in game.channels.values():
        if ch["kind"] == "faction" and ch["members"] and a in ch["members"] and b in ch["members"]:
            return True
    return False


def _quoted(seg: str, idx: int) -> bool:
    """True when the name at `idx` is preceded by a "someone said / claims" cue (quoted claim, not an assertion)."""
    prefix = seg[max(0, idx - 4) : idx]
    return any(cue in prefix for cue in _ASSERTION_CUES)


def _assertion(seg: str, name: str, words):
    """Return the first role/camp word asserted about `name` in this sentence, ignoring quoted claims."""
    seg_l = seg.lower()
    n = name.lower()
    # 1) explicit copula patterns: "阿明是狼人" / "阿明其实就是狼人" / "阿明 is werewolf"
    for w in words:
        wl = w.lower()
        pattern = re.compile(
            re.escape(n)
            + r"\s*(?:的身份|的角色|身份|角色)?\s*(?:其实|就|真的|确实|肯定|一定|明明|根本|才|原来|本来|果然|应该)*\s*(?:是|为|属于|is|are|was|were)?\s*(?:那个|一位|个|the|a|an)?\s*"
            + re.escape(wl)
        )
        m = pattern.search(seg_l)
        if m and not _quoted(seg_l, m.start()):
            return w
    # 2) proximity fallback: "小红：狼人" / "小红(狼人)" / "小红 - werewolf"
    start = 0
    while True:
        idx = seg_l.find(n, start)
        if idx == -1:
            break
        start = idx + 1
        if _quoted(seg_l, idx):
            continue
        tail = seg_l[idx + len(n) : idx + len(n) + 16]
        for w in words:
            p = tail.find(w.lower())
            if p == -1:
                continue
            between = tail[:p]
            if len(between) > 10 or any(cue in between for cue in _ASSERTION_CUES):
                continue
            return w
    return None


def audit(text, game, audience=None) -> dict:
    """Judge whether showing `text` to `audience` would leak a secret.

    audience: the player name who will read it (None = a spectator who knows nothing).
    Returns {"safe": bool, "leaks": [{"type": ..., "detail": ...}]}.
    """
    leaks = []
    if not isinstance(text, str) or not text.strip() or game is None:
        return {"safe": True, "leaks": []}
    players = game.players
    roles = {n: p.get("role") for n, p in players.items() if p.get("role")}
    role_words = []
    for r in sorted({r for r in roles.values() if r}, key=len, reverse=True):
        role_words.append(r)
        role_words += [a for a in _EN_ALIASES.get(r, ()) if a not in role_words]
    camp_words = list(_CAMP_WORDS) + list(_EN_ALIASES.get("好人阵营", ())) + list(_EN_ALIASES.get("狼人阵营", ())) + list(_EN_ALIASES.get("好人", ())) + list(_EN_ALIASES.get("坏人", ()))
    squashed_text = _squash(text)

    # 1) verbatim quotes from channels the audience may not read
    for cname, ch in game.channels.items():
        hidden = ch["kind"] == "judge" or (ch["members"] is not None and audience not in ch["members"])
        if not hidden:
            continue
        for m in ch["messages"]:
            core = _squash(m.get("text") or "")
            if len(core) >= 6 and core in squashed_text:
                leaks.append({"type": "hidden_channel", "detail": f"引用了无权查看的频道“{cname}”里的原话"})
                break

    # 2) per-sentence semantic checks about other living players
    for seg in _SEGMENT_SPLIT_RE.split(text):
        seg = seg.strip()
        if not seg:
            continue
        others = [n for n in players if n in seg and n != audience]
        alive_others = [n for n in others if players[n]["alive"]]
        for n in alive_others:
            if _shares_faction(game, audience, n):
                continue  # faction mates already know each other from the channel
            hit = _assertion(seg, n, role_words)
            if hit is not None:
                leaks.append({"type": "role", "detail": f"透露了 {n} 的身份（{hit}）"})
                continue
            camp = _assertion(seg, n, camp_words)
            if camp is not None:
                leaks.append({"type": "camp", "detail": f"对 {n} 的阵营下了结论（{camp}）"})
        if alive_others and any(w in seg for w in ACTION_WORDS) and not _SELF_ACTION_RE.search(seg):
            leaks.append({"type": "night_action", "detail": f"涉及未公开的夜间行动信息（{'、'.join(alive_others)}）"})

    seen, uniq = set(), []
    for item in leaks:
        key = (item["type"], item["detail"])
        if key not in seen:
            seen.add(key)
            uniq.append(item)
    return {"safe": not uniq, "leaks": uniq}
