"""MCP server (stdio, JSON-RPC 2.0) exposing the Werewolf table to an AI judge.

Zero third-party dependencies: a newline-delimited JSON-RPC loop implementing
the MCP `initialize` / `tools/list` / `tools/call` methods.
"""

import argparse
import json
import os
import sys
import time

from . import __version__, bots
from .engine import AI_BRAINS, Game
from .errors import GameError
from .packs import PackStore, parse_initial_props

SERVER_NAME = "werewolf-ai-judge"


# --------------------------------------------------------------------- schemas
def _tool(name, desc, props=None, required=None):
    return {
        "name": name,
        "description": desc,
        "inputSchema": {
            "type": "object",
            "properties": props or {},
            "required": required or [],
            "additionalProperties": False,
        },
    }


_GID = {"game_id": {"type": "string", "description": "对局编号（game_create 返回）"}}
_S = {"type": "string"}
_N = {"type": "number"}
_B = {"type": "boolean"}
_NS = {"type": ["string", "null"]}
_ANY = {"description": "任意 JSON 值（字符串/数字/布尔/列表/对象）"}


def _p(*dicts):
    out = {}
    for d in dicts:
        out.update(d)
    return out


TOOLS = [
    _tool("pack_list", "列出所有规则包（含角色名与简介）。", {}, []),
    _tool(
        "pack_read",
        "读取规则包的自然语言规则正文；传 role 则读取该角色的自然语言角色卡（含初始属性）。这是法官判定的唯一依据。",
        {"pack": _S, "role": _S},
        ["pack"],
    ),
    _tool(
        "role_define",
        "用自然语言新增或覆盖一个角色卡（写进规则包的 roles/ 目录），无需改任何代码。text 为完整角色描述（含技能、超时规则、可选“## 初始属性”小节）；角色卡开头可写 `channel: 频道名` 声明该角色专属的阵营频道（setup_channels 会自动建立并拉人，任何角色名都适用）。",
        {"pack": _S, "role": _S, "text": _S, "camp": _S, "overwrite": _B},
        ["pack", "role", "text"],
    ),
    _tool(
        "pack_define",
        "用自然语言新建或覆盖一个规则包（pack.md），可搭配 extends 字段继承已有规则包的角色。text 为完整规则正文。",
        {"name": _S, "title": _S, "text": _S, "overwrite": _B},
        ["name", "text"],
    ),
    _tool(
        "game_create",
        "创建一局游戏（大厅状态），自动建立 public / dead / judge 三个频道。players 为玩家名列表。",
        {"pack": _S, "players": {"type": "array", "items": _S}, "game_id": _S},
        ["pack", "players"],
    ),
    _tool("game_list", "列出当前所有对局。", {}, []),
    _tool(
        "game_status",
        "查看对局状态：玩家（存活/身份/属性）、频道、阶段计时、胜负状态。",
        _GID,
        ["game_id"],
    ),
    _tool(
        "assign_roles",
        "分配身份：assignments 为 {玩家名: 角色名}。角色需存在于规则包；角色卡里“初始属性”小节会自动写入玩家属性。allow_custom=true 可绕过角色存在性检查（纯自定义角色名）。",
        _p(_GID, {"assignments": {"type": "object", "description": "{玩家名: 角色名}"}, "allow_custom": _B}),
        ["game_id", "assignments"],
    ),
    _tool("game_start", "身份分配完毕后开始游戏。", _GID, ["game_id"]),
    _tool(
        "deal_roles",
        "随机发牌：counts 为 {角色名: 数量}（任何角色名皆可，合计须等于玩家数）。角色卡里的“初始属性”会自动写入玩家属性。",
        _p(_GID, {"counts": {"type": "object", "description": "{角色名: 数量}"}, "seed": {"type": ["integer", "number", "string", "null"]}, "initial_props": {"type": "object", "description": "{角色名: {属性: 值}} 额外初始属性"}, "allow_custom": _B}),
        ["game_id", "counts"],
    ),
    _tool(
        "setup_channels",
        "按规则包自动布置频道：读取所有角色卡 front matter 里的 `channel:` 声明，建立阵营频道把对应角色（仅在这些角色已分配身份时）拉进去；并为每位玩家建立 `私-<玩家名>` 私有频道（已存在的跳过）。",
        _p(_GID, {"faction_channels": {"type": ["object", "null"], "description": "可选，额外/显式指定 {频道名: [玩家名]}；不传则按角色卡声明自动推导"}}),
        ["game_id"],
    ),
    _tool(
        "phase_open",
        "打开一个带时间限制的阶段（夜晚/发言/投票等），返回截止时间 deadline 与 seconds_left。超时后 act/vote 会被拒绝。",
        _p(
            _GID,
            {
                "name": {"type": "string", "description": "阶段名，可省略（省略时按 kind 自动取名：night→夜晚、day→白天、vote→投票）"},
                "duration_s": _N,
                "kind": {"type": "string", "description": "night / day / discussion / vote / other"},
                "note": _S,
            },
        ),
        ["game_id", "duration_s"],
    ),
    _tool(
        "phase_close",
        "关闭阶段（默认关闭最近一个打开的阶段），返回已行动 acted、未行动 not_acted、超时动作 late_actions 与投票 votes。",
        _p(_GID, {"phase_id": _S}),
        ["game_id"],
    ),
    _tool("phase_status", "查看阶段剩余时间 / 是否超时。", _p(_GID, {"phase_id": _S}), ["game_id"]),
    _tool(
        "act",
        "玩家在打开的阶段内提交动作（查验/用药/击杀/开枪……）。必须未超时，否则报错 LATE_ACTION 并记录为超时动作。",
        _p(_GID, {"actor": _S, "text": _S, "target": _NS, "phase_id": _S}),
        ["game_id", "actor", "text"],
    ),
    _tool(
        "channel_create",
        "创建频道。kind: public(全体) / faction(阵营) / private(私有) / dead(出局) / judge(仅法官)。members 为成员名列表，null 表示全体。",
        _p(
            _GID,
            {"name": _S, "kind": {"type": "string", "enum": ["public", "faction", "private", "dead", "judge"]}, "members": {"type": ["array", "null"], "items": _S}},
        ),
        ["game_id", "name", "kind"],
    ),
    _tool("channel_list", "列出频道及成员。", _GID, ["game_id"]),
    _tool(
        "say",
        "在频道发言。speaker 为玩家名（校验成员资格与存活状态，出局玩家只能进 dead 频道）或“法官”。",
        _p(_GID, {"channel": _S, "speaker": _S, "text": _S}),
        ["game_id", "channel", "speaker", "text"],
    ),
    _tool(
        "inbox",
        "读取某玩家“应该看到且尚未读过”的全部消息（自动按频道成员/法官频道过滤），并把已读游标推进。mark_read=false 时只查看不推进。",
        _p(_GID, {"player": _S, "mark_read": _B}),
        ["game_id", "player"],
    ),
    _tool("channel_read", "法官查看某频道原始记录（默认最近 50 条）。", _p(_GID, {"channel": _S, "limit": {"type": "integer"}}), ["game_id", "channel"]),
    _tool(
        "whisper",
        "玩家之间私聊：自动建立名为 dm:A&B 的私有频道并要求双方均存活。",
        _p(_GID, {"sender": _S, "recipient": _S, "text": _S}),
        ["game_id", "sender", "recipient", "text"],
    ),
    _tool(
        "prop_set",
        "设置玩家属性（万能便签，任意键名与 JSON 值）。value 为 null 等价于删除该属性。修改会记入属性历史。",
        _p(_GID, {"player": _S, "key": _S, "value": _ANY}),
        ["game_id", "player", "key", "value"],
    ),
    _tool(
        "prop_modify",
        "修改玩家属性。op: set(赋值) / add(数字累加) / append(列表追加) / remove(列表移除) / delete(删除)。",
        _p(
            _GID,
            {"player": _S, "key": _S, "op": {"type": "string", "enum": ["set", "add", "append", "remove", "delete"]}, "value": _ANY},
        ),
        ["game_id", "player", "key", "op"],
    ),
    _tool("prop_get", "读取玩家全部属性，或某个属性（传 key）。", _p(_GID, {"player": _S, "key": _S}), ["game_id", "player"]),
    _tool("prop_history", "查看玩家属性变更历史（可按 key 过滤）。", _p(_GID, {"player": _S, "key": _S}), ["game_id", "player"]),
    _tool(
        "vote_cast",
        "在打开的（未超时的）阶段投票：voter 投给 target；target 为空字符串或“弃票”表示弃票；不传 weight 时自动读取玩家属性 vote_weight（默认 1）。重复投票会覆盖自己的上一票。",
        _p(_GID, {"voter": _S, "target": _NS, "phase_id": _S, "weight": _N}),
        ["game_id", "voter"],
    ),
    _tool("vote_tally", "统计票数（按票权加权），返回 counts / ranking / abstain_weight / ballots。", _p(_GID, {"phase_id": _S}), ["game_id"]),
    _tool("player_kill", "宣布玩家出局（自动加入 dead 频道）。", _p(_GID, {"player": _S, "cause": _S, "note": _S}), ["game_id", "player"]),
    _tool("player_revive", "让玩家复活（移出 dead 频道）。", _p(_GID, {"player": _S, "reason": _S}), ["game_id", "player"]),
    _tool("game_end", "结束游戏并记录获胜方与原因。", _p(_GID, {"winner": _S, "reason": _S}), ["game_id", "winner"]),
    _tool("journal", "查看事件日志（可按 since 序号增量拉取，按 kind 过滤）。", _p(_GID, {"since": {"type": "integer"}, "kind": _S}), ["game_id"]),
    _tool("save_game", "保存对局快照到 saves 目录（或指定路径）。", _p(_GID, {"path": _S}), ["game_id"]),
    _tool("load_game", "从存档文件恢复对局。", {"path": _S}, ["path"]),
    # ------------------------------------------------------------ AI players
    _tool(
        "ai_seat_set",
        "把一名玩家配置成 AI 玩家（AI 座位）。brain: llm=调用 OpenAI 兼容接口的模型自动决策（默认；环境变量 WEREWOLF_LLM_BASE_URL / WEREWOLF_LLM_API_KEY / WEREWOLF_LLM_MODEL 配置）；prompt=不自己调模型，用 bot_prompt 取提示词交给宿主 AI 扮演，再 bot_apply 提交；replay=按 replies 队列逐条吐出预设回复（离线演示/测试）。persona 是自然语言性格描述。",
        _p(
            _GID,
            {
                "player": _S,
                "brain": {"type": "string", "enum": ["llm", "prompt", "replay"]},
                "persona": _S,
                "model": _S,
                "base_url": _S,
                "temperature": _N,
                "api_key_env": _S,
                "replies": {"type": "array", "items": {}, "description": "仅 brain=replay：按顺序使用的回复（JSON 对象或字符串）"},
            },
        ),
        ["game_id", "player"],
    ),
    _tool(
        "ai_seat_set_many",
        "批量把玩家配置成 AI 玩家。players 省略表示全部玩家；personas 可为不同玩家指定不同性格（{玩家: 性格}），未指定的用 persona。",
        _p(
            _GID,
            {
                "players": {"type": "array", "items": _S},
                "brain": {"type": "string", "enum": ["llm", "prompt", "replay"]},
                "persona": _S,
                "personas": {"type": "object", "description": "{玩家: 性格描述}"},
                "model": _S,
                "base_url": _S,
                "temperature": _N,
                "api_key_env": _S,
            },
        ),
        ["game_id"],
    ),
    _tool("ai_seat_list", "列出这局的所有 AI 座位（大脑类型、性格、模型、已决策次数、预设回复剩余数）。", _GID, ["game_id"]),
    _tool("ai_seat_remove", "取消一名玩家的 AI 座位配置（变回普通玩家）。", _p(_GID, {"player": _S}), ["game_id", "player"]),
    _tool(
        "bot_view",
        "AI 玩家视角（安全视图）：只含该玩家自己的身份与属性、它能看到的频道与消息、存活名单、当前阶段剩余时间、可执行动作。不暴露他人身份/属性、他人私有频道与 judge 频道。",
        _p(_GID, {"player": _S, "limit": {"type": "integer", "description": "只保留最近 N 条消息（0 = 全部）"}}),
        ["game_id", "player"],
    ),
    _tool(
        "bot_prompt",
        "返回可直接发给 LLM 的 system / user 提示词：性格 + 规则正文 + 角色卡 + 玩家视角消息 + 阶段倒计时 + 回复格式。由宿主 AI 扮演该玩家时用：bot_prompt → 模型回复 → bot_apply。",
        _p(_GID, {"player": _S, "instruction": _S}),
        ["game_id", "player"],
    ),
    _tool(
        "bot_think",
        "让一个 AI 座位立即决策并落地（llm / replay 大脑）：在阶段剩余时间内调用模型（时间预算 = min(timeout_s, 剩余秒数 - 余量)），把回复经引擎校验落地；prompt 大脑只返回提示词。status: ok / partial / no_action / rejected / late / TIMEOUT / PHASE_EXPIRED / LLM_ERROR / BAD_REPLY / NO_MORE_REPLIES / prompt。",
        _p(_GID, {"player": _S, "instruction": _S, "timeout_s": _N}),
        ["game_id", "player"],
    ),
    _tool(
        "bot_apply",
        "把一份 AI 玩家回复（{say, whisper, act, vote} 的 JSON 对象或字符串）以该玩家身份落地：发言/私聊/行动/投票逐条经引擎校验；若阶段已截止或已关闭，整条回复作废（LATE_REPLY）。",
        _p(_GID, {"player": _S, "reply": _ANY, "phase_id": _S}),
        ["game_id", "player", "reply"],
    ),
    _tool(
        "bot_run_phase",
        "并发驱动所有（或指定）AI 座位在当前/指定打开阶段内完成决策并落地：模型调用并行、落地串行，每个座位的时间预算不超过阶段剩余时间。prompt 大脑的座位返回提示词待宿主 AI 回复；未配置座位的玩家标 NOT_AI。",
        _p(_GID, {"phase_id": _S, "players": {"type": "array", "items": _S}, "instruction": _S, "timeout_s": _N}),
        ["game_id"],
    ),
    # ------------------------------------------------------ human-facing I/O
    _tool(
        "tell_user",
        "对用户说话（异步，可批量/全体）：users 为玩家名数组、单个玩家名，或 \"all\"/null 表示全体。消息进入收件箱（user_inbox），由客户端直接展示给对应的人类用户。需要用户当场回答时改用 ask_user。",
        _p(_GID, {"users": {"type": ["array", "string", "null"], "items": _S, "description": "玩家名 / 玩家名数组 / \"all\" / null"}, "msg": _S}),
        ["game_id", "users", "msg"],
    ),
    _tool(
        "ask_user",
        "向某一位用户提问并挂起一个待回答项：返回 {id, user, prompt, status:\"pending\", deadline, seconds_left}。用户通过 user_reply 回答；不传 timeout_s 时默认沿用当前打开阶段的截止时间，到点自动变成 timeout（未回答不会被当作已回答）。同一用户同时只允许一个待回答项。",
        _p(_GID, {"user": _S, "prompt": _S, "timeout_s": _N, "phase_id": _S}),
        ["game_id", "user", "prompt"],
    ),
    _tool(
        "user_reply",
        "记录用户对提问的回答：给定 ask_id 时回答那一题；不传则回答该用户最近的待回答项。已回答/已超时的提问不能再回复（ASK_CLOSED / ASK_TIMEOUT）。用户主动发言（没人问他）请用 player_input。",
        _p(_GID, {"user": _S, "text": _S, "ask_id": _S}),
        ["game_id", "user", "text"],
    ),
    _tool(
        "user_inbox",
        "读取某用户的收件箱：未读的 tell_user 消息（按已读游标推进；mark_read=false 只查看）以及该用户待回答的提问。",
        _p(_GID, {"user": _S, "mark_read": _B}),
        ["game_id", "user"],
    ),
    _tool(
        "player_input",
        "人类玩家在客户端输入了一句话：自动送进正确频道并返回频道与可见成员。规则只依赖频道拓扑与阶段类型——夜晚：所在阵营频道（如狼人频道）→ 自己的私有频道（没有就自动建 `私-<玩家>`）；白天：public；已出局：dead。显式传 channel 可覆盖（仍校验成员资格）。不依赖任何角色名，自定义角色同样生效。",
        _p(_GID, {"player": _S, "text": _S, "channel": _S}),
        ["game_id", "player", "text"],
    ),
]

TOOL_NAMES = {t["name"] for t in TOOLS}


# --------------------------------------------------------------------- context
class Context:
    def __init__(self, packs_dir: str, saves_dir: str):
        self.packs = PackStore(packs_dir)
        self.saves_dir = os.path.abspath(saves_dir)
        os.makedirs(self.saves_dir, exist_ok=True)
        self.games = {}

    def game(self, gid) -> Game:
        if not isinstance(gid, str) or gid not in self.games:
            raise GameError("UNKNOWN_GAME", f"没有编号为“{gid}”的对局", "现有对局：" + ("、".join(self.games) or "无，请先 game_create"))
        return self.games[gid]

    def save_path(self, path: str = "") -> str:
        if not path:
            return None
        if os.path.isabs(path):
            return path
        return os.path.join(self.saves_dir, path)

    def snapshot(self, game: Game, path: str = "") -> dict:
        p = self.save_path(path) or os.path.join(self.saves_dir, f"{game.id}.json")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(game.to_dict(), f, ensure_ascii=False, indent=2)
        return {"saved": os.path.relpath(p, self.saves_dir), "abs_path": p}

    def restore(self, path: str) -> dict:
        p = self.save_path(path)
        if not os.path.isfile(p):
            raise GameError("NO_SAVE", f"找不到存档 {p}")
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        g = Game.from_dict(data)
        self.games[g.id] = g
        return {"loaded": g.id, "state": g.state}


def _need(args, key):
    if key not in args or args[key] is None:
        raise GameError("MISSING_ARG", f"缺少参数 {key}", "补全这个参数后再调用一次该工具")
    return args[key]


_PHASE_NAMES = {"night": "夜晚", "day": "白天", "discussion": "讨论", "vote": "投票"}


def _phase_name(a):
    """Explicit phase name, or a kind-based default (small models often forget `name`)."""
    kind = (a.get("kind") or "other").strip().lower()
    name = a.get("name")
    if isinstance(name, str) and name.strip():
        return name
    return _PHASE_NAMES.get(kind, "阶段")


# -------------------------------------------------------------------- handlers
def _h_pack_list(ctx: Context, a):
    return {"packs": ctx.packs.list_packs()}


def _h_pack_read(ctx: Context, a):
    pack = _need(a, "pack")
    if a.get("role"):
        r = ctx.packs.get_role(pack, a["role"])
        return {"pack": pack, "role": r["role"], "camp": r["camp"], "text": r["text"], "initial_properties": r["initial_properties"]}
    p = ctx.packs.get_pack(pack)
    p["role_cards"] = [ctx.packs.get_role(pack, r["name"])["text"] for r in p["roles"]]
    return p


def _h_role_define(ctx: Context, a):
    return ctx.packs.define_role(_need(a, "pack"), _need(a, "role"), _need(a, "text"), camp=a.get("camp", ""), overwrite=a.get("overwrite", True))


def _h_pack_define(ctx: Context, a):
    return ctx.packs.define_pack(_need(a, "name"), a.get("title", ""), _need(a, "text"), overwrite=a.get("overwrite", False))


def _h_game_create(ctx: Context, a):
    pack, players = _need(a, "pack"), _need(a, "players")
    if not ctx.packs.list_packs() or pack not in ctx.packs.list_names():
        raise GameError("UNKNOWN_PACK", f"没有规则包“{pack}”", "可用规则包：" + "、".join(ctx.packs.list_names()))
    if not isinstance(players, list) or len(players) < 2:
        raise GameError("BAD_PLAYERS", "players 至少需要 2 名玩家")
    gid = a.get("game_id") or f"g{len(ctx.games) + 1}"
    if gid in ctx.games:
        raise GameError("DUP_GAME", f"对局编号 {gid} 已存在")
    g = Game(gid, pack, players)
    ctx.games[gid] = g
    return _h_game_status(ctx, {"game_id": gid})


def _h_game_list(ctx: Context, a):
    return {
        "games": [
            {"game_id": g.id, "pack": g.pack, "state": g.state, "players": len(g.players), "winner": g.winner}
            for g in ctx.games.values()
        ]
    }


def _h_game_status(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return {
        "game_id": g.id,
        "pack": g.pack,
        "state": g.state,
        "winner": g.winner,
        "end_reason": g.end_reason,
        "server_now": round(time.time(), 3),
        "players": [
            {"name": p["name"], "alive": p["alive"], "role": p["role"], "properties": p["properties"]}
            for p in g.players.values()
        ],
        "channels": [{"name": c["name"], "kind": c["kind"], "members": c["members"], "messages": len(c["messages"])} for c in g.channels.values()],
        "phases": [{k: v for k, v in g._phase_view(p).items() if k != "note"} for p in g.phases],
    }


def _h_assign_roles(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    assignments = _need(a, "assignments")
    if not isinstance(assignments, dict) or not assignments:
        raise GameError("BAD_ASSIGNMENTS", "assignments 必须是非空的 {玩家名: 角色名} 对象")
    initial = {}
    unknown = []
    for role in set(assignments.values()):
        try:
            initial[role] = ctx.packs.get_role(g.pack, role)["initial_properties"]
        except GameError:
            unknown.append(role)
            initial[role] = {}
    if unknown and not a.get("allow_custom"):
        raise GameError(
            "UNKNOWN_ROLE",
            "规则包中没有这些角色：" + "、".join(unknown),
            "先用 role_define 把角色写进规则包（自然语言即可），或显式传 allow_custom=true",
        )
    res = g.assign_roles(assignments, initial)
    res["custom_roles"] = unknown
    return res


def _h_game_start(ctx: Context, a):
    return ctx.game(a.get("game_id")).game_start()


def _h_phase_open(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return g.phase_open(_phase_name(a), _need(a, "duration_s"), kind=a.get("kind", "other"), note=a.get("note", ""))


def _h_phase_close(ctx: Context, a):
    return ctx.game(_need(a, "game_id")).phase_close(a.get("phase_id"))


def _h_phase_status(ctx: Context, a):
    return ctx.game(_need(a, "game_id")).phase_status(a.get("phase_id"))


def _h_act(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return g.act(_need(a, "actor"), _need(a, "text"), target=a.get("target"), phase_id=a.get("phase_id"))


def _h_channel_create(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return g.channel_create(_need(a, "name"), _need(a, "kind"), a.get("members"))


def _h_channel_list(ctx: Context, a):
    return ctx.game(_need(a, "game_id")).channel_list()


def _h_say(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return g.say(_need(a, "channel"), _need(a, "speaker"), _need(a, "text"))


def _h_inbox(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return g.inbox(_need(a, "player"), mark_read=a.get("mark_read", True))


def _h_channel_read(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return g.channel_read(_need(a, "channel"), limit=a.get("limit", 50))


def _h_whisper(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return g.whisper(_need(a, "sender"), _need(a, "recipient"), _need(a, "text"))


def _h_prop_set(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    if "value" not in a:
        raise GameError("MISSING_ARG", "缺少参数 value（传 null 表示删除）")
    return g.prop_set(_need(a, "player"), _need(a, "key"), a["value"])


def _h_prop_modify(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return g.prop_modify(_need(a, "player"), _need(a, "key"), _need(a, "op"), a.get("value"))


def _h_prop_get(ctx: Context, a):
    return ctx.game(_need(a, "game_id")).prop_get(_need(a, "player"), a.get("key"))


def _h_prop_history(ctx: Context, a):
    return ctx.game(_need(a, "game_id")).prop_history(_need(a, "player"), a.get("key"))


def _h_vote_cast(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return g.vote_cast(_need(a, "voter"), target=a.get("target"), phase_id=a.get("phase_id"), weight=a.get("weight"))


def _h_vote_tally(ctx: Context, a):
    return ctx.game(_need(a, "game_id")).vote_tally(a.get("phase_id"))


def _h_player_kill(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return g.kill(_need(a, "player"), cause=a.get("cause", "未说明"), note=a.get("note", ""))


def _h_player_revive(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return g.revive(_need(a, "player"), reason=a.get("reason", ""))


def _h_game_end(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return g.end_game(_need(a, "winner"), reason=a.get("reason", ""))


def _h_journal(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return g.journal(since=int(a.get("since", 0)), kind=a.get("kind"))


def _h_save_game(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return ctx.snapshot(g, a.get("path", ""))


def _h_load_game(ctx: Context, a):
    return ctx.restore(_need(a, "path"))


def _h_ai_seat_set(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return g.seat_set(
        _need(a, "player"),
        brain=a.get("brain") or "llm",
        persona=a.get("persona") or "",
        model=a.get("model") or "",
        base_url=a.get("base_url") or "",
        temperature=a.get("temperature"),
        api_key_env=a.get("api_key_env") or "",
        replies=a.get("replies"),
    )


def _h_ai_seat_set_many(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    players = a.get("players")
    if players is None:
        players = list(g.players)
    if not isinstance(players, list) or not players:
        raise GameError("BAD_PLAYERS", "players 必须是非空玩家名数组（省略表示全部玩家）")
    brain = a.get("brain") or "llm"
    if brain not in AI_BRAINS:
        raise GameError("BAD_BRAIN", f"未知的 AI 大脑类型 {brain!r}", "可选：" + " / ".join(sorted(AI_BRAINS)))
    if brain == "replay":
        raise GameError("BAD_BRAIN", "批量配置不支持 replay 大脑", "replay 座位没有共享的预设回复，请用 ai_seat_set 逐个配置")
    personas = a.get("personas") or {}
    if not isinstance(personas, dict):
        raise GameError("BAD_VALUE", "personas 必须是 {玩家: 性格} 对象")
    for name in players:  # validate everything before mutating any seat
        g._player(name)
    temperature = a.get("temperature")
    if temperature is not None and (isinstance(temperature, bool) or not isinstance(temperature, (int, float)) or temperature < 0):
        raise GameError("BAD_VALUE", "temperature 必须是非负数字")
    seats = []
    for name in players:
        res = g.seat_set(
            name,
            brain=brain,
            persona=personas.get(name, a.get("persona") or ""),
            model=a.get("model") or "",
            base_url=a.get("base_url") or "",
            temperature=temperature,
            api_key_env=a.get("api_key_env") or "",
        )
        seats.append(res["seat"])
    return {"seats": seats, "count": len(seats)}


def _h_ai_seat_list(ctx: Context, a):
    return ctx.game(_need(a, "game_id")).seat_list()


def _h_ai_seat_remove(ctx: Context, a):
    return ctx.game(_need(a, "game_id")).seat_remove(_need(a, "player"))


def _h_bot_view(ctx: Context, a):
    return ctx.game(_need(a, "game_id")).player_view(_need(a, "player"), limit=int(a.get("limit") or 0))


def _h_bot_prompt(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return bots.prompt_only(ctx.packs, g, _need(a, "player"), a.get("instruction") or "")


def _h_bot_think(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return bots.think(ctx.packs, g, _need(a, "player"), a.get("instruction") or "", timeout_s=a.get("timeout_s"))


def _h_bot_apply(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return bots.apply_reply(g, _need(a, "player"), _need(a, "reply"), phase_id=a.get("phase_id"))


def _h_bot_run_phase(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return bots.run_phase(
        ctx.packs,
        g,
        phase_id=a.get("phase_id"),
        players=a.get("players"),
        instruction=a.get("instruction") or "",
        timeout_s=a.get("timeout_s"),
    )


def _h_deal_roles(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    counts = _need(a, "counts")
    if not isinstance(counts, dict):
        raise GameError("BAD_COUNTS", "counts 必须是 {角色名: 数量} 对象")
    initial = {}
    unknown = []
    for role in counts:
        try:
            initial[role] = ctx.packs.get_role(g.pack, role)["initial_properties"]
        except GameError:
            unknown.append(role)
            initial[role] = {}
    if unknown and not a.get("allow_custom"):
        raise GameError(
            "UNKNOWN_ROLE",
            "规则包中没有这些角色：" + "、".join(unknown),
            "先用 role_define 把角色写进规则包（自然语言即可），或显式传 allow_custom=true",
        )
    for role, props in (a.get("initial_props") or {}).items():
        initial.setdefault(role, {}).update(props or {})
    res = g.deal_roles(counts, initial, seed=a.get("seed"))
    res["custom_roles"] = unknown
    return res


def _h_setup_channels(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    if a.get("faction_channels") is not None:
        fc = a["faction_channels"]
    else:
        fc = {}
        try:
            declared = ctx.packs.faction_channels(g.pack)
        except GameError:
            declared = {}
        for cname, roles in declared.items():
            members = [n for n, p in g.players.items() if p.get("role") in roles]
            if members:
                fc[cname] = members
    return g.setup_channels(faction_channels=fc)


def _h_tell_user(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return g.tell_user(a.get("users"), _need(a, "msg"))


def _h_ask_user(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return g.ask_user(_need(a, "user"), _need(a, "prompt"), timeout_s=a.get("timeout_s"), phase_id=a.get("phase_id"))


def _h_user_reply(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return g.user_reply(_need(a, "user"), _need(a, "text"), ask_id=a.get("ask_id"))


def _h_user_inbox(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return g.user_inbox(_need(a, "user"), mark_read=a.get("mark_read", True))


def _h_player_input(ctx: Context, a):
    g = ctx.game(_need(a, "game_id"))
    return g.player_input(_need(a, "player"), _need(a, "text"), channel=a.get("channel") or None)


HANDLERS = {
    "deal_roles": _h_deal_roles,
    "setup_channels": _h_setup_channels,
    "tell_user": _h_tell_user,
    "ask_user": _h_ask_user,
    "user_reply": _h_user_reply,
    "user_inbox": _h_user_inbox,
    "player_input": _h_player_input,
    "pack_list": _h_pack_list,
    "pack_read": _h_pack_read,
    "role_define": _h_role_define,
    "pack_define": _h_pack_define,
    "game_create": _h_game_create,
    "game_list": _h_game_list,
    "game_status": _h_game_status,
    "assign_roles": _h_assign_roles,
    "game_start": _h_game_start,
    "phase_open": _h_phase_open,
    "phase_close": _h_phase_close,
    "phase_status": _h_phase_status,
    "act": _h_act,
    "channel_create": _h_channel_create,
    "channel_list": _h_channel_list,
    "say": _h_say,
    "inbox": _h_inbox,
    "channel_read": _h_channel_read,
    "whisper": _h_whisper,
    "prop_set": _h_prop_set,
    "prop_modify": _h_prop_modify,
    "prop_get": _h_prop_get,
    "prop_history": _h_prop_history,
    "vote_cast": _h_vote_cast,
    "vote_tally": _h_vote_tally,
    "player_kill": _h_player_kill,
    "player_revive": _h_player_revive,
    "game_end": _h_game_end,
    "journal": _h_journal,
    "save_game": _h_save_game,
    "load_game": _h_load_game,
    "ai_seat_set": _h_ai_seat_set,
    "ai_seat_set_many": _h_ai_seat_set_many,
    "ai_seat_list": _h_ai_seat_list,
    "ai_seat_remove": _h_ai_seat_remove,
    "bot_view": _h_bot_view,
    "bot_prompt": _h_bot_prompt,
    "bot_think": _h_bot_think,
    "bot_apply": _h_bot_apply,
    "bot_run_phase": _h_bot_run_phase,
}

INSTRUCTIONS = (
    "你是狼人杀 AI 法官。先用 pack_read 读取规则包与全部角色卡（自然语言即规则），"
    "再用 game_create / assign_roles / game_start 开局；用 phase_open 开启带时限的阶段并把时长告知玩家；"
    "玩家发言用 say 写入对应频道（狼人频道、公开频道、私有频道），读取玩家可见消息用 inbox；"
    "玩家行动用 act，投票用 vote_cast，结算用 vote_tally；一切状态变化（解药已用、被守护、查验结果、票权）"
    "用 prop_set / prop_modify 记录在玩家属性上。超时后引擎会拒绝动作，按角色卡的“超时”条款处理。"
    "新增角色或规则只需 role_define / pack_define 写入自然语言，不需要改代码。"
    "AI 玩家：ai_seat_set / ai_seat_set_many 把玩家配置成 AI 座位（llm = 调模型自动决策，prompt = 宿主 AI 扮演，replay = 预设回复）；"
    "每个计时阶段打开后调用 bot_run_phase 让所有 AI 座位在截止时间内并发决策并落地（或对单个玩家 bot_think / bot_prompt+bot_apply）；"
    "bot_view 只暴露玩家自己的视角。status=TIMEOUT/LATE/PHASE_EXPIRED 表示该玩家本阶段没有有效动作，"
    "按角色卡“超时”条款处理。"
    "面向人类用户：tell_user{users,msg} 发消息（users 可为玩家名/数组/\"all\"），ask_user{user,prompt} 提问（回答走 user_reply，超时自动 timeout），"
    "user_inbox 读取未读消息；玩家在客户端主动说的话用 player_input 自动路由（夜晚：阵营频道→私人频道，白天：public，出局：dead）；"
    "deal_roles 随机发牌，setup_channels 按角色卡 channel 声明自动建阵营频道与 私-<玩家> 频道。"
    "保密：绝不向任何用户透露他人身份/阵营、夜间行动、他人属性、私有或 judge 频道内容。"
)


def call_tool(ctx: Context, name: str, args: dict):
    if name not in HANDLERS:
        raise GameError("UNKNOWN_TOOL", f"未知工具 {name}")
    if not isinstance(args, dict):
        raise GameError("BAD_ARGS", "arguments 必须是 JSON 对象")
    return HANDLERS[name](ctx, args)


def handle_message(ctx: Context, msg: dict):
    """Return a JSON-RPC response dict, or None for notifications."""
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if mid is None:
        return None  # notification (e.g. notifications/initialized)
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "protocolVersion": params.get("protocolVersion") or "2025-06-18",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": __version__},
                "instructions": INSTRUCTIONS,
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        tname = params.get("name")
        targs = params.get("arguments") or {}
        try:
            result = call_tool(ctx, tname, targs)
            payload = json.dumps(result, ensure_ascii=False)
            is_error = False
        except GameError as e:
            payload = json.dumps({"error": e.to_dict()}, ensure_ascii=False)
            is_error = True
        except Exception as e:  # noqa: BLE001 - report unexpected failures to the judge instead of crashing
            payload = json.dumps({"error": {"code": "INTERNAL_ERROR", "message": f"{type(e).__name__}: {e}"}}, ensure_ascii=False)
            is_error = True
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {"content": [{"type": "text", "text": payload}], "isError": is_error},
        }
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="werewolf.server", description="AI Werewolf MCP server (stdio)")
    ap.add_argument("--packs-dir", default=None)
    ap.add_argument("--saves-dir", default=None)
    args = ap.parse_args(argv)
    home = os.environ.get("WEREWOLF_HOME") or os.getcwd()
    packs_dir = args.packs_dir or os.path.join(home, "packs")
    saves_dir = args.saves_dir or os.path.join(home, "saves")
    ctx = Context(packs_dir, saves_dir)

    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            try:
                resp = handle_message(ctx, msg)
            except Exception as e:  # noqa: BLE001 - keep the server alive on any single bad request
                resp = {"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": -32603, "message": f"Internal error: {e}"}}
        if resp is not None:
            out.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out.flush()


if __name__ == "__main__":
    main()
