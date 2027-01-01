# AI 玩家（AI seat）

引擎既能给真人当牌桌，也能直接托管 **AI 玩家**：把玩家标记成「AI 座位」，服务端就会按玩家的**安全视角**拼好提示词，交给某个大脑决策，再把它回的 JSON 当作这个玩家的发言 / 私聊 / 行动 / 投票落地——和真人走的是同一套校验（频道成员、存活、阶段状态、超时）。

AI 玩家和规则一样是「数据驱动」的：角色怎么打只写在**角色卡**里，代码里没有任何角色逻辑。

## 1. 三种大脑（brain）

| brain | 谁在思考 | 怎么用 | 适用 |
| --- | --- | --- | --- |
| `llm`（默认） | 服务端调用 OpenAI 兼容的 `/chat/completions` | `ai_seat_set` 后直接 `bot_think` / `bot_run_phase` | 全自动 AI 玩家 |
| `prompt` | 宿主 AI（连 MCP 的那个 Agent / 你） | `bot_prompt` 拿提示词 → 模型回复 → `bot_apply` 提交 | 用客户端自带模型扮演玩家、或想让法官「一人分饰多角」 |
| `replay` | 预设回复队列 | `ai_seat_set(..., brain="replay", replies=[...])`，每次决策按顺序取一条 | 离线演示、单元测试、确定性的回归 |

每个座位还有 `persona`（自然语言性格，例如「激进冲锋，第一晚就敢定刀」），会原样写进提示词。

## 2. 新工具一览

| 工具 | 作用 |
| --- | --- |
| `ai_seat_set(game_id, player, brain?, persona?, model?, base_url?, temperature?, api_key_env?, replies?)` | 配置一个 AI 座位 |
| `ai_seat_set_many(game_id, players?, brain?, persona?, personas?, model?, base_url?, temperature?, api_key_env?)` | 批量配置；`players` 省略 = 全部玩家，`personas` 可逐人指定性格 |
| `ai_seat_list(game_id)` / `ai_seat_remove(game_id, player)` | 查看 / 取消座位 |
| `bot_view(game_id, player, limit?)` | 玩家视角（安全视图） |
| `bot_prompt(game_id, player, instruction?)` | 拿 `system` / `user` 提示词（不调模型） |
| `bot_think(game_id, player, instruction?, timeout_s?)` | 让一个座位立即决策并落地 |
| `bot_apply(game_id, player, reply, phase_id?)` | 把一份回复以该玩家身份落地 |
| `bot_run_phase(game_id, phase_id?, players?, instruction?, timeout_s?)` | **在一个阶段的截止时间内并发驱动所有（或指定）AI 座位** |

## 3. 一局的典型流程（AI 法官视角）

```text
game_create → assign_roles → game_start → channel_create(wolf / 私-预言家 / 私-女巫 …)
ai_seat_set_many(game_id, personas={...})            # 或者逐人 ai_seat_set（不同 brain / model）
loop 每个阶段:
    ph = phase_open(name, duration_s, kind, note)
    out = bot_run_phase(game_id, phase_id=ph.phase_id, players=[本阶段该行动的人], instruction="…")
    # out.results[玩家].status: ok / partial / no_action / rejected / late / TIMEOUT / PHASE_EXPIRED / LLM_ERROR / BAD_REPLY / prompt
    phase_close(phase_id=ph.phase_id)                # acted / not_acted / late_actions
    按角色卡“超时”条款处理 status 不是 ok 的玩家
    按规则文本结算（prop_modify 记解药、player_kill 落地 …）
```

- **谁该在这个阶段行动**由法官按 `pack.md` 与角色卡决定，通过 `players=[...]` 传（省略 = 所有已配置的 AI 座位，按配置顺序）。
- `brain="prompt"` 的座位在 `bot_run_phase` 里不调模型，结果里直接带上 `system` / `user`，宿主 AI 回复后 `bot_apply(game_id, player, reply)` 即可。
- 同一阶段里多个 AI 座位的模型调用是**并行**的（线程池，最多 8 路），落地是**串行**的，所以结算顺序稳定、日志可复现。

## 4. 回复协议（半人类语言 JSON）

AI 玩家只输出一个 JSON 对象（允许被 ```json 代码块或几句废话包裹，服务端会抽取第一个合法 JSON 对象）：

```jsonc
{
  "say": [                                      // 字符串（用默认频道）或 {"channel","text"} 或数组
    {"channel": "wolf", "text": "我建议刀阿强。"},
    "我是好人，先听听大家怎么说。"
  ],
  "whisper": {"to": "小丽", "text": "你信我吗？"},   // 只给一名存活玩家
  "act": {"text": "击杀阿强", "target": "阿强"},     // 在当前打开的阶段提交行动；可省略 target
  "vote": {"target": "老王"}                        // 或 "老王" / "弃票" / null
}
```

- 什么都不做就回 `{}`；`reason` / `thinking` 等字段会被忽略。
- 单条格式错误（例如 `say` 给了数字）只会让这一条记成 `BAD_REPLY_ITEM`，其余合法动作照常落地（`status="partial"`）。
- **默认发言频道**：出局 → `dead`；夜晚 → 自己所在的阵营频道（如 `wolf`），否则自己的私有频道（如 `私-预言家`），否则 `public`；其它时候 → `public`。
- 落地时每一条都过引擎校验：非成员发狼人频道 → `NOT_MEMBER`；死人进公开频道 → `DEAD_CANNOT_SPEAK`；超时 → `LATE_ACTION` / `LATE_VOTE`。

## 5. 提示词里有什么

`bot_prompt` / `bot_think` 拼出来的 `system`：

```
你是狼人杀玩家「阿明」…
# 你的性格与打法        ← persona
# 规则包（自然语言规则）  ← pack.md 正文
# 你的角色卡            ← packs/<包>/roles/阿明身份.md 原文（技能、超时、初始属性）
# 回复格式              ← 上面的 JSON 协议 + 默认频道 + 可发言频道
```

`user`：

```
# 当前阶段   ← 阶段名、phase_id、kind、剩余秒数、阶段说明
# 局势       ← 存活名单、出局名单、你的身份与状态
# 你的属性   ← 你自己的 properties
# 你能看到的全部消息（按时间顺序）
# 现在请你决定 ← instruction（法官给的阶段指令）
```

## 6. 时间限制模型

| 环节 | 规则 |
| --- | --- |
| 单次模型调用预算 | `min(timeout_s 或 WEREWOLF_LLM_TIMEOUT(默认 30s), 阶段剩余秒数 − 0.15s 余量)`，至少 0.05s |
| 模型在预算内没回 | `status="TIMEOUT"` / `error.code="LLM_TIMEOUT"`，无动作生效，日志记 `bot_failed` |
| 模型回了但已过截止 | `status="TIMEOUT"`（`bot_think`）或 `"late"`（`bot_apply`），**整条回复作废**，日志记 `bot_timeout` / `bot_reply_late` |
| 阶段已截止才调用 | `status="PHASE_EXPIRED"`，连模型都不会调（不浪费 token） |
| 落地途中恰好过截止 | 引擎逐条拒绝，错误码 `LATE_ACTION` / `LATE_VOTE` |

也就是说，**AI 玩家和真人玩家受同一个墙钟约束**：超时就是没有动作，由法官按角色卡的「超时」条款处理（空刀 / 放弃查验 / 不用药 / 弃票）。

## 7. 接入真实模型

`brain="llm"` 走标准 OpenAI Chat Completions 协议（`POST {base_url}/chat/completions`，`Authorization: Bearer <key>`），只用 Python 标准库，兼容所有主流服务：

| 服务 | `WEREWOLF_LLM_BASE_URL` | 模型示例 | API Key 环境变量 |
| --- | --- | --- | --- |
| OpenAI | `https://api.openai.com/v1`（默认） | `gpt-4o-mini` | `WEREWOLF_LLM_API_KEY` 或 `OPENAI_API_KEY` |
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-chat` | `DEEPSEEK_API_KEY` |
| 火山方舟（豆包） | `https://ark.cn-beijing.volces.com/api/v3` | 你的推理接入点 ID | `ARK_API_KEY` |
| Ollama（本地） | `http://127.0.0.1:11434/v1` | `qwen2.5:7b` | 任意非空值即可 |
| 任意兼容网关 / vLLM / LM Studio | 对应 `/v1` 地址 | — | `WEREWOLF_LLM_API_KEY` |

环境变量（全部可选）：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `WEREWOLF_LLM_BASE_URL` | `https://api.openai.com/v1` | 座位可用 `base_url` 覆盖 |
| `WEREWOLF_LLM_MODEL` | `gpt-4o-mini` | 座位可用 `model` 覆盖 |
| `WEREWOLF_LLM_API_KEY` | — | 回退链：`OPENAI_API_KEY` → `DEEPSEEK_API_KEY` → `ARK_API_KEY`；座位可用 `api_key_env` 指定别的变量名（密钥只从环境变量读，不写进存档） |
| `WEREWOLF_LLM_TIMEOUT` | `30` | 单次调用默认超时（秒） |
| `WEREWOLF_LLM_TEMPERATURE` | 不传 | 采样温度；座位可用 `temperature` 覆盖 |
| `WEREWOLF_LLM_MAX_TOKENS` | 不传 | 限制回复长度 |

MCP 客户端配置示例：

```json
{
  "mcpServers": {
    "werewolf": {
      "command": "python3",
      "args": ["-m", "werewolf.server"],
      "env": {
        "WEREWOLF_HOME": "/绝对路径/werewolf-ai",
        "WEREWOLF_LLM_BASE_URL": "https://api.deepseek.com/v1",
        "WEREWOLF_LLM_API_KEY": "sk-...",
        "WEREWOLF_LLM_MODEL": "deepseek-chat"
      }
    }
  }
}
```

## 8. 安全边界（信息隔离）

- `bot_view` / `bot_prompt` 只包含**该玩家自己的**身份与属性、它所在频道的消息、存活名单和阶段倒计时；不含他人身份/属性、他人私有频道、`judge` 频道。给 AI 玩家喂信息时**只喂这些**。
- `game_status`、`prop_get`、`channel_read`、`journal` 是**法官工具**，会暴露全桌真相，不要传给扮演玩家的模型。
- 狼人频道里的内容只会出现在狼人的 `bot_view` 里；预言家/女巫的查验结果写进各自的 `私-玩家名` 频道，只有本人可见。

## 9. 演示与测试

```bash
python3 demo/demo_ai_players.py    # 7 名 AI 玩家整局：llm 大脑（本地桩模型）+ prompt 大脑 + 超时作废 + 并发
python3 tests/test_ai_players.py   # 28 个测试：视角隔离、回复解析、落地校验、超时、并发、HTTP 错误、座位存档
```

`demo/demo_ai_players.py` 自带一个本地桩模型服务（实现 `/v1/chat/completions`，按剧本回复），不需要 API Key；把 `WEREWOLF_LLM_*` 换成真实模型即可变成真 AI 对局。

控制台宿主（`python3 -m werewolf host`）里用一句话就能加 AI 玩家（“加一个AI玩家 老王 性格：激进” → `ai_seat_set`），并可用真实 Ollama 模型跑通“法官开阶段 → `bot_run_phase` → 狼人频道发言”的整条链路，见 [`client.md`](client.md) 与 [`ollama_live_report.md`](ollama_live_report.md)。

注意：夜间默认发言频道由频道拓扑决定——调用 `setup_channels` 后每人都有 `私-<玩家名>`，于是夜里非阵营玩家的 `default_say_channel` 是自己的私有频道（不会在夜里往 `public` 说话）；未建私有频道时村民的夜间默认频道仍是 `public`（v0.2.0 起的行为，有测试锁定）。
