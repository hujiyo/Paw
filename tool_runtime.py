"""工具执行运行时：为同步与协程工具提供统一的异步入口和超时控制。

- 协程函数在当前事件循环中执行，并用 asyncio.wait_for 限制耗时。
- 同步函数用 asyncio.to_thread 放到工作线程执行，同样用 asyncio.wait_for 限制耗时。
- run_tool 返回 handler 的原始结果；参数错误、超时和其他异常都会抛出，
  由调用方统一转换为工具错误，不在这里吞掉或改写。
"""

import asyncio
import inspect
from collections.abc import Mapping
from typing import Any, Callable, Optional

__all__ = ["ToolTimeoutError", "run_tool"]


class ToolTimeoutError(TimeoutError):
    """工具执行超过允许的时间。"""

    def __init__(self, timeout: float, tool_name: Optional[str] = None):
        self.timeout = timeout
        self.tool_name = tool_name
        target = f"工具 {tool_name}" if tool_name else "工具"
        super().__init__(f"{target}执行超时（{timeout:g} 秒）")


def _is_async_callable(handler: Callable[..., Any]) -> bool:
    if inspect.iscoroutinefunction(handler):
        return True
    call = getattr(handler, "__call__", None)
    return call is not None and inspect.iscoroutinefunction(call)


async def run_tool(
    handler: Callable[..., Any],
    args: Mapping[str, Any],
    timeout: float = 30.0,
    *,
    name: Optional[str] = None,
) -> Any:
    """执行一个工具 handler，返回它的原始结果。

    Args:
        handler: 工具函数。协程函数在当前事件循环执行，普通可调用对象在工作线程执行。
        args: 传给 handler 的关键字参数映射。
        timeout: 允许的最长执行时间（秒）。
        name: 可选的工具名，仅用于错误信息。

    Raises:
        ToolTimeoutError: 执行超过 timeout（TimeoutError 的子类）。
        TypeError: handler 不可调用、args 不是映射，或 handler 参数不匹配。
        其他 handler 异常原样抛出。
    """
    if not callable(handler):
        raise TypeError(f"工具 handler 必须可调用，实际为 {type(handler).__name__}")
    if not isinstance(args, Mapping):
        raise TypeError(f"工具参数必须是映射（dict），实际为 {type(args).__name__}")
    keyword_arguments = dict(args)

    if _is_async_callable(handler):
        try:
            return await asyncio.wait_for(handler(**keyword_arguments), timeout=timeout)
        except TimeoutError as exc:
            raise ToolTimeoutError(timeout, name) from exc

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(handler, **keyword_arguments),
            timeout=timeout,
        )
    except TimeoutError as exc:
        raise ToolTimeoutError(timeout, name) from exc

    # 同步 handler 也可能返回可等待对象（例如包装协程的普通函数），
    # 继续在剩余时间内等待它，避免泄漏未 await 的协程。
    if inspect.isawaitable(result):
        remaining = deadline - loop.time()
        if remaining <= 0:
            close = getattr(result, "close", None)
            if callable(close):
                close()
            raise ToolTimeoutError(timeout, name)
        try:
            return await asyncio.wait_for(result, timeout=remaining)
        except TimeoutError as exc:
            raise ToolTimeoutError(timeout, name) from exc

    return result
