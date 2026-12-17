# Paw - 终端 AI Agent

Paw 是一个在终端运行的 AI Agent。内核是一个自研的对话循环：一轮对话由“请求模型 → 流式输出 → 执行工具 → 结果回填”驱动，上下文预算、工具定义与会话持久化都由内核统一管理。终端只负责输入与显示，不参与 Agent 逻辑。

## 特性

- **Agent 内核**：对话循环、流式输出、Function Calling、中断
- **工具链**：文件读写/编辑、目录搜索、内容检索、共享异步终端、Web 搜索与网页阅读、Todo 计划、Skill 扩展
- **上下文预算**：超出预算时按“折叠终端输出 → 截断旧工具结果 → 移除最旧轮次”逐级压缩，并显式提示用户
- **会话持久化**：SQLite 存储，增量写入，重启后可恢复历史会话
- **多模式**：Default / Coding / Chatting / Learning，每种模式附加独立提示词
- **Skill 系统**：`~/.paw/skills/` 下按 SKILL.md 规范扩展能力
- **记忆系统**（可选）：外部 Embedding 服务 + 本地 SQLite 检索，带“回忆意图”前置判断

## 快速开始

需要 Windows 与项目内的 `paw_env`（Python 3.13.5 embeddable，不依赖系统 Python）。

### 1. 准备环境

已有可用的 `paw_env/` 可以跳过这一步。重新准备时：

1. 下载官方 embeddable 包并解压到项目根目录的 `paw_env/`：<https://www.python.org/ftp/python/3.13.5/python-3.13.5-embed-amd64.zip>
2. 确认 `paw_env/python313._pth` 中 `import site` 已生效（去掉行首的 `#`）。
3. 下载 <https://bootstrap.pypa.io/get-pip.py> 到项目根目录，在 `paw_env/` 下执行 `python.exe ..\get-pip.py --no-warn-script-location`。
4. 安装依赖：

   ```powershell
   .\paw_env\python.exe -m pip install -r .\src\backend\requirements.txt
   ```

### 2. 准备配置

把示例配置复制为 `~/.paw/config.yaml`（Windows 下为 `%USERPROFILE%\.paw\config.yaml`），填写 `api.url`、`api.key`、`api.model`：

```powershell
New-Item -ItemType Directory -Force "$HOME\.paw" | Out-Null
Copy-Item .\src\backend\config.example.yaml "$HOME\.paw\config.yaml"
```

配置目录也可以由环境变量 `PAW_CONFIG_DIR` 指定。

### 3. 启动

```powershell
.\paw.cmd
```

或指定工作目录：

```powershell
.\paw.cmd D:\work\my-project
```

也可以直接调用 Python 入口：

```powershell
.\paw_env\python.exe .\src\backend\paw.py D:\work\my-project
```

工作目录的优先级是：命令行参数 → 配置中的 `workspace.home_dir` → 用户主目录。

## 交互

- 直接输入文字即可对话；`Paw>` 是模型回复，工具调用以 `→ 工具名(参数)` 和 `✓ / ✗` 结果行显示。
- 生成过程中按 `Ctrl+C` 中断当前回复；空闲时按 `Ctrl+C` 取消当前输入行。
- 输入 `exit`、`quit` 或 `/exit`、`/quit` 退出。

| 指令 | 说明 |
|------|------|
| `/help` | 显示命令帮助 |
| `/model` | 列出当前模型与可用模型；选择序号或直接输入模型名 |
| `/model <名称>` | 切换到指定模型（当前会话生效） |
| `/mode` | 显示当前模式与可用模式 |
| `/mode <name>` | 切换对话模式：default / coding / chatting / learning |
| `/new` | 开始新会话，旧会话保留在列表中 |
| `/sessions` | 显示已保存的会话，`*` 标记当前会话 |
| `/load <id>` | 载入指定会话并显示历史消息 |
| `/delete-session <id>` | 删除非当前会话 |
| `/clear` | 清空当前会话的消息 |
| `/retry <n>` | 重试第 n 个用户轮次（从 0 开始） |
| `/continue` | 用“继续”指令续写上一轮回复 |
| `/memory [关键词]` | 查看记忆，或按关键词检索记忆 |
| `/status` | 显示会话、工作目录、模型、模式与上下文估算 |
| `/stop` | 请求停止当前生成 |

## 配置

真实配置文件位于 `~/.paw/config.yaml`，字段见 `src/backend/config.example.yaml`，主要分组：

- `identity`：Paw 的名字、用户名与称呼
- `api`：模型服务地址、密钥、模型名、协议类型（`style`：`auto` / `openai` / `anthropic` / `azure`）、温度、最大输出与厂商私有字段；`api.key_env` 填环境变量名时从该变量读取密钥并优先于 `api.key`，密钥不写入配置
- `context`：上下文预算 `max_tokens`、保留最近轮次 `keep_recent_turns`、是否显示思维链 `show_reasoning`
- `workspace`：默认工作目录
- `terminal`：共享终端的 shell、编码与输出缓冲区
- `web`：网页搜索与阅读配置
- `memory` / `recall`：可选记忆系统与回忆判断

会话数据库默认位于 `~/.paw/paw.db`，可用环境变量 `PAW_DATA_DIR` 指定其他目录。仓库只保留 `src/backend/config.example.yaml`，不要提交真实配置或密钥。

## 目录结构

```
Paw/
├── paw.cmd                     # Windows 启动器
├── src/
│   └── backend/
│       ├── paw.py              # 终端入口：解析参数、启动应用与终端
│       ├── cli.py              # 终端交互：输入循环、斜杠命令与事件渲染
│       ├── core/
│       │   ├── agent.py        # 一轮对话状态机
│       │   ├── app.py          # 无界面应用层：会话、模型、模式与记忆操作
│       │   ├── tools.py        # 工具执行器与注册表
│       │   ├── catalog.py      # 工具目录（唯一 schema 来源）
│       │   ├── context.py      # 上下文预算与压缩
│       │   ├── storage.py      # SQLite 会话存储
│       │   ├── session.py      # 会话数据模型
│       │   ├── llm.py          # 模型客户端入口
│       │   ├── providers/      # 协议适配（OpenAI / Anthropic / Azure）
│       │   ├── tokens.py       # token 估算与校准
│       │   ├── config.py       # 配置读写
│       │   ├── prompts.py      # 系统提示词构建
│       │   └── events.py       # 运行事件定义
│       ├── tools.py            # 工具实现（文件、终端、Todo、Skill）
│       ├── terminal.py         # 共享异步终端
│       ├── memory.py           # 可选记忆系统
│       ├── prompts.py          # 基础提示词与模式提示词
│       ├── config.example.yaml
│       └── requirements.txt
├── paw_env/                    # Python 环境（不提交）
```

内核通过事件接口向外发出流式文本、工具调用、待办更新与系统消息，终端渲染器消费这些事件；应用层不依赖终端。

## License

Apache License 2.0
