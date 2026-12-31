# MCP 工具参考

- 传输：stdio，换行分隔的 JSON-RPC 2.0；实现 `initialize`、`ping`、`tools/list`、`tools/call`（协议版本 `2025-06-18`）。
- 启动：`python3 -m werewolf.server [--packs-dir DIR] [--saves-dir DIR]`；默认取 `WEREWOLF_HOME`（或当前目录）下的 `packs/` 与 `saves/`。
- 返回：`tools/call` 的结果是一段 JSON 文本（`content[0].text`）。业务错误时 `isError: true`，文本为 `{"error": {"code", "message", "hint"}}`。
- 约定：`game_id` 除 `game_create` 外均必填；`player` 即玩家名。

## 规则包（自然语言）

| 工具 | 参数 | 说明 |
| --- | --- | --- |
| `pack_list` | — | 列出规则包：名称、标题、简介、角色名列表 |
| `pack_read` | `pack`, `role?` | 不传 `role`：规则正文 + 全部角色卡文本；传 `role`：该角色卡原文、阵营、`initial_properties` |
| `role_define` | `pack`, `role`, `text`, `camp?`, `overwrite?=true` | 把一段自然语言写成角色卡文件；自动补 front matter；同名角色覆盖原文件 |
| `pack_define` | `name`, `text`, `title?`, `overwrite?=false` | 写一个规则包 `pack.md`；正文 front matter 里写 `extends: classic` 可继承经典包角色 |

## 对局

| 工具 | 参数 | 说明 |
| --- | --- | --- |
| `game_create` | `pack`, `players[]`, `game_id?` | 建房；自动创建 `public`（全体）、`dead`（出局）、`judge`（仅法官）三个频道；每位玩家初始属性 `{"vote_weight": 1}` |
| `game_list` | — | 所有对局 |
| `game_status` | `game_id` | 玩家（存活/身份/属性）、频道、阶段、胜负状态、服务器时间 |
| `assign_roles` | `assignments{玩家:角色}`, `allow_custom?=false` | 仅 `lobby` 状态可用；校验角色存在于规则包（除非 `allow_custom`）；套用角色卡 `## 初始属性` |
| `game_start` | `game_id` | 所有玩家有身份后开始 |
| `game_end` | `winner`, `reason?` | 结束；之后 `act` / `vote` / 玩家发言被拒（`GAME_ENDED`），法官仍可发言 |
| `save_game` | `path?` | 存 JSON 快照到 saves 目录（默认 `<game_id>.json`） |
| `load_game` | `path` | 读档恢复对局 |

## 计时阶段

| 工具 | 参数 | 说明 |
| --- | --- | --- |
| `phase_open` | `name`, `duration_s`, `kind?`, `note?` | 开阶段，返回 `phase_id`、`deadline`、`seconds_left`、`expired` |
| `phase_status` | `phase_id?` | 打开阶段剩余时间 |
| `phase_close` | `phase_id?`（默认最近打开阶段） | 返回 `acted`、`not_acted`、`voted`、`not_voted`、`actions`、`late_actions`、`votes` |
| `act` | `actor`, `text`, `target?`, `phase_id?` | 阶段内提交动作；超时报 `LATE_ACTION` 并记入 `late_actions`（不生效）；已关闭报 `PHASE_CLOSED`；死人报 `DEAD_ACTOR` |

## 交流

| 工具 | 参数 | 说明 |
| --- | --- | --- |
| `channel_create` | `name`, `kind`(public/faction/private/dead/judge), `members?[]` | `members=null` 表示全体可见 |
| `channel_list` | — | 频道与成员 |
| `say` | `channel`, `speaker`, `text` | `speaker` 为玩家名（校验成员、存活；死人只能进 `dead`；玩家不能写 `judge`）或 `"法官"`（任意频道） |
| `inbox` | `player`, `mark_read?=true` | 该玩家可见且未读的消息（自动过滤 `judge` 与非成员频道），并推进已读游标 |
| `channel_read` | `channel`, `limit?=50` | 法官查看原始记录 |
| `whisper` | `sender`, `recipient`, `text` | 玩家私聊，自动建 `dm:A&B` 频道；双方须存活 |

## 玩家属性（property）

| 工具 | 参数 | 说明 |
| --- | --- | --- |
| `prop_set` | `player`, `key`, `value` | 赋值（任意 JSON）；`value=null` 等价删除 |
| `prop_modify` | `player`, `key`, `op`(set/add/append/remove/delete), `value?` | `add`：数字累加（缺失按 0）；`append` / `remove`：列表追加/移除（缺失按 `[]`） |
| `prop_get` | `player`, `key?` | 全部属性或单个属性 |
| `prop_history` | `player`, `key?` | 变更历史：`{seq, ts, key, op, old, new, phase_id}` |

约定键 `vote_weight`：票权，默认 1，`vote_cast` 未显式传 `weight` 时读取它。

## 投票

| 工具 | 参数 | 说明 |
| --- | --- | --- |
| `vote_cast` | `voter`, `target?`, `phase_id?`, `weight?` | 阶段内投票；`target` 省略/空串/「弃票」= 弃票；同一人重复投票覆盖上一票；超时报 `LATE_VOTE` |
| `vote_tally` | `phase_id?`（默认最近有票的阶段） | `counts`（按票权加权、降序）、`ranking`、`abstain_weight`、`ballots` |

## 生死与审计

| 工具 | 参数 | 说明 |
| --- | --- | --- |
| `player_kill` | `player`, `cause?`, `note?` | 出局，自动加入 `dead` 频道 |
| `player_revive` | `player`, `reason?` | 复活，移出 `dead` 频道 |
| `journal` | `since?=0`, `kind?` | 事件日志（`next_seq` 用于增量拉取） |

## AI 玩家（AI seat）

详见 [`ai_players.md`](ai_players.md)。`brain`：`llm`（调用 OpenAI 兼容接口，默认）/ `prompt`（提示词交给宿主 AI 扮演）/ `replay`（预设回复队列）。

| 工具 | 参数 | 说明 |
| --- | --- | --- |
| `ai_seat_set` | `player`, `brain?=llm`, `persona?`, `model?`, `base_url?`, `temperature?`, `api_key_env?`, `replies?` | 配置一个 AI 座位；`brain=replay` 时 `replies` 必填（回复对象或 JSON 字符串，按顺序消费）。密钥只从环境变量读 |
| `ai_seat_set_many` | `players?[]`, `brain?=llm`, `persona?`, `personas?{}`, `model?`, `base_url?`, `temperature?`, `api_key_env?` | 批量配置；`players` 省略 = 全部玩家；`personas` = `{玩家: 性格}` 逐人覆盖；不支持 `replay` |
| `ai_seat_list` | — | 座位列表（`brain`、`persona`、`model`、`decisions`、`replies_remaining`） |
| `ai_seat_remove` | `player` | 取消座位（变回普通玩家） |
| `bot_view` | `player`, `limit?` | 玩家安全视角：`you{name,alive,role,properties}`、`players`（名字/存活/AI 标记）、`alive_players`、`dead_players`、`channels`（含 `can_speak`）、`messages`、`phase`、`open_phases`、`legal{say_channels, default_say_channel, whisper_targets, can_act, can_vote}` |
| `bot_prompt` | `player`, `instruction?` | 返回 `system` / `user` 提示词、`view`、`seconds_left`；不调模型 |
| `bot_think` | `player`, `instruction?`, `timeout_s?` | 让该座位立即决策并落地。返回 `status`、`reply`、`applied[]`、`errors[]`、`elapsed_ms`、`seconds_left` |
| `bot_apply` | `player`, `reply`, `phase_id?` | 把外部回复落地；`reply` 为对象或 JSON 字符串；阶段已截止/已关闭 → 整条作废（`late: true`, `LATE_REPLY`） |
| `bot_run_phase` | `phase_id?`, `players?[]`, `instruction?`, `timeout_s?` | 在打开阶段的剩余时间内**并发**驱动各 AI 座位：模型调用并行、落地串行。返回 `results{玩家: {...}}`、`summary{ran, ok, failed, failed_players, prompt_players}`、`budget_s`、`seconds_left`、`elapsed_ms` |

`bot_think` / `bot_run_phase` 的 `status`：

| status | 含义 |
| --- | --- |
| `ok` | 至少一条动作落地且无错误 |
| `partial` | 部分落地、部分被引擎拒绝（看 `errors`） |
| `no_action` | 回复了 `{}`，什么都不做 |
| `rejected` | 有动作但全部被拒 |
| `TIMEOUT` | 模型在预算内没回（`LLM_TIMEOUT`），或回复到达时已过截止 → 无动作生效 |
| `PHASE_EXPIRED` | 调用时阶段已截止 / 已关闭，未调模型 |
| `LLM_ERROR` | HTTP 错误 / 无法连接 / 响应格式不对（见 `error.code`） |
| `BAD_REPLY` | 模型输出不是合法 JSON 回复（无动作生效） |
| `NO_MORE_REPLIES` | `replay` 队列已用尽 |
| `prompt` | `prompt` 大脑：结果里带 `system` / `user`，等宿主 AI 用 `bot_apply` 提交 |
| `NOT_AI` | `bot_run_phase` 显式点名的玩家没有配置 AI 座位 |
| `late` | `bot_apply` 时阶段已截止/已关闭，整条作废 |

事件日志新增：`seat_set` `seat_removed` `bot_replied` `bot_failed` `bot_timeout` `bot_reply_late` `bot_skipped` `bot_bad_reply`。

## 错误码

| code | 含义 |
| --- | --- |
| `UNKNOWN_GAME` / `UNKNOWN_PLAYER` / `UNKNOWN_CHANNEL` / `UNKNOWN_PHASE` / `UNKNOWN_PACK` / `UNKNOWN_ROLE` / `UNKNOWN_TOOL` | 对象不存在 |
| `NOT_MEMBER` / `JUDGE_CHANNEL` / `DEAD_CANNOT_SPEAK` | 频道越权 |
| `LATE_ACTION` / `LATE_VOTE` | 超时，动作/票无效（已记录） |
| `PHASE_CLOSED` / `NO_OPEN_PHASE` | 阶段状态不对 |
| `DEAD_ACTOR` / `DEAD_VOTER` / `ALREADY_DEAD` / `ALREADY_ALIVE` / `DEAD_WHISPER` | 生死状态不对 |
| `NOT_RUNNING` / `ALREADY_STARTED` / `GAME_ENDED` / `ROLE_MISSING` | 对局状态不对 |
| `BAD_VALUE` / `BAD_OP` / `BAD_DURATION` / `BAD_NAME` / `BAD_CHANNEL_KIND` / `BAD_WEIGHT` / `BAD_ASSIGNMENTS` / `BAD_PLAYERS` | 参数非法 |
| `NO_SEAT` / `BAD_BRAIN` / `BAD_REPLIES` / `BAD_REPLY` / `LATE_REPLY` / `NO_CHANNEL` | AI 座位与 AI 回复：未配置座位 / 大脑类型非法 / replay 队列非法 / 回复不是合法 JSON / 回复迟到整条作废 / 没有可用的默认发言频道 |
| `LLM_TIMEOUT` / `LLM_HTTP_ERROR` / `LLM_UNREACHABLE` / `LLM_BAD_RESPONSE` | 模型调用失败（出现在 `bot_think` / `bot_run_phase` 结果的 `error.code` 里，不抛异常） |
| `MISSING_ARG` | 必填参数缺失 |
