import asyncio
import threading
import time
import unittest

from tools.runtime import ToolTimeoutError, run_tool


class ToolRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_sync_handler_returns_original_result_off_event_loop(self):
        main_thread = threading.get_ident()
        sentinel = {"value": 3}

        def handler(value, extra=0):
            self.assertNotEqual(threading.get_ident(), main_thread)
            return sentinel

        result = await run_tool(handler, {"value": 1, "extra": 2})
        self.assertIs(result, sentinel)

    async def test_async_handler_returns_original_result_on_event_loop(self):
        main_thread = threading.get_ident()
        sentinel = {"value": 5}

        async def handler(value, extra=0):
            self.assertEqual(threading.get_ident(), main_thread)
            return sentinel

        result = await run_tool(handler, {"value": 1, "extra": 2})
        self.assertIs(result, sentinel)

    async def test_sync_handler_timeout_is_explicit(self):
        release = threading.Event()

        def blocking():
            release.wait(5)
            return "late"

        try:
            start = time.perf_counter()
            with self.assertRaises(ToolTimeoutError) as raised:
                await run_tool(blocking, {}, timeout=0.05, name="slow_sync")
            elapsed = time.perf_counter() - start
        finally:
            release.set()

        self.assertLess(elapsed, 1.0)
        self.assertIsInstance(raised.exception, TimeoutError)
        self.assertIn("slow_sync", str(raised.exception))
        self.assertIn("0.05", str(raised.exception))

    async def test_async_handler_timeout_cancels_and_is_explicit(self):
        cancelled = threading.Event()

        async def slow():
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        start = time.perf_counter()
        with self.assertRaises(ToolTimeoutError) as raised:
            await run_tool(slow, {}, timeout=0.05, name="slow_async")
        elapsed = time.perf_counter() - start

        self.assertLess(elapsed, 1.0)
        self.assertTrue(cancelled.is_set())
        self.assertIsInstance(raised.exception, TimeoutError)
        self.assertIn("slow_async", str(raised.exception))
        self.assertIn("0.05", str(raised.exception))

    async def test_wrong_keyword_argument_raises_type_error(self):
        async def handler(a, b=0):
            return a + b

        with self.assertRaises(TypeError) as raised:
            await run_tool(handler, {"a": 1, "c": 2})
        self.assertIn("unexpected keyword argument", str(raised.exception))

    async def test_invalid_arguments_container_raises_type_error(self):
        with self.assertRaises(TypeError) as raised:
            await run_tool(lambda: None, [("a", 1)])
        self.assertIn("映射", str(raised.exception))

    async def test_non_callable_handler_raises_type_error(self):
        with self.assertRaises(TypeError):
            await run_tool("not callable", {})

    async def test_handler_exception_propagates_unchanged(self):
        class Boom(RuntimeError):
            pass

        error = Boom("boom")

        def failing():
            raise error

        with self.assertRaises(Boom) as raised:
            await run_tool(failing, {})
        self.assertIs(raised.exception, error)

    async def test_async_handler_exception_propagates_unchanged(self):
        class Boom(RuntimeError):
            pass

        error = Boom("async boom")

        async def failing():
            raise error

        with self.assertRaises(Boom) as raised:
            await run_tool(failing, {})
        self.assertIs(raised.exception, error)

    async def test_sync_wrapper_returning_coroutine_is_awaited(self):
        def wrapper(value):
            async def inner():
                await asyncio.sleep(0)
                return value * 2

            return inner()

        self.assertEqual(await run_tool(wrapper, {"value": 21}), 42)

    async def test_async_callable_object_is_awaited_on_event_loop(self):
        class Handler:
            async def __call__(self, value):
                return value + 1

        self.assertEqual(await run_tool(Handler(), {"value": 1}), 2)


if __name__ == "__main__":
    unittest.main()
