# AI 法官狼人杀（werewolf-ai）

一个**规则写在自然语言里、由 AI 当法官、状态全靠 MCP 工具推进**的狼人杀后端。

- 引擎（`werewolf/`）只做“牌桌”：玩家、玩家属性（property）、频道、计时阶段、加权投票、日志。**不写死任何角色、技能或胜负条件。**
- 规则包（`packs/`）是纯 Markdown：`pack.md` 写流程与胜负，`roles/*.md` 每个角色一张自然语言卡。
- AI 法官通过 MCP 工具读规则、分配身份、开计时阶段、收发频道消息、改属性、计票、结算。**加角色 / 改规则 = 写一段话**，不用改代码。
- **AI 玩家**：把玩家配置成 AI 座位（`ai_seat_set`），服务端按该玩家的安全视角拼好提示词，调用大模型（OpenAI 兼容接口）或交给你扮演，把它回的 JSON 落地成发言 / 私聊 / 行动 / 投票，同样受阶段截止时间约束。
- **控制台客户端**：`python3 -m werewolf host` 直接说人话——“加一个AI玩家 老王”“开始游戏”“今晚就刀小芳”；本地快指令、AI 法官（function calling）、防泄露守卫三层协作，玩家的话自动进正确频道（夜里狼人的话自动发给所有狼）。
- **自主整局**：`--autopilot` 模式下宿主不再逐步提示，只发中性系统事件（没有打开的阶段 / 阶段到时限），AI 法官按 `AUTO_JUDGE_PROMPT` 自行开阶段、驱动 AI 玩家、结算出局与投票，直到 `game_end`。
- **人类玩家同台**：`--me 老王 --autopilot` 时真人席位和 AI 玩家可以混合坐一桌；不带 `--script` 时先交互输入开局快指令，对局 running 后自动进入自主模式；AI 法官遇到真人必须 `ask_user`，终端阻塞等真人敲一行回答（`user_reply` → `act`/`vote_cast` 落地），超时按放弃处理。

```
packs/classic/pack.md            ← 规则（人类语言）
packs/classic/roles/女巫.md       ← 角色卡（人类语言，含“## 初始属性”）
werewolf/server.py               ← MCP stdio 服务（47 个工具，零第三方依赖）
werewolf/engine.py               ← 通用牌桌：属性 / 频道 / 计时 / 投票 / AI 座位 / 用户消息 / 输入自动路由
werewolf/bots.py · llm.py        ← AI 玩家：视角→提示词→大脑(llm/prompt/replay)→校验落地（llm 支持 tools）
werewolf/host.py · guard.py      ← 控制台宿主：本地快指令 + AI 法官工具循环 + 泄露守卫
demo/demo_game.py                ← 脚本化 AI 法官打完整一局（7 人，含自然语言新增角色）
demo/demo_ai_players.py          ← 7 名 AI 玩家整局（本地桩模型 + prompt 大脑 + 超时 + 并发）
demo/ollama_live_test.py         ← 用本机 Ollama 真模型跑一遍宿主 + AI 玩家 + 防泄露（实测脚本）
demo/ollama_autopilot.py         ← 自主整局：零人工提示，系统事件驱动 AI 法官打完整局（Ollama 实测脚本）
demo/ollama_human_seat.py        ← 混合对局：1 真人席位（模拟键盘回答 ask_user）+ 4 AI 玩家（Ollama 实测脚本）
demo/human_setup.txt             ← 混合对局开局快指令（--me 老王 + 4 个 AI 玩家）
```

## 快速开始

```bash
cd werewolf-ai
python3 demo/demo_game.py          # 纯法官演示（含自然语言新增角色、超时拒绝、加权投票）
python3 demo/demo_ai_players.py    # AI 玩家演示（llm 大脑走本地桩模型 + prompt 大脑 + 超时作废）
python3 -m unittest discover -s tests -p "test_*.py"   # 104 个测试（stdlib，无依赖）
python3 -m werewolf.server         # 以 MCP stdio 服务方式启动（一般由 AI 客户端拉起）
python3 -m werewolf host --me 老王 --base-url http://127.0.0.1:11434/v1 --model qwen2.5:3b --tools mini --num-ctx 8192   # 控制台客户端（接 Ollama / 任意 OpenAI 兼容接口）
python3 -m werewolf host --me 老王 --script demo/client_script.txt   # 无模型的脚本化演示
python3 -m werewolf host --autopilot --script demo/client_script.txt  # 自主模式：脚本里的快指令负责开局，之后只发系统事件让 AI 法官自主推进
python3 demo/ollama_autopilot.py --model qwen2.5:3b --report docs/ollama_full_game_report.md  # 全 AI 玩家、零人工提示的完整一局实测
python3 -m werewolf host --me 老王 --autopilot --script demo/human_setup.txt  # 人类玩家同台：交互/脚本开局 → 自主模式，法官 ask_user 时终端敲一行回答
python3 demo/ollama_human_seat.py --model qwen2.5:3b --report docs/ollama_human_seat_report.md  # 混合对局（1 真人席位 + 4 AI）实测
```

接入任何支持 MCP 的 AI 客户端（Claude Desktop / 豆包工作台 / 其它 Agent），配置：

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

`WEREWOLF_LLM_*` 只在用 `brain="llm"` 的 AI 玩家时需要（OpenAI / DeepSeek / 火山方舟豆包 / Ollama / 任意兼容网关都行），不配则用 `prompt` / `replay` 大脑。

启动后把 [`docs/judge_prompt.md`](docs/judge_prompt.md) 的内容作为系统提示词交给 AI，它就成了法官。

## 核心设计

### 1. 规则是数据，不是代码

`pack.md` 写流程、胜负、时长、平票处理；角色卡写技能、超时默认行为、初始属性。引擎完全不解析技能——法官读文字、自己判断、用工具落地。

角色卡只宽松识别两处“半人类语言”：

```markdown
---
name: 女巫
camp: 好人阵营
---
# 女巫
（自由文本：技能、限制、夜晚行动……）

## 超时
（超时未行动怎么处理，法官照做）

## 初始属性
- 解药: 1
- 毒药: 1
```

`## 初始属性` 在 `assign_roles` 时自动写进玩家属性；其它一切由法官用 `prop_set / prop_modify` 执行。

### 2. Property：玩家身上的一块万能便签

每个玩家都有 `properties`（任意键名、任意 JSON 值）和变更历史 `prop_history`：

- 引擎只认一个约定键：`vote_weight`（票权，所有玩家默认 1，投票工具自动读取）。
- 其它键全是角色语义：`解药`、`毒药`、`查验次数`、`已查验`（列表）、`被守护`、`同守同救`、`恋人`、`已开枪`、`煽动次数`……新角色需要什么就起什么名字，**不需要改 schema**。

```jsonc
// 女巫用解药：数字 -1
prop_modify(player="小丽", key="解药", op="add", value=-1)
// 预言家记录查验：列表追加
prop_modify(player="小红", key="已查验", op="append", value={"目标":"阿明","结果":"狼人"})
// 煽动者让某人票权 +1：改 vote_weight，投票自动按 2 票算
prop_modify(player="小红", key="vote_weight", op="add", value=1)
```

### 3. 用自然语言加角色 / 加规则（零代码）

- **加角色**：让 AI 调 `role_define(pack, role, text, camp)`，或直接往 `packs/<包>/roles/` 丢一个 `.md` 文件。立刻可被 `assign_roles` 使用。
- **加规则包**：`pack_define(name, text)`；前 matter 写 `extends: classic` 即继承经典包的全部角色，只写差异。
- 演示里的「煽动者」就是运行时用一段话写进去的：

```markdown
# 煽动者
你属于好人阵营。每局一次：夜里你可以煽动一名存活玩家（不能选自己）。
被煽动者次日白天票权 +1（把他的属性 vote_weight 加 1），当天投票结束后复原。
## 超时
规定时间内没有行动，视为放弃，煽动机会保留（煽动次数 不减）。
## 初始属性
- 煽动次数: 1
```

### 4. 操作时间限制（服务端强制）

- `phase_open(duration_s)` 开一个带截止时间的阶段，返回 `deadline` 与 `seconds_left`。
- 截止后 `act` / `vote_cast` 一律被拒绝，报 `LATE_ACTION` / `LATE_VOTE`，动作记入该阶段的 `late_actions`（不生效）。
- `phase_close` 返回 `acted / not_acted / voted / not_voted / late_actions`，法官据此套用角色卡的“超时”条款（空刀、放弃查验、不用药、弃票……）。
- 计时用服务端墙钟，不依赖 AI 自己守时。

### 5. 玩家交流：频道隔离

| 频道 | 类型 | 谁能说 / 谁能看到 |
| --- | --- | --- |
| `public` | public | 所有存活玩家公开 |
| `wolf` 等 | faction | 只有被加入的成员（如狼人） |
| `私-小红` | private | 只有该玩家一人（法官私发查验/刀口） |
| `dead` | dead | 只有出局玩家；出局玩家也只能在这里发言 |
| `judge` | judge | 仅法官记录，玩家永远读不到 |
| `dm:A&B` | private | `whisper` 自动建的双人私聊（双方须存活） |

- `say(channel, speaker, text)` 强制校验成员资格、存活状态；玩家写不进 `judge` 频道，死人写不进公开频道。
- `inbox(player)` 返回该玩家“该看到且未读过”的全部消息并推进已读游标——给真人玩家展示、或喂给扮演玩家的 AI 都行。
- 法官用 `speaker="法官"` 可以在任何频道说话。

### 6. 胜负与死亡

引擎不判断胜负：`player_kill` / `player_revive` 只改存活并维护 `dead` 频道，`end_game(winner, reason)` 结束。是否满足狼人胜 / 好人胜，由法官按 `pack.md` 的文字判断。

### 7. AI 玩家（AI seat）

角色逻辑全在角色卡里，所以 AI 玩家只需要「看到该看的 → 想 → 用 JSON 回话」：

```jsonc
{
  "say": [{"channel": "wolf", "text": "我建议刀阿强。"}, "我是好人，先听大家说。"],
  "whisper": {"to": "小丽", "text": "你信我吗？"},
  "act": {"text": "击杀阿强", "target": "阿强"},
  "vote": {"target": "老王"}
}
```

- **座位**：`ai_seat_set(game_id, player, brain="llm|prompt|replay", persona="激进冲锋，第一晚就敢定刀", ...)`；`ai_seat_set_many` 一次把所有人配成 AI（`personas` 逐人写性格）。
- **三种大脑**：`llm` 服务端调用 OpenAI 兼容 `/chat/completions` 自动落地；`prompt` 不调模型，`bot_prompt` 把提示词交给你（宿主 AI）扮演，`bot_apply` 提交；`replay` 按预设队列吐回复（离线演示 / 测试）。
- **安全视角**：`bot_view(player)` 只含该玩家自己的身份与属性、它可见的频道与消息、存活名单、阶段倒计时；没有 `judge` 频道、他人私有频道、他人属性。
- **一个调用驱动一个阶段**：`phase_open` 之后 `bot_run_phase(game_id, phase_id, players=[本阶段该行动的 AI 玩家])` —— 模型调用**并发**、落地**串行**，每个座位的时间预算 = `min(timeout_s, 阶段剩余 − 0.15s)`。
- **超时即无动作**：模型没在预算内回 → `status="TIMEOUT"`；回了但已过截止 → 整条回复作废（`LATE_REPLY`）；阶段已截止才调用 → `PHASE_EXPIRED`（连模型都不调）。法官照角色卡「超时」条款处理。
- 详见 [`docs/ai_players.md`](docs/ai_players.md)。

### 8. 人类用户的消息与输入

- `tell_user(game_id, users, msg)`：对某个玩家 / 一组玩家 / `"all"` 说话，进收件箱 `user_inbox`；`ask_user(game_id, user, prompt, timeout_s?)`：向某人提问，`user_reply` 回答，**到点自动 timeout，没回答不算已回答**。
- `player_input(game_id, player, text)`：玩家在客户端说的话由引擎**按频道拓扑 + 阶段类型**自动路由——夜里狼人进 `wolf`（所有狼人可见）、预言家/女巫进自己私有频道、村民自动建 `私-<自己>`；白天进 `public`；出局进 `dead`。不读角色名，自定义角色同样适用。
- `setup_channels(game_id)`：按角色卡 `channel:` 声明建阵营频道（经典包：`狼人.md` 写了 `channel: wolf`）+ 每人 `私-<玩家名>`；`deal_roles(game_id, {角色: 数量})` 随机发牌。
- 客户端宿主 `python3 -m werewolf host` 把这些串起来：快指令、`tell_user` 直接打印、`ask_user` 阻塞等你敲一行、`player_input` 自动落地；外加**泄露守卫**（打探身份的问题不问模型就拒答，模型回复与公告逐句审计，命中即替换并记 `journal`）。详见 [`docs/client.md`](docs/client.md)。

## MCP 工具（47 个）

| 分组 | 工具 |
| --- | --- |
| 规则包 | `pack_list` `pack_read` `pack_define` `role_define` |
| 对局 | `game_create` `game_list` `game_status` `assign_roles` `deal_roles` `setup_channels` `game_start` `game_end` `save_game` `load_game` |
| 计时阶段 | `phase_open` `phase_close` `phase_status` `act` |
| 交流 | `channel_create` `channel_list` `say` `inbox` `channel_read` `whisper` `player_input` |
| 用户消息 | `tell_user` `ask_user` `user_reply` `user_inbox` |
| 属性 | `prop_set` `prop_modify` `prop_get` `prop_history` |
| 投票 | `vote_cast` `vote_tally` |
| 生死与审计 | `player_kill` `player_revive` `journal` |
| AI 玩家 | `ai_seat_set` `ai_seat_set_many` `ai_seat_list` `ai_seat_remove` `bot_view` `bot_prompt` `bot_think` `bot_apply` `bot_run_phase` |

参数、返回值与错误码见 [`docs/mcp.md`](docs/mcp.md)。

## 目录

```
werewolf-ai/
├── werewolf/            # engine.py 牌桌 / packs.py 规则包 / bots.py + llm.py AI 玩家 / host.py 控制台宿主 / guard.py 泄露守卫 / server.py MCP 服务 / errors.py
├── packs/classic/       # 经典规则包：pack.md + roles/{狼人,预言家,女巫,猎人,村民}.md
├── docs/judge_prompt.md # AI 法官系统提示词模板
├── docs/mcp.md          # 工具参考
├── docs/ai_players.md   # AI 玩家：大脑 / 提示词 / 回复协议 / 超时 / 接入真实模型
├── docs/client.md       # 控制台客户端：快指令 / 输入路由 / tell_user·ask_user / 防泄露 / Ollama 实测
├── docs/ollama_live_report.md  # 本机 Ollama 实测记录（逐步引导场景）
├── docs/ollama_full_game_report.md  # 本机 Ollama 自主整局实测（零人工提示、系统事件驱动）
├── docs/ollama_human_seat_report.md  # 本机 Ollama 混合对局实测（1 真人席位 + 4 AI 玩家，自主模式）
├── demo/                # MCP 客户端 + 纯法官演示 + AI 玩家演示 + 控制台脚本 + Ollama 实测 / 自主整局脚本
└── tests/               # 引擎单测 + AI 玩家 + 用户 I/O / 守卫 + 宿主 + MCP 协议端到端（stdlib unittest，无依赖）
```

## 说明与边界

- 对局状态保存在 MCP 服务进程内存里；重启即失，需要留存请 `save_game`，之后 `load_game`（AI 座位配置与预设回复队列一并存档，API Key 不落盘）。
- 引擎只拒绝“越权/超时/状态不对”的操作，不做任何规则推理——**判决权 100% 在法官（AI）手里**，这是“自然语言改规则”的前提。
- 引擎只拒绝“越权/超时/状态不对”的操作，不做任何规则推理；泄露守卫是确定性启发式兜底（拦句式 + 审计断言），不是形式化证明，每次拦截都记在 `journal`（`guard_probe_blocked` / `leak_blocked`）。
- 最小测试环境：Python 3.10+，纯标准库。CI 覆盖 Ubuntu / Windows / macOS。
- License: [MIT](LICENSE)。
