# Paw

Paw 是一个运行在终端里的本地 Agent harness：通过工具调用操作文件、终端和网页，通过 SQLite 持久化会话，支持 OpenAI / Anthropic / Azure 协议、流式输出、推理内容展示、会话恢复、Skills、多模式和受控的记忆召回。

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
  max_tokens: 8192
  show_reasoning: true
  extra_body: {}

recall:
  enabled: true
  threshold: 0.36

terminal:
  buffer_size: 24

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

直接输入文字即可开始对话。以 `/` 开头的输入是命令，`exit`、`quit`、`bye` 以及对应的 `/exit`、`/quit`、`/bye` 退出。

| 命令 | 作用 |
|---|---|
| `/help` | 显示命令帮助 |
| `/status` | 显示当前会话、工作目录、模型、模式、上下文占用和语块数量 |
| `/clear` | 保存当前会话，然后开始新会话并清空屏幕上的历史 |
| `/new` | 保存当前会话，然后开始新会话 |
| `/sessions` | 列出已保存的会话（`*` 表示当前会话） |
| `/load <ID或唯一前缀>` | 保存当前会话并载入指定会话 |
| `/delete-session <ID或唯一前缀>` | 删除会话；删除当前会话后回到新会话 |
| `/rename <新标题>` | 重命名当前会话 |
| `/save` | 立即保存当前会话 |
| `/mode [模式]` | 查看或切换对话模式：`default`、`coding`、`chatting`、`learning` |
| `/retry [轮次]` | 重试指定轮次（从 0 开始），默认重试最后一轮 |
| `/continue` | 让模型继续上一轮的回复，不重复已完成内容 |
| `/chunks` | 查看当前语块和上下文视图（调试） |
| `/messages` | 查看发给模型的完整消息列表（调试） |
| `/edit` | 进入对话历史编辑界面；退出后清屏并重绘历史 |
| `/memory` | 查看记忆系统状态 |
| `/memory edit` | 进入记忆管理界面 |
| `/context`、`/ctx` | 手动触发上下文编辑分支 |
| `/context stats` | 查看上下文管理统计 |

### 会话与断点恢复

会话会自动保存到 `~/.paw/sessions/sessions.sqlite3`。每轮用户输入、助手回复、工具结果、编辑操作、模式切换和上下文修改后都会落盘；退出或输入结束时再次保存。

会话记录包含标题、工作目录、模型、模式、消息数量、轮次数和完整语块快照。启动时使用 `--resume` 或在会话中用 `/load` 可恢复上下文、模型、模式和 Todo 计划。Shell 进程本身不会被恢复，载入旧会话后共享终端处于关闭状态。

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

## 记忆

记忆系统使用可选的 Embedding 服务：

- `embeddings.url` 和 `embeddings.model` 配置为 LM Studio 兼容的 Embeddings 接口时，使用外部 Embedding 与 SQLite 存储，默认位于 `~/.paw/conversations/conversations.sqlite3`。
- 用户规则来自 `~/.paw/rules.yaml`，项目规范来自 `{工作目录}/.paw/conventions.yaml`，始终可以注入系统提示词。
- `recall.enabled` 控制是否进行历史回忆。
- 开启时，先用一条“回忆意图”锚点判断当前输入是否需要历史信息；达到 `recall.threshold` 才进行真正的历史检索。`recall.enabled=false` 时完全跳过检索和意图判断。
- Embedding 或召回失败会明确报告并跳过本轮记忆增强，不影响模型对话；不会伪装成检索成功。

当前 LM Studio 的 Embeddings 服务未启动时，历史召回和记忆写入会提示失败；需要先启动 LM Studio 并加载对应模型。

## 工作目录与共享终端

共享终端会跟随当前工作目录。切换会话工作目录或设置 `tools.sandbox_dir` 时，旧终端会关闭，下一次 Shell 工具调用会在新目录重新启动终端。

终端输出缓冲按 UTF-8 字节数限制（`terminal.buffer_size`，单位 KB，范围 4-64，默认 24），超出时按整行丢弃最早输出，避免长输出无界占用内存。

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
terminal.py            线程化共享终端
chunk_system.py        语块、上下文导出与快照恢复
memory.py              规则、向量存储、召回门控
mode_prompts.py        default / coding / chatting / learning 提示词
prompts.py             身份、系统提示词与命令帮助
web_tools.py           Web 搜索与网页阅读
autostatus.py          动态状态评估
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

测试不访问真实模型服务，使用临时 HOME、临时会话库和只监听本机回环地址的脚本化模型服务；覆盖协议适配、流式推理与工具调用、会话保存/恢复/删除、模式、重试与继续、工具超时、终端缓冲、Skills、记忆门控等。

## 已知边界

- Anthropic 适配当前处理文本消息、`tool_use` 和 `tool_result`，不包含图片/多模态内容块。
- 模型的推理内容只在终端中显示，不写入会话上下文或记忆。
- 流式输出中途失败时，当前门面会返回明确错误；尚未保存的已输出片段不会补成完整回复。
- `/retry` 和 `/continue` 会开始新的模型调用；是否重复保存到长期记忆取决于 Embedding 服务是否可用。
