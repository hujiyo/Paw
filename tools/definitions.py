"""
工具定义与注册 - 将所有工具注册到 ToolRegistry

本文件负责：
1. 定义所有工具的 OpenAI schema
2. 注册工具到 ToolRegistry（包含上下文策略）
3. 提供 TOOLS_SCHEMA 供 API 调用使用

"""

from .registry import (
    ToolRegistry, 
    register_tool, 
    key_constant, 
    key_by_arg,
    transform_to_summary,
    transform_truncate
)


# ============================================================
# Schema 定义
# ============================================================

SCHEMA_READ_FILE = {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": "Read a text file. Returns content with 1-indexed line numbers; truncated output includes a PARTIAL notice.",
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Path relative to the workspace, or an absolute path inside it."
                },
                "offset": {
                    "type": "integer",
                    "description": "The 1-indexed line number to start reading from."
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of lines to read."
                }
            },
            "required": ["file_path"]
        }
    }
}

SCHEMA_CREATE_FILE = {
    "type": "function",
    "function": {
        "name": "create_file",
        "description": "Create a new file. Fails if the path already exists. Parent directories are created automatically.",
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Path relative to the workspace, or an absolute path inside it."
                },
                "content": {
                    "type": "string",
                    "description": "The content of the new file."
                }
            },
            "required": ["file_path", "content"]
        }
    }
}

SCHEMA_EDIT_FILE = {
    "type": "function",
    "function": {
        "name": "edit_file",
        "description": "Replace an exact string in an existing file. old_string and new_string are raw file text, without read_file's line-number prefix; old_string must match exactly once unless replace_all is true.",
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Path relative to the workspace, or an absolute path inside it."
                },
                "old_string": {
                    "type": "string",
                    "description": "The exact text to replace."
                },
                "new_string": {
                    "type": "string",
                    "description": "The replacement text."
                },
                "replace_all": {
                    "type": "boolean",
                    "description": "Replace all occurrences instead of requiring a unique match.",
                    "default": False
                }
            },
            "required": ["file_path", "old_string", "new_string"]
        }
    }
}

SCHEMA_GLOB = {
    "type": "function",
    "function": {
        "name": "glob",
        "description": "Find files and directories by glob pattern. Paths are relative to the workspace. Returns up to 100 matches, newest modification time first.",
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "Glob pattern, for example `**/*.py` or `src/**/*.ts`."
                },
                "path": {
                    "type": "string",
                    "description": "Directory to search, relative to the workspace or absolute inside it. Defaults to the workspace root."
                }
            },
            "required": ["pattern"]
        }
    }
}

SCHEMA_GREP = {
    "type": "function",
    "function": {
        "name": "grep",
        "description": "Search file contents with a ripgrep regular expression. Returns matching lines with line numbers, grouped by file. Returns up to 250 matches; a larger result reports where the complete match list was saved.",
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "Regular expression to search for (ripgrep syntax)."
                },
                "path": {
                    "type": "string",
                    "description": "File or directory to search. Defaults to the session workspace; a relative path resolves against it."
                },
                "include": {
                    "type": "string",
                    "description": "One glob filter for which files to search (e.g. \"*.ts\", \"*.{js,jsx}\"). Not a list; negation is not supported."
                }
            },
            "required": ["pattern"]
        }
    }
}

SCHEMA_RUN_COMMAND = {
    "type": "function",
    "function": {
        "name": "run_command",
        "description": "Run a shell command and return its initial output; if it is still running, returns a session ID for write_stdin. Set tty=true for programs that need a real terminal or interactive input (REPLs, debuggers, prompts, full-screen UIs); the default false uses plain pipes. Use write_stdin to send input, including raw control characters such as \"\\u0003\" for Ctrl+C. Use workdir to choose the working directory. Expiry of the wait does not kill the command.",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "The command line to execute."
                },
                "workdir": {
                    "type": "string",
                    "description": "Working directory for the command. Relative paths resolve against the workspace. Defaults to the workspace root."
                },
                "yield_time_ms": {
                    "type": "integer",
                    "description": "Milliseconds to wait for output before returning. Defaults to 10000, capped at 30000. Does not limit the command's total lifetime."
                },
                "max_output_tokens": {
                    "type": "integer",
                    "description": "Output token budget for this result. Defaults to 10000, capped at 30000."
                },
                "tty": {
                    "type": "boolean",
                    "description": "True runs the command in a pseudo-terminal so interactive programs and raw keyboard input work; false or omitted uses plain pipes.",
                    "default": False
                }
            },
            "required": ["command"]
        }
    }
}

SCHEMA_WRITE_STDIN = {
    "type": "function",
    "function": {
        "name": "write_stdin",
        "description": "Continue a command started by run_command, whether it uses a pipe or a TTY. Send raw characters to stdin, or leave chars empty to wait for more output without sending input. In a TTY, chars are terminal keystrokes: \"\\r\" submits a line such as \"print(1)\\r\", ANSI escape sequences are arrow and function keys, and control characters such as \"\\u0003\" (Ctrl+C) and \"\\u001b\" (Escape) are sent as-is. Nothing is appended automatically. Returns only newly produced output, plus the exit code or running session ID; a still-running process remains alive when the wait expires. Polling does not restart the command.",
        "parameters": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "integer",
                    "description": "Session ID returned by run_command while the command is still running."
                },
                "chars": {
                    "type": "string",
                    "description": "Raw characters to send to stdin unchanged. In a TTY use \\r to submit input and control characters or escape sequences for keys; no newline is added. Leave empty or omit to poll for output without sending input.",
                    "default": ""
                },
                "yield_time_ms": {
                    "type": "integer",
                    "description": "Milliseconds to wait for output. Defaults to 5000 for an empty poll (capped at 300000) and 250 when writing input (capped at 30000)."
                },
                "max_output_tokens": {
                    "type": "integer",
                    "description": "Output token budget for this result. Defaults to 10000, capped at 30000."
                }
            },
            "required": ["session_id"]
        }
    }
}

SCHEMA_INTERRUPT_COMMAND = {
    "type": "function",
    "function": {
        "name": "interrupt_command",
        "description": "Stop a running command and its child processes. The process may be terminated instead of exiting gracefully. Other sessions are unaffected.",
        "parameters": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "integer",
                    "description": "Session ID returned by run_command while the command is still running."
                }
            },
            "required": ["session_id"]
        }
    }
}

# ============================================================
# TODO-list 工具 Schema
# ============================================================

SCHEMA_UPDATE_PLAN = {
    "type": "function",
    "function": {
        "name": "update_plan",
        "description": "Updates the task plan. Provide an optional explanation and a list of plan items, each with a non-empty step description and status. At most one step can be in_progress at a time.",
        "parameters": {
            "type": "object",
            "properties": {
                "plan": {
                    "type": "array",
                    "description": "List of plan items",
                    "items": {
                        "type": "object",
                        "properties": {
                            "step": {
                                "type": "string",
                                "description": "Description of the step"
                            },
                            "status": {
                                "type": "string",
                                "enum": ["pending", "in_progress", "completed"],
                                "description": "Status of the step"
                            }
                        },
                        "required": ["step", "status"]
                    }
                },
                "explanation": {
                    "type": "string",
                    "description": "Optional explanation for the plan update"
                }
            },
            "required": ["plan"]
        }
    }
}

SCHEMA_GET_PLAN = {
    "type": "function",
    "function": {
        "name": "get_plan",
        "description": "Get the current task plan to see progress and remaining steps.",
        "parameters": {
            "type": "object",
            "properties": {},
            "required": []
        }
    }
}

# ============================================================
# Skill 工具 Schema
# ============================================================

SCHEMA_LOAD_SKILL = {
    "type": "function",
    "function": {
        "name": "load_skill",
        "description": "Load a specialized skill by reading its SKILL.md file. Compatible with Claude Code skills format. Automatically includes reference.md (detailed docs) and examples.md (usage examples) if they exist. Lists available scripts in the scripts/ directory. Use this when you need domain-specific expertise that isn't in your base knowledge.",
        "parameters": {
            "type": "object",
            "properties": {
                "skill_name": {
                    "type": "string",
                    "description": "Name of the skill to load. Skills are located in ~/.paw/skills/<skill_name>/"
                },
                "include_reference": {
                    "type": "boolean",
                    "description": "Whether to include reference.md content (default: true)"
                },
                "include_examples": {
                    "type": "boolean",
                    "description": "Whether to include examples.md content (default: true)"
                }
            },
            "required": ["skill_name"]
        }
    }
}

SCHEMA_RUN_SKILL_SCRIPT = {
    "type": "function",
    "function": {
        "name": "run_skill_script",
        "description": "Execute a script from a skill's scripts/ directory. Supports .py, .sh, .bat, .ps1, and .js scripts. Scripts run with the skill directory as the working directory.",
        "parameters": {
            "type": "object",
            "properties": {
                "skill_name": {
                    "type": "string",
                    "description": "Name of the skill containing the script (directory name under ~/.paw/skills/)"
                },
                "script_name": {
                    "type": "string",
                    "description": "Script filename located in the skill's scripts/ directory (e.g., 'helper.py', 'process.sh')"
                },
                "args": {
                    "type": "string",
                    "description": "Whitespace-separated command line arguments to pass to the script (optional)"
                }
            },
            "required": ["skill_name", "script_name"]
        }
    }
}

# ============================================================
# Web 工具 Schema
# ============================================================

SCHEMA_SEARCH_WEB = {
    "type": "function",
    "function": {
        "name": "search_web",
        "description": "Search the web. Returns 5 results with 4-char ID, title, URL and snippet. Use the ID with load_url_content to load a result.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query. Supports syntax: \"exact phrase\", -exclude, site:example.com"
                }
            },
            "required": ["query"]
        }
    }
}

SCHEMA_LOAD_URL_CONTENT = {
    "type": "function",
    "function": {
        "name": "load_url_content",
        "description": "Load a webpage content into memory. Returns page IDs with summaries. Use read_page to read content.",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "URL or 4-char ID from search_web results"
                }
            },
            "required": ["url"]
        }
    }
}

SCHEMA_READ_PAGE = {
    "type": "function",
    "function": {
        "name": "read_page",
        "description": "Read the content of a loaded page by its 4-character page ID. Must call load_url_content first to get page IDs.",
        "parameters": {
            "type": "object",
            "properties": {
                "page_id": {
                    "type": "string",
                    "description": "The 4-character unique page ID returned by load_url_content"
                }
            },
            "required": ["page_id"]
        }
    }
}


# ============================================================
# 工具注册函数
# ============================================================

def register_all_tools(tools_instance):
    """
    注册所有工具到 ToolRegistry
    
    Args:
        tools_instance: BaseTools 实例，提供工具的执行函数
    
    注意：
    - handler 绑定到具体实例的方法
    - 上下文策略在这里声明
    - 本次重构保持功能一致，暂不添加压缩策略
    """
    
    # === 文件工具 ===

    register_tool(
        name="read_file",
        schema=SCHEMA_READ_FILE,
        handler=tools_instance.read_file,
        category="file"
    )

    register_tool(
        name="create_file",
        schema=SCHEMA_CREATE_FILE,
        handler=tools_instance.create_file,
        category="file"
    )

    register_tool(
        name="edit_file",
        schema=SCHEMA_EDIT_FILE,
        handler=tools_instance.edit_file,
        category="edit"
    )

    register_tool(
        name="glob",
        schema=SCHEMA_GLOB,
        handler=tools_instance.glob,
        category="search"
    )

    register_tool(
        name="grep",
        schema=SCHEMA_GREP,
        handler=tools_instance.grep,
        category="search"
    )

    # === 终端工具 ===

    register_tool(
        name="run_command",
        schema=SCHEMA_RUN_COMMAND,
        handler=tools_instance.run_command,
        category="terminal"
    )

    register_tool(
        name="write_stdin",
        schema=SCHEMA_WRITE_STDIN,
        handler=tools_instance.write_stdin,
        category="terminal"
    )

    register_tool(
        name="interrupt_command",
        schema=SCHEMA_INTERRUPT_COMMAND,
        handler=tools_instance.interrupt_command,
        category="terminal"
    )

    # === TODO-list 工具 ===
    
    register_tool(
        name="update_plan",
        schema=SCHEMA_UPDATE_PLAN,
        handler=tools_instance.update_plan,
        singleton_key=key_constant("plan"),  # 只保留最新的计划
        category="utility"
    )
    
    register_tool(
        name="get_plan",
        schema=SCHEMA_GET_PLAN,
        handler=tools_instance.get_plan,
        max_call_pairs=1,  # 只保留最近一次查询
        category="utility"
    )

    # === Skill 工具 ===

    register_tool(
        name="load_skill",
        schema=SCHEMA_LOAD_SKILL,
        handler=tools_instance.load_skill,
        max_call_pairs=1,  # 只保留最近一次加载
        category="skill"
    )

    register_tool(
        name="run_skill_script",
        schema=SCHEMA_RUN_SKILL_SCRIPT,
        handler=tools_instance.run_skill_script,
        max_call_pairs=3,  # 保留最近3次调用
        category="skill"
    )


def register_web_tools(web_tools_instance):
    """
    注册 Web 工具到 ToolRegistry
    
    Args:
        web_tools_instance: WebTools 实例
    """
    
    register_tool(
        name="search_web",
        schema=SCHEMA_SEARCH_WEB,
        handler=web_tools_instance.search_web,
        category="web"
    )
    
    register_tool(
        name="load_url_content",
        schema=SCHEMA_LOAD_URL_CONTENT,
        handler=web_tools_instance.load_url_content,
        category="web"
    )
    
    register_tool(
        name="read_page",
        schema=SCHEMA_READ_PAGE,
        handler=web_tools_instance.read_page,
        category="web"
    )


def get_tools_schema():
    """获取所有工具的 OpenAI schema（用于 API 调用）"""
    return ToolRegistry.get_schemas()


# 为了向后兼容，保留 TOOLS_SCHEMA 变量
# 但现在它是动态生成的，需要先调用 register_all_tools
def get_legacy_tools_schema():
    """
    获取传统格式的 TOOLS_SCHEMA
    
    注意：这个函数需要在 register_all_tools 之后调用
    """
    return ToolRegistry.get_schemas()


# ============================================================
# 分支编辑工具 Schema（上下文编辑模式专用）
# ============================================================

SCHEMA_VIEW_CHUNK_DETAIL = {
    "type": "function",
    "function": {
        "name": "view_chunk_detail",
        "description": "查看指定chunk的完整内容（概览已在系统提示词中）",
        "parameters": {
            "type": "object",
            "properties": {
                "index": {
                    "type": "integer",
                    "description": "chunk索引"
                }
            },
            "required": ["index"]
        }
    }
}

SCHEMA_COMPRESS_CHUNKS = {
    "type": "function",
    "function": {
        "name": "compress_chunks",
        "description": "将多个chunk压缩为一个摘要。适用于冗长的对话历史",
        "parameters": {
            "type": "object",
            "properties": {
                "indices": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "要压缩的chunk索引列表"
                },
                "summary": {
                    "type": "string",
                    "description": "压缩后的摘要内容"
                },
                "keep_original": {
                    "type": "boolean",
                    "description": "是否在metadata中保留原始内容",
                    "default": False
                }
            },
            "required": ["indices", "summary"]
        }
    }
}

SCHEMA_REMOVE_CHUNKS = {
    "type": "function",
    "function": {
        "name": "remove_chunks",
        "description": "移除指定的chunks。适用于不再需要的对话内容",
        "parameters": {
            "type": "object",
            "properties": {
                "indices": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "要移除的chunk索引列表"
                }
            },
            "required": ["indices"]
        }
    }
}

SCHEMA_REWRITE_CHUNK = {
    "type": "function",
    "function": {
        "name": "rewrite_chunk",
        "description": "重写指定chunk的内容。适用于优化冗长或不清晰的内容",
        "parameters": {
            "type": "object",
            "properties": {
                "index": {
                    "type": "integer",
                    "description": "chunk索引"
                },
                "new_content": {
                    "type": "string",
                    "description": "新内容"
                }
            },
            "required": ["index", "new_content"]
        }
    }
}

SCHEMA_PREVIEW_CHANGES = {
    "type": "function",
    "function": {
        "name": "preview_changes",
        "description": "预览所有待提交的修改",
        "parameters": {
            "type": "object",
            "properties": {}
        }
    }
}

SCHEMA_COMMIT_CHANGES = {
    "type": "function",
    "function": {
        "name": "commit_changes",
        "description": "提交所有待处理的修改到主分支",
        "parameters": {
            "type": "object",
            "properties": {}
        }
    }
}

SCHEMA_ROLLBACK_CHANGES = {
    "type": "function",
    "function": {
        "name": "rollback_changes",
        "description": "回滚所有待提交的修改",
        "parameters": {
            "type": "object",
            "properties": {}
        }
    }
}

SCHEMA_EXIT_BRANCH = {
    "type": "function",
    "function": {
        "name": "exit_branch",
        "description": "退出上下文编辑模式，返回主对话",
        "parameters": {
            "type": "object",
            "properties": {}
        }
    }
}


def register_branch_tools(branch_instance):
    """
    注册分支编辑工具到 ToolRegistry
    
    注意：这些工具默认禁用（enabled=False），只在进入分支编辑模式时激活
    
    Args:
        branch_instance: ContextBranch 实例，提供工具的执行函数
    """
    
    register_tool(
        name="view_chunk_detail",
        schema=SCHEMA_VIEW_CHUNK_DETAIL,
        handler=branch_instance.view_chunk_detail,
        enabled=False,  # 默认禁用，进入分支模式时激活
        category="branch"
    )
    
    register_tool(
        name="compress_chunks",
        schema=SCHEMA_COMPRESS_CHUNKS,
        handler=branch_instance.compress_chunks,
        enabled=False,
        category="branch"
    )
    
    register_tool(
        name="remove_chunks",
        schema=SCHEMA_REMOVE_CHUNKS,
        handler=branch_instance.remove_chunks,
        enabled=False,
        category="branch"
    )
    
    register_tool(
        name="rewrite_chunk",
        schema=SCHEMA_REWRITE_CHUNK,
        handler=branch_instance.rewrite_chunk,
        enabled=False,
        category="branch"
    )
    
    register_tool(
        name="preview_changes",
        schema=SCHEMA_PREVIEW_CHANGES,
        handler=branch_instance.preview_changes,
        enabled=False,
        category="branch"
    )
    
    register_tool(
        name="commit_changes",
        schema=SCHEMA_COMMIT_CHANGES,
        handler=branch_instance.commit_changes,
        enabled=False,
        category="branch"
    )
    
    register_tool(
        name="rollback_changes",
        schema=SCHEMA_ROLLBACK_CHANGES,
        handler=branch_instance.rollback_changes,
        enabled=False,
        category="branch"
    )
    
    register_tool(
        name="exit_branch",
        schema=SCHEMA_EXIT_BRANCH,
        handler=branch_instance.exit_branch,
        enabled=False,
        category="branch"
    )


# 分支工具名称列表（便于批量激活/禁用）
BRANCH_TOOL_NAMES = [
    "view_chunk_detail",
    "compress_chunks",
    "remove_chunks",
    "rewrite_chunk",
    "preview_changes",
    "commit_changes",
    "rollback_changes",
    "exit_branch",
]

# 主工具名称列表（便于批量激活/禁用）
MAIN_TOOL_NAMES = [
    "read_file",
    "create_file",
    "edit_file",
    "glob",
    "grep",
    "run_command",
    "write_stdin",
    "interrupt_command",
    "search_web",
    "load_url_content",
    "read_page",
    "update_plan",
    "get_plan",
    "load_skill",
    "run_skill_script",
]


def activate_branch_mode():
    """
    激活分支编辑模式：禁用主工具，启用分支工具
    """
    for name in MAIN_TOOL_NAMES:
        ToolRegistry.disable(name)
    for name in BRANCH_TOOL_NAMES:
        ToolRegistry.enable(name)


def deactivate_branch_mode():
    """
    退出分支编辑模式：启用主工具，禁用分支工具
    """
    for name in MAIN_TOOL_NAMES:
        ToolRegistry.enable(name)
    for name in BRANCH_TOOL_NAMES:
        ToolRegistry.disable(name)


# ============================================================
# 静态 TOOLS_SCHEMA
# ============================================================
# 在工具未注册时，提供静态 schema 供导入使用

TOOLS_SCHEMA = [
    SCHEMA_READ_FILE,
    SCHEMA_CREATE_FILE,
    SCHEMA_EDIT_FILE,
    SCHEMA_GLOB,
    SCHEMA_GREP,
    SCHEMA_RUN_COMMAND,
    SCHEMA_WRITE_STDIN,
    SCHEMA_INTERRUPT_COMMAND,
    # Web 工具
    SCHEMA_SEARCH_WEB,
    SCHEMA_LOAD_URL_CONTENT,
    SCHEMA_READ_PAGE,
    # TODO-list 工具
    SCHEMA_UPDATE_PLAN,
    SCHEMA_GET_PLAN,
    # Skill 工具
    SCHEMA_LOAD_SKILL,
    SCHEMA_RUN_SKILL_SCRIPT,
]
