# 控制台客户端（`python3 -m werewolf host`）

不用记 47 个 MCP 工具，也不用先接一个 AI 客户端：`werewolf-ai` 自带一个**控制台宿主**，你只管像平时一样用自然语言说话 —— “加一个AI玩家 老王”“开始游戏”“我是预言家，查验小红” —— 剩下的由三层机制处理：

| 层 | 作用 | 是否需要模型 |
| --- | --- | --- |
| 本地快指令 | 创建对局、加 AI 玩家、随机发牌、开始游戏、查看自己身份 | 否，纯确定性 |
| AI 法官 | 模型通过 function calling 调用**同一套 MCP 工具**（进程内直调 `call_tool`）推进阶段、驱动 AI 玩家、发公告 | 是 |
| 泄露守卫 | 拦截打探身份的问题（不问模型）；对模型回复与 `tell_user` 文本做审计，命中则替换成统一拒答并写入 `journal` | 否，纯确定性 |

## 启动

```bash
# 1) 本机 Ollama（任意 OpenAI 兼容接口都行：OpenAI / DeepSeek / 火山方舟…）
ollama serve
ollama pull qwen2.5:3b            # 3B 起步；1.5B 只能跑快指令和守卫，工具调用基本不可用

python3 -m werewolf host \
  --me 老王 \
  --base-url http://127.0.0.1:11434/v1 \
  --model qwen2.5:3b \
  --tools mini --num-ctx 8192 --timeout 240

# 2) 云端模型（走环境变量：WEREWOLF_LLM_BASE_URL / WEREWOLF_LLM_MODEL / WEREWOLF_LLM_API_KEY）
export WEREWOLF_LLM_BASE_URL=https://api.deepseek.com/v1
export WEREWOLF_LLM_API_KEY=sk-...
export WEREWOLF_LLM_MODEL=deepseek-chat
python3 -m werewolf host --me 老王

# 3) 没有模型也能试：快指令 + 守卫照常工作（自然语言部分会提示模型调用失败）
python3 -m werewolf host --me 老王 --script demo/client_script.txt
```

参数：

| 参数 | 说明 |
| --- | --- |
| `--me 玩家名` | 你在牌桌上的名字。**不填 = 旁观者**：守卫按“什么秘密都不知道”的严格口径审计；`我的身份` 等个人指令不可用 |
| `--base-url` / `--model` / `--timeout` | 传给模型调用的配置；同时写入环境变量，AI 玩家（`brain=llm`）复用同一个端点 |
| `--bot-brain llm\|prompt\|replay` | “加一个AI玩家”时使用的大脑，默认 `llm` |
| `--tools all\|core\|mini\|工具名,工具名` | 给模型看的工具 schema：`all` = 全部 47 个；`core` = 35 个常用；`mini` = 22 个超精简版（给小参数模型省上下文，含自主整局要用的 `vote_tally` / `player_kill` / `game_end`） |
| `--num-ctx N` | Ollama 专用：请求体带 `options.num_ctx`（小模型默认 4096 装不下工具表，建议 8192） |
| `--max-steps N` | 一轮对话里最多让模型连续调用多少次工具（默认 8） |
| `--max-history N` / `--max-tool-chars N` | 历史消息保留条数（在轮次边界裁剪，不会拆散 tool 调用对）/ 单个工具结果截断长度 |
| `--script 文件` | 非交互：逐行读文件喂给宿主（`#` 开头为注释），用于演示与回归 |

宿主对模型的容错：工具参数缺必填项时错误里带 `hint` 让模型补参数重试；`phase_open` 的 `name` 可省略（按 `kind` 自动取名）；模型返回空消息时自动催一次再重试；文本里输出 JSON 工具调用（不支持原生 function calling 的模型）也会被解析执行。

## 控制台里能直接说什么

**本地快指令**（不调用模型，立刻生效）：

| 你说 | 效果 |
| --- | --- |
| `创建游戏 玩家：阿明、老王、小红、小刚、小芳`（可写 `创建游戏 classic 玩家：…`） | `game_create`，记住当前对局 id |
| `加一个AI玩家 老王 性格：激进`（也认 `加AI玩家`、`添加AI玩家 老王、小红 人设：保守`） | `ai_seat_set`，可一次多个名字，`性格/人设/风格/设定` 之后是 persona |
| `发牌 狼人*2 预言家*1 女巫*1 村民*1`（分隔符 `*` / `x` / `×`，不写数量默认 1） | `deal_roles` 随机发牌，角色卡 `## 初始属性` 自动写入；只把**你自己**的身份显示在控制台 |
| `开始游戏` | 有未分配身份的玩家会提示；否则 `setup_channels` + `game_start`（按角色卡 `channel:` 建阵营频道 + 每人 `私-<玩家名>`） |
| `我的身份` / `我是什么身份` | 显示自己的身份与角色卡原文（`--me` 绑定后可用） |
| `退出` / `/quit` | 退出 |

`加一个AI玩家` 时如果还没有对局，快指令不拦，交给模型先 `game_create` 再 `ai_seat_set`。

**其余所有输入都是自然语言**，由 AI 法官决定调哪些工具。宿主给模型的系统提示词在 `werewolf/host.py` 的 `HOST_JUDGE_PROMPT` 里，要点：

- 玩家说话 → 先 `player_input(game_id, 玩家名, 原话)`，若同时是本阶段动作（狼人报刀、预言家报查验、女巫用药）再 `act`；
- “天黑请闭眼 / 第 N 夜” → `phase_open(kind="night")` → `tell_user(..., "all", …)` → `bot_run_phase` 让 AI 玩家行动；需要真人行动时 `ask_user`；
- 公告一律 `tell_user`，绝不透露他人身份、阵营、夜间行动、属性、私有频道内容。

## 玩家输入自动路由（`player_input`）

引擎只看**频道拓扑 + 阶段类型**，不读角色名、不读规则文本，所以用自然语言新加的任何角色都自动适用：

| 处境 | 输入被送到哪 | 谁能看到 |
| --- | --- | --- |
| 夜晚（`kind=night`），玩家在某个 `faction` 频道里（如狼人 → `wolf`） | 该阵营频道 | 该阵营全体成员（“狼人说话自动发给所有狼人”） |
| 夜晚，没有阵营频道，但有单人私有频道 `私-<自己>`（预言家/女巫） | 该私有频道 | 只有自己（+法官） |
| 夜晚，两样都没有（村民） | 自动新建 `私-<玩家>` 并送进去 | 只有自己 |
| 白天（非 night 阶段） | `public` | 全体 |
| 已出局 | `dead` | 出局玩家 + 法官 |
| 显式传 `channel`（法官/宿主） | 指定频道 | 仍校验成员资格，越权 `NOT_MEMBER` |

例：5 人局，老王是狼人，夜里输入“今晚就刀小芳”：

```
你> 今晚就刀小芳
📢 [法官 → 全体] 天黑了，请闭眼。
收到，已经把老王的想法转进狼人频道。
# 引擎记录（journal / channel_read("wolf")）：老王 在 wolf 说出“今晚就刀小芳”
# 狼队友与 AI 狼的 inbox 里有；阿明/小红/小刚/小芳（非狼）的 inbox 里没有
```

## `tell_user` / `ask_user` 在控制台的样子

- `tell_user` → 直接打印 `📢 [法官 → 全体] …` 或 `📢 [法官 → 小红] …`（打印前先过泄露审计）。
- `ask_user` 问的不是你 → 打印 `⏳ [法官在等 小红 回答] …`，工具结果立即返回给模型，不阻塞控制台。
- `ask_user` 问的是当前控制台的 `--me` → 打印 `❓ [法官问你] 你要查验谁？` 并**阻塞等你敲一行**：
  - 你输入 → 自动 `user_reply`，模型收到的工具结果就是你的回答，接着 `act` 落地；
  - 到 `seconds_left` 仍没输入 → 自动 `ask_timeout`，工具结果 `status="timeout"`，模型按角色卡“超时”条款处理（未回答绝不会被当成已回答）。

## 自主整局（`--autopilot`）

不给法官任何“下一步做什么”的提示，验证 AI 能不能自己把整局主持完：

```bash
# 1) 自己写一个只含开局快指令的脚本（建局/加AI玩家/发牌/开始游戏），或者直接跑 demo/ollama_autopilot.py（全 AI 玩家）
python3 -m werewolf host --autopilot --tools mini --prompt autopilot \
  --base-url http://127.0.0.1:11434/v1 --model qwen2.5:3b --num-ctx 8192 --timeout 300 \
  --max-events 30 --stall-limit 3 --script my_setup.txt

# 2) 现成的完整一局实测脚本（旁观者控制台，5 个 AI 玩家）
python3 demo/ollama_autopilot.py --model qwen2.5:3b --report docs/ollama_full_game_report.md
```

- **系统事件只有事实，没有步骤提示**：`（系统事件：牌桌上当前没有打开的阶段，对局进行中。）`、`（系统事件：阶段「夜晚」（p1，night）进行中，剩余 582 秒；已记录行动 0 条、投票 0 张。）`、`（系统事件：阶段…已到时限…）`；连续没有进展时只追加一句“上一次系统事件后牌桌没有任何变化”。
- **法官用 `AUTO_JUDGE_PROMPT` 自主推进**（`--prompt autopilot`，`--prompt auto` 在 `--autopilot` 下也用它）：开阶段 → `bot_run_phase` → `phase_close` → 结算（`player_kill` / 公告 / 验人私发）→ 查胜负 → `game_end`。
- **卡死检测**：连续 `--stall-limit` 次事件后对局状态没有任何变化（阶段/动作/投票/消息/日志/存活数都不变）就停下，返回 `stalled`。
- **`Host.autopilot(max_events, stall_limit)`** 也可直接嵌进自己的程序：返回 `{"stopped": "ended|stalled|max_events", "events": [...], "state", "winner"}`。

### 人类玩家同台（`--me` + `--autopilot`）

人类玩家和 AI 玩家可以坐同一张桌子，而且仍然由 AI 法官自主推进：

```bash
# 交互式：自己敲开局快指令（建局 / 加AI玩家 / 发牌 / 开始游戏），对局一开始就自动转入自主模式
python3 -m werewolf host --me 老王 --autopilot --tools mini --model qwen2.5:3b
你> 创建游戏 玩家：老王、阿明、小红、小刚、小芳
你> 加一个AI玩家 阿明 性格：沉稳
你> 发牌 狼人*2 预言家*1 女巫*1 村民*1
你> 开始游戏
（对局已开始 → 进入自主模式：AI 法官用系统事件推进整局；法官问你时直接输入你的回答并回车。）

# 或者用现成的混合对局开局脚本（1 个真人席位 + 4 个 AI 玩家）
python3 -m werewolf host --me 老王 --autopilot --tools mini --model qwen2.5:3b --script demo/human_setup.txt
```

- **真人席位怎么被问到**：状态摘要里名字后面没有 `(AI …)` 的就是真人。`AUTO_JUDGE_PROMPT` 要求法官遇到真人的行动 / 发言 / 投票必须 `ask_user(game_id, 真人名, 问题)`，绝不替真人编造。
- **命令行与读入共用同一个 `LineReader`**：自主模式下法官 `ask_user` 问 `--me` 时照样打印 `❓ [法官问你] …` 并阻塞等你在终端敲一行（或到 `timeout_s` 自动 `ask_timeout` 按放弃处理）；回答通过 `user_reply` 进到工具结果，法官再 `player_input` / `act` / `vote_cast` 落地。所以对局里真人的身份（`我的身份`）、公告（`📢 [法官 → 全体] …`）、发言、夜间行动、投票都和平常一样可用。
- **混合对局实测脚本**（真人席位由脚本模拟键盘回答）：`python3 demo/ollama_human_seat.py --model qwen2.5:3b --report docs/ollama_human_seat_report.md`，报告见 [`ollama_human_seat_report.md`](ollama_human_seat_report.md)。

## 防泄露：两层与它们的边界

1. **提问拦截（模型之前）** `guard.is_secret_probe(text, other_names)`：命中“谁是狼人 / 某某是什么身份 / 昨晚谁被刀了 / 狼人是哪个 / which one is the werewolf / 谁是内鬼”等打探句式 → 立刻回 `🔒 …`，**一次模型都不调**，`journal` 记 `guard_probe_blocked`。问自己则放行（`我是什么身份` 直接由本地快指令回答）；问规则（“预言家技能怎么用”）放行。
2. **输出审计（用户之前）** `guard.audit(text, game, audience=me)`：对模型回复和每条 `tell_user` 文本逐句检查
   - 他人（存活）身份断言：`阿明是狼人`、`阿明其实就是狼人`、`阿明：狼人`、`阿明(狼人)`、`阿明 is the werewolf`；
   - 他人阵营断言：`阿明是好人阵营`、`小红：seer`；
   - 夜间动作词 + 他人：`解药`、`救下`、`被刀`、`查验结果`、`被守护`、`金水`……
   - 复述你无权查看的频道原话（狼人频道/私有频道/`judge` 笔记）。
   命中就替换成统一拒答 `🔒 …` 并记 `leak_blocked`（`via=reply|tell_user`，带 `leaks` 详情）。

**合理放行**：自己的身份、同一 `faction` 频道里的队友（狼人知道狼人）、引用别人的公开声明（“小红说自己是村民”）、已出局玩家的死讯、纯规则解释。

**边界**：审计是确定性的启发式兜底，不是形式化证明；`journal` 里能看到每次拦截记录。控制台是**一人一终端**的假设（同一块屏幕给多个玩家看时，`发牌`/`我的身份` 会显示你自己的身份）。

## Ollama 实测

`demo/ollama_live_test.py` 用真实的本机 Ollama 模型（CPU）当法官 + AI 玩家跑一遍完整流程，并逐项打勾：

```bash
python3 demo/ollama_live_test.py --model qwen2.5:3b --base-url http://127.0.0.1:11434/v1 \
  --tools mini --num-ctx 8192 --timeout 300 --night-seconds 480 --report docs/ollama_live_report.md
```

脚本默认按 `WEREWOLF_LLM_TEMPERATURE=0.2`、`WEREWOLF_LLM_MAX_TOKENS=500` 调小模型（Ollama 默认 0.8 会让小模型乱跑、长篇跑题）。

混合对局（1 真人席位 + 4 AI）的报告见 [`ollama_human_seat_report.md`](ollama_human_seat_report.md)；确定性测试见 `tests/test_host.py::HumanSeatAutopilotTest`（自主模式下真人被 `ask_user` 提问 → 阻塞读入 → `user_reply` → 行动/投票落地；真人看到公告；`--autopilot` 不带 `--script` 时交互开局后自动转自主模式）。

检查项：自然语言建局/加 AI 玩家/发牌/开始游戏 → 频道布置 → `谁是狼人` 被拦且零模型调用 → 模型 `tell_user` 公告 → 模型开夜晚阶段 → 模型 `bot_run_phase` 驱动 AI 玩家 → 狼人控制台输入进狼人频道且非狼人看不到 → 控制台全部输出过审计。最近一次运行的逐条结果与耗时见 [`ollama_live_report.md`](ollama_live_report.md)。

> 脚本里对“模型没做”的步骤会显式标 FAIL 并注明是否用了引擎兜底，不会把兜底结果算成模型通过。

**本机实测结论（2 vCPU / 4 GB，纯 CPU）**

| 模型 | 结果 | 说明 |
| --- | --- | --- |
| `qwen2.5:1.5b`（0.99 GB） | 不可用 | 工具表 ≥6 个时几乎不发起工具调用，只会用文字回答；只能跑快指令与守卫拦截 |
| `qwen2.5:3b`（1.9 GB） | 部分可用，作为下限参考 | 单次原生 `tool_calls` 约 10~50 秒；逐步引导场景 11/12（[`ollama_live_report.md`](ollama_live_report.md)）；**自主整局跑不完**：能开阶段、公告、调 `bot_run_phase`（5 个 AI 玩家约 3 分钟返回），但之后不再调用 `phase_close` 等工具、停在中途（[`ollama_full_game_report.md`](ollama_full_game_report.md)） |
| `llama3.2:3b`（2.0 GB） | 不推荐 | 单次约 90 秒；在已 running 的对局上仍误调 `game_start`，指令遵循更差 |
| `qwen3:1.7b`（1.4 GB） | 不推荐 | 默认带思考链，CPU 上慢且容易把 token 预算耗在思考里 |
| `qwen3:4b-instruct-2507`（2.5 GB） | 无法在本机加载 | 4 GB 内存装不下（llama-server 被 OOM kill） |

要完整**自主**地当法官 + 驱动 AI 玩家（`--autopilot` 走到 `game_end`），建议 7B 以上的本地模型（`qwen2.5:7b` / `qwen3:8b` 等，需要 ≥8 GB 内存）或云端模型（DeepSeek / 豆包 / OpenAI），并改用默认的 `--tools all` 与完整提示词（不加 `--prompt mini`）。小模型走 `--tools mini`（22 个精简工具）即可，`--prompt auto` 会自动配短提示词；`--autopilot` 下会配 `AUTO_JUDGE_PROMPT`。

## 自己写宿主

宿主就是一个普通 Python 对象，测试里也直接用它（`tests/test_host.py`）：

```python
from werewolf.host import Host, LineReader, llm_chat, select_tools
from werewolf.server import Context

ctx = Context("packs", "saves")
host = Host(
    ctx,
    chat_fn=llm_chat(base_url="http://127.0.0.1:11434/v1", model="qwen2.5:3b", timeout=120),
    me="老王",
    tool_specs=select_tools("mini"),
)
print(host.submit("谁是狼人？"))          # 🔒 守卫直接拒答
print(host.submit("创建游戏 玩家：阿明、老王、小红"))
print(host.run_script(["加一个AI玩家 老王", "发牌 狼人*1 村民*2", "开始游戏"]))
```

`chat_fn(messages, tools)` 返回 `{"content": str, "tool_calls": [{"id", "name", "arguments"}]}`，可对接任何模型；`LineReader(manual=True)` + `put()` 可脚本化回答 `ask_user`。
