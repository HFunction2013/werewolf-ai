# AI 法官狼人杀（werewolf-ai）

一个**规则写在自然语言里、由 AI 当法官、状态全靠 MCP 工具推进**的狼人杀后端。

- 引擎（`werewolf/`）只做“牌桌”：玩家、玩家属性（property）、频道、计时阶段、加权投票、日志。**不写死任何角色、技能或胜负条件。**
- 规则包（`packs/`）是纯 Markdown：`pack.md` 写流程与胜负，`roles/*.md` 每个角色一张自然语言卡。
- AI 法官通过 MCP 工具读规则、分配身份、开计时阶段、收发频道消息、改属性、计票、结算。**加角色 / 改规则 = 写一段话**，不用改代码。

```
packs/classic/pack.md            ← 规则（人类语言）
packs/classic/roles/女巫.md       ← 角色卡（人类语言，含“## 初始属性”）
werewolf/server.py               ← MCP stdio 服务（31 个工具，零第三方依赖）
werewolf/engine.py               ← 通用牌桌：属性 / 频道 / 计时 / 投票
demo/demo_game.py                ← 脚本化 AI 法官打完整一局（7 人，含自然语言新增角色）
```

## 快速开始

```bash
cd werewolf-ai
python3 demo/demo_game.py        # 看一局完整演示（含自然语言新增角色、超时拒绝、加权投票）
python3 tests/test_engine.py && python3 tests/test_protocol.py   # 19 个测试
python3 -m werewolf.server       # 以 MCP stdio 服务方式启动（一般由 AI 客户端拉起）
```

接入任何支持 MCP 的 AI 客户端（Claude Desktop / 豆包工作台 / 其它 Agent），配置：

```json
{
  "mcpServers": {
    "werewolf": {
      "command": "python3",
      "args": ["-m", "werewolf.server"],
      "env": { "WEREWOLF_HOME": "/绝对路径/werewolf-ai" }
    }
  }
}
```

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

## MCP 工具（31 个）

| 分组 | 工具 |
| --- | --- |
| 规则包 | `pack_list` `pack_read` `pack_define` `role_define` |
| 对局 | `game_create` `game_list` `game_status` `assign_roles` `game_start` `game_end` `save_game` `load_game` |
| 计时阶段 | `phase_open` `phase_close` `phase_status` `act` |
| 交流 | `channel_create` `channel_list` `say` `inbox` `channel_read` `whisper` |
| 属性 | `prop_set` `prop_modify` `prop_get` `prop_history` |
| 投票 | `vote_cast` `vote_tally` |
| 生死与审计 | `player_kill` `player_revive` `journal` |

参数、返回值与错误码见 [`docs/mcp.md`](docs/mcp.md)。

## 目录

```
werewolf-ai/
├── werewolf/            # engine.py 牌桌 / packs.py 规则包 / server.py MCP 服务 / errors.py
├── packs/classic/       # 经典规则包：pack.md + roles/{狼人,预言家,女巫,猎人,村民}.md
├── docs/judge_prompt.md # AI 法官系统提示词模板
├── docs/mcp.md          # 工具参考
├── demo/                # MCP 客户端 + 整局演示
└── tests/               # 引擎单测 + MCP 协议端到端测试（stdlib unittest，无依赖）
```

## 说明与边界

- 对局状态保存在 MCP 服务进程内存里；重启即失，需要留存请 `save_game`，之后 `load_game`。
- 引擎只拒绝“越权/超时/状态不对”的操作，不做任何规则推理——**判决权 100% 在法官（AI）手里**，这是“自然语言改规则”的前提。
- 最小测试环境：Python 3.10+，纯标准库。
