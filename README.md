# Paw

Paw 是一个运行在终端里的本地 Agent harness：通过工具调用操作文件、终端和网页，通过 SQLite 持久化会话，支持 OpenAI / Anthropic / Azure 协议、流式输出、推理内容展示、会话恢复、Skills 和多模式。

当前代码基线是本地 `new_main` 分支。

## 环境

- Windows
- 项目内 Python 环境：`myvenv\Scripts\python.exe`（Python 3.13）
- 依赖见 `requirements.txt`

```powershell
.\myvenv\Scripts\python.exe -m pip install -r requirements.txt
```

## 配置

将 `config.example.yaml` 复制为仓库根目录的 `config.yaml`，再填写自己的模型和密钥。`config.yaml` 已被 Git 忽略，真实密钥不要提交。

```yaml
api:
  key: ""
  key_env: ANTHROPIC_AUTH_TOKEN
  url: https://open.bigmodel.cn/api/coding/paas/v4/chat/completions
  model: null
  style: auto
  temperature: 0.7
  max_tokens: 32768
  show_reasoning: false
  extra_body: {}
  effort:
    default: high
    levels:
      low: low
      high: high
      max: max

terminal:
  encoding: utf-8

tool_execution:
  timeout: 30.0
```

### 密钥

- `api.key_env` 非空时，只从该环境变量读取密钥，忽略 `api.key`；变量未设置或为空会在启动时明确报错，不回退到明文密钥。
- 未设置 `api.key_env` 时，依次读取 `api.key`、`OPENAI_API_KEY`。
- 用 `PAW_CONFIG_PATH` 可以指定另一份配置文件，不改变默认的仓库根目录配置位置。

### 模型协议

`api.style` 支持 `openai`、`anthropic`、`azure` 和 `auto`。`auto` 会按 URL 推断协议：包含 `anthropic` 或路径以 `/messages` 结尾时用 Anthropic，Azure 域名或 `/deployments/` 时用 Azure，其余用 OpenAI 兼容协议。

`temperature`、`max_tokens`、`extra_body` 都是请求默认值，`extra_body` 是原样并入请求体的厂商私有字段。服务端报告 usage 时，token 估算会按真实用量校准。

模型请求遇到连接失败、超时、429 或 5xx 时最多重试 5 次，重试前按有界指数退避等待：约 0.5、1、2、4、8 秒，每次带 10% 抖动，单次最长等待 10 秒。429 带有 10 秒内的 `Retry-After` 时优先按服务端要求等待。等待期间终端显示 `↻ 正在重试模型请求（1/5） · 3s` 的倒计时，随后显示正在重试的请求；恢复并开始输出或最终失败后收起为 `↻ 已重试模型请求（1/5）`，用户中断时显示 `↻ 模型请求重试已取消`。401/403、普通 400、上下文超长以及 200 响应后的解析或流式错误不在这个重试范围内。

### 上下文窗口

`system.chunk_size` 设置主上下文的 token 预算，默认 `64000`，`/context` 的用量和剩余空间按它计算。它是本地的容量判断值，不会改变模型接口本身的上下文上限；设置得比模型实际窗口更大时，模型仍会按自己的上限截断或拒绝请求。

### 思考强度

`api.effort` 定义 `/effort` 可切换的档位：

```yaml
api:
  effort:
    default: high
    levels:
      low: low
      high: high
      max: max
```

- `levels` 的键是 Paw 中的档位名（忽略大小写和首尾空白，不能包含空白字符，`auto` 是保留名），值是实际发给接口的原始取值。合法取值取决于当前模型和接口，Paw 只检查本地配置结构，不推断厂商是否支持某个取值。
- `default` 可选，必须是 `levels` 里的档位名。省略 `default` 时，未切换档位的新会话不发送强度参数；整个 `api.effort` 不配置时也不发送，`/effort` 会提示尚未配置。
- OpenAI / Azure 协议把档位值放入请求体的 `reasoning_effort`，Anthropic 协议放入 `output_config.effort`。档位值会覆盖 `extra_body` 里的同名字段；如果接口还有优先级更高的思考开关（例如 DeepSeek 的 `thinking.type`），不要同时在 `extra_body` 里设置它，否则 `/effort` 可能不生效。
- 档位只作用于主对话请求（包括同一轮里的工具调用），不影响压缩摘要、网页摘要和上下文分支等辅助请求。
- 档位和 `api.max_tokens` 相互独立：思考 token 也计入输出上限，高强度档位可能需要同时调大 `max_tokens`。`show_reasoning` 只影响思考在终端里的展示方式，和档位无关。

默认只在单行显示思考状态：思考期间星标旋转并显示 `Thinking…`，结束后收起为 `✻ Thought for 2s`，不显示思考正文。把 `api.show_reasoning` 设为 `true` 才会逐字显示思考内容；该开关只影响终端显示，不改变请求参数或模型实际进行的思考。实际展示过的思考随助手语块保存，恢复或重绘时按当时的折叠或展开样式还原，但不进入后续模型上下文。

`/effort` 查看当前档位、来源和可选档位；`/effort <档位名>` 切换当前会话使用的档位；`/effort auto` 清除会话选择，回到配置默认值（没有默认值时即接口默认）。切换自动随会话保存，恢复会话时沿用；`/new` 和 `/clear` 开始的新会话使用配置默认值。如果会话保存的档位已从当前配置中删除，恢复时会提示，并改用配置默认值或接口默认值。

### 对话模式

`modes` 用于在配置中定义额外的对话模式：

```yaml
modes:
  coding:
    prompt: |
      你是一名专业软件工程师……
    replace_persona: true
```

- 不配置 `modes` 或留空时只有内置的 `default`，使用默认 Paw 角色。`default` 始终存在，不能在 `modes` 中重定义。
- 每个自定义模式必须有非空的 `prompt`；`replace_persona` 可选，默认为 `false`。
- `replace_persona: false` 表示追加模式：系统提示词由固定运行层、默认 Paw 角色、该模式的 `prompt` 和 Skill 清单组成。
- `replace_persona: true` 表示替换模式：系统提示词由固定运行层、该模式的 `prompt` 和 Skill 清单组成，不再包含默认 Paw 角色。
- 固定运行层包含工作目录、终端状态、工具调用约定以及文件/终端工具的使用方式，由程序自动提供。模式只决定角色层，不改变可用工具。
- 配置在启动时读取，模式名忽略大小写和首尾空白。空提示词、未知字段、非布尔 `replace_persona` 等配置错误会直接报错并停止启动。

`config.example.yaml` 包含 `coding`、`chatting`、`learning` 三个示例模式；没有写进自己的配置时不会存在。`replace_persona` 只替换默认角色层，运行信息与 Skill 清单始终保留。

## 启动

在仓库根目录执行：

```powershell
.\myvenv\Scripts\python.exe .\paw.py .\
```

也可以传入其他工作目录：

```powershell
.\myvenv\Scripts\python.exe .\paw.py D:\path\to\workspace
```

启动参数：

- `--minimal` / `-m`：极简界面。
- `--resume`：恢复最近一次保存的会话。
- `--resume <会话ID或唯一前缀>`：恢复指定会话。

默认启动一个全新的会话；不指定 `--resume` 时不会自动载入旧会话。`--resume` 启动后仍可用命令切换。

## 使用

直接输入文字即可开始对话。空输入会被忽略，不会追加用户消息，也不会发起模型请求。以 `/` 开头的输入是命令，`exit`、`quit`、`bye` 以及对应的 `/exit`、`/quit`、`/bye` 退出。

| 命令 | 作用 |
|---|---|
| `/help` | 显示命令帮助 |
| `/status` | 显示当前会话、工作目录、模型、模式、思考强度、上下文占用和活动语块数量 |
| `/clear`、`/new` | 保存当前会话，然后开始新会话并清屏；两者等价 |
| `/sessions` | 列出已保存的会话（`*` 表示当前会话） |
| `/resume <ID或唯一前缀>` | 保存当前会话并载入指定会话 |
| `/delete-session <ID或唯一前缀>` | 删除会话；删除当前会话后回到新会话 |
| `/rename <新标题>` | 重命名当前会话 |
| `/mode [模式]` | 查看或切换已配置的对话模式；列表会标明每个模式是附加还是替换默认角色 |
| `/effort [档位名\|auto]` | 查看或切换当前会话的思考强度档位；`auto` 清除会话选择 |
| `/retry [轮次]` | 重试指定轮次（从 0 开始），默认重试最后一轮 |
| `/chunks` | 查看当前语块和上下文视图（调试） |
| `/messages` | 查看发给模型的完整消息列表（调试） |
| `/edit` | 进入对话历史编辑界面；退出后清屏并重绘历史 |
| `/context` | 按类别估算当前上下文占用（系统提示词、工具定义、技能、对话、工具结果） |
| `/context auto-edit` | 进入隔离分支，让模型自动整理当前上下文 |
| `/context stats` | 查看上下文编辑统计 |
| `/compact [说明]` | 生成一次上下文摘要；后续模型从摘要继续，摘要前的消息不再发送 |

`/compact` 使用当前模型生成一次纯文本摘要，摘要请求不携带工具定义，不能执行工具。摘要保存为新的 `compact_summary` 语块，同时作为当前活动上下文的起点；更早的语块仍保留在会话中用于查看和恢复，但不再计入模型上下文。`/compact` 后可跟一段说明，指定摘要应重点关注的内容。

`/compact` 与 `/context auto-edit` 是两条独立路径：前者一次性生成摘要并切换模型可见上下文；后者进入分支，让模型查看、压缩或改写现有语块。压缩摘要语块本身不参与手工编辑或分支编辑，避免删除它后更早的历史重新生效。

### 文件工具

- `read_file`：读取工作区内的 UTF-8 文本，返回带行号的内容；支持 `offset` / `limit`，输出过长时给出 `PARTIAL view` 提示。
- `create_file`：新建文件并自动创建父目录；路径已存在时失败，不覆盖已有文件或目录。
- `edit_file`：在当前文件内容上做精确字符串替换；默认要求唯一匹配，也支持 `replace_all`。匹配失败或匹配不唯一时不写入。
- `glob`：按标准 glob 模式查找文件和目录，支持 `**`；结果最多返回前 100 条并提示截断。
- `grep`：按正则表达式搜索文件内容，可用 `include` 按 glob 过滤文件、用 `case_sensitive` 控制大小写；结果最多返回前 100 条并提示截断。

文件工具只处理工作区内的路径。删除文件或目录交给终端命令。编辑会保留常见的 LF / CRLF 换行以及 UTF-8 BOM。

### 会话与断点恢复

会话会自动保存到 `~/.paw/sessions/sessions.sqlite3`。每轮用户输入、助手回复、工具结果、编辑操作、模式切换、思考强度切换和上下文修改后都会落盘；退出或输入结束时再次保存。

会话记录包含标题、工作目录、模型、模式、思考强度档位、消息数量、轮次数和完整语块快照。启动时使用 `--resume` 或在会话中用 `/resume` 可恢复上下文、模型、模式、思考强度档位和 Todo 计划。终端会话本身不会被恢复，载入旧会话或开始新会话时会关闭运行中的命令。

恢复、编辑、重试或压缩后的历史重绘沿用运行中的消息、思考与工具结果格式；系统提示词只属于模型上下文，不重绘；内部提醒只显示 `↳ 上下文注入 · 来源` 一行，不展开正文。

恢复会话时沿用快照中保存的模式名、系统提示词和语块内容，不按当前配置重建提示词；终端状态和技能清单保持保存时的快照，只有开始新会话或切换模式时才会重新生成（旧会话快照中已有的时间文本也原样保留）。如果会话记录的模式已从当前配置中删除，会明确提示并继续沿用会话保存的系统提示词，可用 `/mode <模式名>` 切换；没有系统提示词快照时才改用 `default`。在旧会话中重新执行 `/mode <同名模式>` 会按当前配置重新生成系统提示词；`/new` 或 `/clear` 遇到已删除的模式时会提示并改用 `default`。

如果会话保存的思考强度档位已从当前配置中删除，恢复旧会话时会明确提示，并改用配置默认档位；配置也没有默认档位时使用接口默认（不发送强度参数）。`/new` 或 `/clear` 开始的新会话始终使用配置默认档位。

### 上下文提醒

每次主对话请求前（包括同一轮的工具调用），Paw 依次检查所有子提醒，满足触发条件的都会追加为独立的 `reminder` 语块。提醒发送时以 `<system-reminder>` 包装成 user 角色消息，位于当前真实用户消息或工具结果之后；不修改系统提示词和已有前缀，并随会话持久化。恢复、重试或压缩后根据已保存的历史重新判断。提醒不计入用户轮次。

终端只显示提醒来源行 `↳ 上下文注入 · time-context`，不展开提醒正文；运行中追加和恢复重绘使用同一行样式。

当前子提醒：

- 时间（`time-context`）：首次请求或距上一次时间读数达到默认 10 分钟时追加，记录带时区偏移的本地时间、时区偏移和经过时长。新回合第一步测量距上一条模型可见消息的时长；同一轮工具循环的后续步骤测量距上一次时间读数的时长。
- 工作区指令（`agents-md`）：从工作目录读取根目录 `AGENTS.md`。新会话首次请求时注入完整内容；文件更改后追加新的完整内容并说明取代旧指令；文件删除后告知旧指令不再生效。压缩遮住最近一次指令提醒后，下次请求会重新注入当前文件。
- 工具变化（`tool-list-changes`）：首次请求只建立内存基线，不向模型追加清单；之后当前启用的工具发生增删，或同名工具的定义、描述变化时，追加新增、移除、定义变更的工具名称。不在每次请求重复清单。
- 系统触发（`system-trigger`）：供系统侧事件（如未来的定时器）使用。运行中的 `paw.reminders.trigger("提示内容")` 会把提示排入队列，在下一次模型请求前追加一次。

工具定义仍以请求的 `tools` 字段为权威，每次发送当前启用的完整定义；`tool-list-changes` 只是帮助模型注意到变化，不替代工具定义。

提醒正文不会写进真实用户消息。程序在语块元数据中记录来源或内容指纹，供后续判断、恢复和压缩后重检；这些元数据不发送给模型。新增子提醒通过提醒管理器的注册接口接入，每次请求独立判断并追加。

会话中的旧语块不会因 `/compact` 被删除；恢复会话时仍会加载完整的语块历史，但模型只看到系统提示词、最近一次压缩摘要及其之后的对话。摘要之前的消息不参与 `/context` 的占用统计，也不能通过 `/retry` 重试。

会话历史只在当前会话上下文中使用。Paw 不包含自动记忆、Embedding 检索或回忆意图判断，也不会把其他会话的内容悄悄注入系统提示词。需要过往信息时，由模型自行调用基础工具查找它能访问到的文件和资料；持久化的会话记录只用于显式恢复。

### 工具执行与中断

工具通过注册表统一调用：

- 同步工具在工作线程中执行，协程工具在当前事件循环执行，两者都有 `tool_execution.timeout` 秒超时保护。
- 单个工具超时、参数错误或异常会作为错误结果返回给模型，不会拖住主循环。
- 生成过程中按 `Ctrl+C` 会停止当前轮：保留已生成的文本、移除未执行的工具调用、保存会话并回到输入提示；空闲时按 `Ctrl+C` 取消当前输入，不退出程序。
- 同步工具超时后 Python 无法强制终止已经在工作线程中运行的函数；超时只保证 harness 及时恢复响应，线程会运行到自己的函数返回。
- 模型返回的工具参数不是合法 JSON 时，仍会为该调用补齐错误结果，避免留下没有结果的 `tool_calls`。

### Skill

技能目录为 `~/.paw/skills/<目录名>/`，目录中应有 `SKILL.md`（YAML frontmatter 可包含 `name` 和 `description`），可选 `reference.md`、`examples.md` 和 `scripts/`。

系统提示词会自动列出可用技能。模型通过 `load_skill` 读取技能说明，通过 `run_skill_script` 执行技能脚本。脚本仅允许技能内 `scripts/` 下的 `.py`、`.sh`、`.bat`、`.ps1`、`.js`，拒绝绝对路径和路径穿越；非零退出码和超时会返回明确错误。

## 终端会话

每条 `run_command` 都在独立进程中执行，默认工作目录是当前工作区，也可以用 `workdir` 指定其他已存在目录。命令在 `yield_time_ms` 内结束就直接返回输出和退出码；仍在运行时返回 `session_id`，后续用 `write_stdin(session_id, chars="", yield_time_ms=...)` 等待新增输出，或用非空 `chars` 写入标准输入。`interrupt_command(session_id)` 用于停止指定命令。

输出按调用交付：终端不会生成常驻的“当前终端屏幕”语块，命令输出只作为对应工具结果进入上下文。每次结果只包含自上次读取以来新产生的输出，并有输出 token 预算与明确的截断提示；输出超过 `max_output_tokens`（默认 10000，最高 30000）时保留头尾并标注原文 token 数。命令的 `yield_time_ms` 只决定工具本次等待多久，不会终止命令；`write_stdin` 的空字符轮询默认等待 5 秒，写入输入时默认等待 250 毫秒。

切换工作目录、切换会话或退出程序时会关闭运行中的终端会话。`cd` 不跨调用保留；需要指定目录时使用 `workdir`。终端输出按 `terminal.encoding`（默认 `utf-8`）解码。

## 项目结构

```
paw.py                 终端入口、主循环、命令与会话接线
ui.py                  终端界面、输出格式、推理内容和历史重绘
call.py                兼容旧接口的模型调用门面
core/providers/        OpenAI、Anthropic、Azure 协议适配
core/llm.py            模型调用入口、参数组装与 usage 校准
core/tokens.py         中英文 token 估算与校准
config_utils.py        配置读取辅助（密钥来源解析）
session_store.py       SQLite 会话仓库
tool_runtime.py        工具异步执行与超时
tools.py               文件、终端、Skill、Todo 等工具
tool_definitions.py    工具 schema 与注册
tool_registry.py       工具注册表
terminal.py            终端会话管理、增量输出与中断
chunk_system.py        语块、上下文导出与快照恢复
reminders.py           请求前上下文提醒管理器与子提醒
compaction.py          一次性上下文摘要请求与摘要消息包装
mode_prompts.py        配置化对话模式注册表与校验
prompts.py             固定运行层、默认 Paw 角色层与命令帮助
web_tools.py           Web 搜索与网页阅读
branch_executor.py     上下文自动/手动编辑
context_branch.py      上下文编辑分支
context_skills.md      上下文编辑技能说明
tests/                 单元测试与回环模型服务集成测试
```

## 测试

```powershell
.\myvenv\Scripts\python.exe -m compileall -q .
.\myvenv\Scripts\python.exe -m unittest discover -s tests -t . -v
```

测试不访问真实模型服务，使用临时 HOME、临时会话库和只监听本机回环地址的脚本化模型服务；覆盖协议适配、流式推理与工具调用、会话保存/恢复/删除、上下文压缩、模式、重试与继续、工具超时、文件工具、终端会话、Skills 等。

## 已知边界

- Anthropic 适配当前处理文本消息、`tool_use` 和 `tool_result`，不包含图片/多模态内容块。
- 模型的推理内容只在终端中显示，不写入会话上下文。
- 流式输出中途失败时，当前门面会返回明确错误；尚未保存的已输出片段不会补成完整回复。
