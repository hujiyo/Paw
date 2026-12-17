"""记忆召回门控测试（标准库 unittest，全程本地、无网络）。

测试使用临时 HOME 目录和假 embedding 客户端，覆盖：
- recall.enabled=false 时不调用 embedding / search
- 意图相似度低于阈值时跳过检索，达到阈值时检索并唤醒记忆
- 回忆意图锚点向量只计算一次并被复用（含并发的首次调用）
- embedding 失败或返回非法向量时明确抛出异常
- 旧同步后端（embedding_model.encode + 同步 search）的 recall() 路径
"""

import asyncio
import gc
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import memory  # noqa: E402


ANCHOR_TEXT = memory._RECALL_INTENT_TEXT
ANCHOR_VECTOR = [1.0, 0.0, 0.0, 0.0]
INTENT_QUERY = "我们之前讨论过的部署方案是什么？"
INTENT_VECTOR = [0.9, 0.1, 0.0, 0.0]
NEUTRAL_QUERY = "今天天气怎么样？"
NEUTRAL_VECTOR = [0.0, 1.0, 0.0, 0.0]
BELOW_QUERY = "随便聊聊今天的心情"
BELOW_VECTOR = [0.5, 0.5, 0.5, 0.5]  # 与锚点余弦相似度 0.5


def fake_vector_for(text):
    """按输入文本返回固定向量；未预期的输入直接让测试失败。"""
    if text == ANCHOR_TEXT:
        return list(ANCHOR_VECTOR)
    if text == INTENT_QUERY:
        return list(INTENT_VECTOR)
    if text == NEUTRAL_QUERY:
        return list(NEUTRAL_VECTOR)
    if text == BELOW_QUERY:
        return list(BELOW_VECTOR)
    if text.startswith("用户: "):
        return list(INTENT_VECTOR)
    raise AssertionError(f"未预期的 embedding 输入: {text!r}")


class FakeEmbeddingClient:
    """模拟 LMStudioEmbeddingClient 的异步 embed()。"""

    def __init__(self):
        self.calls = []
        self.error = None

    async def embed(self, text):
        self.calls.append(text)
        if self.error is not None:
            raise self.error
        return fake_vector_for(text)


class MismatchedDimensionClient(FakeEmbeddingClient):
    """对用户输入返回少一维的向量，模拟切换 embedding 模型后的异常。"""

    async def embed(self, text):
        vector = await super().embed(text)
        if text == INTENT_QUERY:
            return vector[:-1]
        return vector


class FakeEncodedVector:
    """模拟 sentence-transformers 返回的带 tolist() 的对象。"""

    def __init__(self, values):
        self._values = list(values)

    def tolist(self):
        return list(self._values)


class FakeSyncEmbeddingModel:
    """模拟旧后端的 embedding_model.encode()（同步）。"""

    def __init__(self):
        self.calls = []
        self.error = None

    def encode(self, text):
        self.calls.append(text)
        if self.error is not None:
            raise self.error
        return FakeEncodedVector(fake_vector_for(text))


class FakeChromaCollection:
    """模拟 Chroma collection 的 count()/query()，用于驱动真实的 ConversationStore.search()。"""

    def __init__(self, records):
        self._records = list(records)
        self.query_calls = []

    def count(self):
        return len(self._records)

    def query(self, query_embeddings, n_results, where=None, include=None):
        self.query_calls.append({"n_results": n_results, "where": where, "include": include})
        query_vector = query_embeddings[0]
        scored = []
        for record in self._records:
            if where and any(record["metadata"].get(k) != v for k, v in where.items()):
                continue
            similarity = memory._cosine_similarity(query_vector, record["embedding"])
            scored.append((similarity, record))
        scored.sort(key=lambda item: item[0], reverse=True)
        top = scored[:n_results]
        return {
            "ids": [[record["id"] for _, record in top]],
            "documents": [[record["document"] for _, record in top]],
            "metadatas": [[record["metadata"] for _, record in top]],
            "distances": [[1.0 - similarity for similarity, _ in top]],
        }


class MemoryRecallGateTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        # Python 3.13 的 sqlite3 连接存在内部引用环，先回收再删除临时目录，
        # 否则 Windows 上数据库文件会因仍被打开而无法删除。
        self.addCleanup(gc.collect)
        self.home = Path(self._tmp.name)
        self._env_patch = patch.dict(
            os.environ,
            {"HOME": str(self.home), "USERPROFILE": str(self.home)},
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        # 防止在环境变量未生效时误写真实用户目录
        self.assertEqual(Path.home(), self.home)
        self.project_path = self.home / "workspace"
        self.project_path.mkdir()

    def _make_manager(self, recall_config=None, client=None):
        """构造使用临时 HOME + SQLite 后端的 MemoryManager，并注入假 embedding 客户端。

        embeddings_url/model 只用于选择 SQLite 后端；构造期间不会发请求，
        所有 embed/search 都由本地假客户端执行。
        """
        manager = memory.MemoryManager(
            project_path=self.project_path,
            embeddings_url="http://127.0.0.1:9/v1/embeddings",
            embeddings_model="fake-embedding-model",
            recall_config=recall_config,
        )
        fake_client = client or FakeEmbeddingClient()
        manager.conversation_store.embedding_client = fake_client
        self.assertEqual(manager.user_dir, self.home / ".paw")
        return manager, fake_client

    def _make_legacy_manager(self, recall_config=None, model=None, collection=None):
        """构造挂接旧同步 ConversationStore 的 MemoryManager（不加载真实模型/Chroma）。"""
        manager, _ = self._make_manager(recall_config=recall_config)
        fake_model = model or FakeSyncEmbeddingModel()
        if collection is None:
            collection = FakeChromaCollection([self._legacy_record()])
        legacy_store = memory.ConversationStore.__new__(memory.ConversationStore)
        legacy_store.storage_path = self.home / "legacy-conversations"
        legacy_store._model_name = "fake-local-model"
        legacy_store._embedding_model = fake_model
        legacy_store.collection = collection
        manager.conversation_store = legacy_store
        return manager, fake_model, collection

    @staticmethod
    def _legacy_record():
        return {
            "id": "legacy-doc-1",
            "document": "用户: 上次的部署方案\nAI: 先备份数据，再切换版本。",
            "metadata": {
                "project": "workspace",
                "timestamp": "2026-01-02 10:00:00",
                "user_message": "上次的部署方案",
                "assistant_message": "先备份数据，再切换版本。",
            },
            "embedding": list(INTENT_VECTOR),
        }

    @staticmethod
    def _install_search_spy(manager):
        """用会记录调用的异步 spy 包装真实的 SQLite search()。"""
        calls = []
        original_search = manager.conversation_store.search

        async def spy(**kwargs):
            calls.append(dict(kwargs))
            return await original_search(**kwargs)

        manager.conversation_store.search = spy
        return calls

    @staticmethod
    def _forbid_search(manager):
        calls = []

        async def forbidden(**kwargs):
            calls.append(dict(kwargs))
            raise AssertionError("门控跳过时不应调用历史检索")

        manager.conversation_store.search = forbidden
        return calls

    @staticmethod
    def _seed(manager, user_message="上次的部署方案", assistant_message="先备份数据，再切换版本。"):
        return asyncio.run(
            manager.save_conversation_async(
                user_message=user_message,
                assistant_message=assistant_message,
            )
        )

    # ------------------------------------------------------------------
    # 门控：关闭 / 低于阈值
    # ------------------------------------------------------------------

    def test_disabled_skips_embedding_and_search(self):
        manager, client = self._make_manager(recall_config={"enabled": False, "threshold": 0.1})
        search_calls = self._forbid_search(manager)

        result = asyncio.run(manager.recall_async(INTENT_QUERY, min_score=0.4))

        self.assertEqual(result, 0)
        self.assertEqual(client.calls, [])
        self.assertEqual(search_calls, [])
        self.assertIsNone(manager._recall_intent_vector)
        self.assertEqual(manager.recall_manager.active_recalls, {})
        self.assertFalse(manager.get_stats()["recall_gate"]["anchor_cached"])

    def test_below_threshold_embeds_query_once_but_skips_search(self):
        manager, client = self._make_manager(recall_config={"threshold": 0.8})
        search_calls = self._forbid_search(manager)

        result = asyncio.run(manager.recall_async(BELOW_QUERY, min_score=0.4))

        self.assertEqual(result, 0)
        # 锚点懒初始化一次 + 用户输入一次；没有第三次 embedding，也没有 search
        self.assertEqual(client.calls, [ANCHOR_TEXT, BELOW_QUERY])
        self.assertEqual(search_calls, [])
        self.assertEqual(manager.recall_manager.active_recalls, {})
        self.assertEqual(manager.get_recalled_prompt(), "")
        self.assertTrue(manager.get_stats()["recall_gate"]["anchor_cached"])

    # ------------------------------------------------------------------
    # 门控：达到阈值，实际检索并唤醒
    # ------------------------------------------------------------------

    def test_above_threshold_searches_and_awakens_memory(self):
        manager, client = self._make_manager(recall_config={"threshold": 0.8})
        doc_id = self._seed(manager)
        client.calls.clear()
        search_calls = self._install_search_spy(manager)

        new_count = asyncio.run(manager.recall_async(INTENT_QUERY, n_results=3, min_score=0.4))

        self.assertEqual(new_count, 1)
        self.assertEqual(len(search_calls), 1)
        self.assertEqual(search_calls[0]["query"], INTENT_QUERY)
        self.assertEqual(search_calls[0]["project"], "workspace")
        self.assertEqual(search_calls[0]["n_results"], 3)
        self.assertEqual(search_calls[0]["min_score"], 0.4)
        # 锚点一次、意图判断查询一次、实际历史检索查询一次（由 SQLite store 发出）
        self.assertEqual(
            client.calls,
            [ANCHOR_TEXT, INTENT_QUERY, f"用户: {INTENT_QUERY}"],
        )
        self.assertIn(doc_id, manager.recall_manager.active_recalls)
        prompt = manager.get_recalled_prompt()
        self.assertIn("先备份数据，再切换版本。", prompt)
        self.assertEqual(manager.get_stats()["recall"]["active_count"], 1)

        # 同一记忆再次命中只增加生命值，不算新唤醒；检索确实再次发生
        again = asyncio.run(manager.recall_async(INTENT_QUERY, min_score=0.4))
        self.assertEqual(again, 0)
        self.assertEqual(len(search_calls), 2)
        self.assertEqual(manager.get_stats()["recall"]["active_count"], 1)

    def test_default_threshold_triggers_intent_query(self):
        manager, client = self._make_manager()
        self._seed(manager)
        client.calls.clear()
        search_calls = self._install_search_spy(manager)

        self.assertEqual(asyncio.run(manager.recall_async(INTENT_QUERY, min_score=0.4)), 1)

        self.assertEqual(len(search_calls), 1)
        self.assertEqual(
            manager.get_stats()["recall_gate"],
            {"enabled": True, "threshold": 0.36, "anchor_cached": True},
        )

    # ------------------------------------------------------------------
    # 锚点缓存
    # ------------------------------------------------------------------

    def test_anchor_vector_is_embedded_once_across_calls(self):
        manager, client = self._make_manager()
        self._seed(manager)
        client.calls.clear()
        search_calls = self._install_search_spy(manager)

        first = asyncio.run(manager.recall_async(INTENT_QUERY, min_score=0.4))
        second = asyncio.run(manager.recall_async(INTENT_QUERY, min_score=0.4))

        self.assertEqual(first, 1)
        self.assertEqual(second, 0)
        self.assertEqual(len(search_calls), 2)
        self.assertEqual(client.calls.count(ANCHOR_TEXT), 1)
        self.assertTrue(manager.get_stats()["recall_gate"]["anchor_cached"])

    def test_concurrent_first_calls_embed_anchor_only_once(self):
        manager, client = self._make_manager()
        search_calls = self._install_search_spy(manager)

        async def run_concurrently():
            return await asyncio.gather(
                *(manager.recall_async(INTENT_QUERY, min_score=0.4) for _ in range(3))
            )

        results = asyncio.run(run_concurrently())

        self.assertEqual(results, [0, 0, 0])
        self.assertEqual(len(search_calls), 3)
        self.assertEqual(client.calls.count(ANCHOR_TEXT), 1)

    # ------------------------------------------------------------------
    # embedding 异常：必须抛出，不能伪装成“无需回忆”
    # ------------------------------------------------------------------

    def test_anchor_embedding_failure_raises_and_is_retried(self):
        manager, client = self._make_manager()
        self._seed(manager)
        search_calls = self._install_search_spy(manager)
        client.calls.clear()
        client.error = ConnectionError("embedding service down")

        with self.assertRaises(RuntimeError) as ctx:
            asyncio.run(manager.recall_async(INTENT_QUERY, min_score=0.4))

        self.assertIn("回忆门控计算 embedding 失败", str(ctx.exception))
        self.assertIsInstance(ctx.exception.__cause__, ConnectionError)
        self.assertEqual(search_calls, [])
        self.assertIsNone(manager._recall_intent_vector)
        self.assertEqual(manager.recall_manager.active_recalls, {})
        self.assertFalse(manager.get_stats()["recall_gate"]["anchor_cached"])

        # 服务恢复后重新计算锚点并正常检索，失败没有导致门控被永久关闭
        client.error = None
        self.assertEqual(asyncio.run(manager.recall_async(INTENT_QUERY, min_score=0.4)), 1)
        self.assertEqual(client.calls.count(ANCHOR_TEXT), 2)
        self.assertEqual(len(search_calls), 1)

    def test_query_embedding_failure_raises_without_search(self):
        manager, client = self._make_manager()
        self._seed(manager)
        # 预热锚点缓存，让失败发生在用户输入 embedding 上
        self.assertEqual(asyncio.run(manager.recall_async(INTENT_QUERY, min_score=0.4)), 1)
        search_calls = self._install_search_spy(manager)
        client.error = ConnectionError("embedding service down")

        with self.assertRaises(RuntimeError) as ctx:
            asyncio.run(manager.recall_async(INTENT_QUERY, min_score=0.4))

        self.assertIn("回忆门控计算 embedding 失败", str(ctx.exception))
        self.assertIsInstance(ctx.exception.__cause__, ConnectionError)
        self.assertEqual(search_calls, [])

    def test_dimension_mismatch_raises_instead_of_silent_skip(self):
        manager, client = self._make_manager(client=MismatchedDimensionClient())
        self._seed(manager)
        search_calls = self._install_search_spy(manager)

        with self.assertRaises(RuntimeError) as ctx:
            asyncio.run(manager.recall_async(INTENT_QUERY, min_score=0.4))

        self.assertIn("维度不一致", str(ctx.exception))
        self.assertEqual(search_calls, [])
        self.assertEqual(manager.recall_manager.active_recalls, {})

    # ------------------------------------------------------------------
    # 旧同步后端
    # ------------------------------------------------------------------

    def test_legacy_sync_backend_recall_triggers_and_caches_anchor(self):
        manager, model, collection = self._make_legacy_manager()

        first = manager.recall(INTENT_QUERY, n_results=3, min_score=0.4)

        self.assertEqual(first, 1)
        self.assertEqual(len(collection.query_calls), 1)
        self.assertEqual(
            model.calls,
            [ANCHOR_TEXT, INTENT_QUERY, f"用户: {INTENT_QUERY}"],
        )
        self.assertEqual(manager.get_stats()["recall"]["active_count"], 1)
        self.assertEqual(manager.get_stats()["conversations"]["total_conversations"], 1)
        self.assertIn("先备份数据，再切换版本。", manager.get_recalled_prompt())

        second = manager.recall(INTENT_QUERY, min_score=0.4)
        self.assertEqual(second, 0)
        self.assertEqual(len(collection.query_calls), 2)
        self.assertEqual(model.calls.count(ANCHOR_TEXT), 1)

    def test_legacy_sync_backend_below_threshold_skips_search(self):
        manager, model, collection = self._make_legacy_manager(recall_config={"threshold": 0.8})

        result = manager.recall(BELOW_QUERY, min_score=0.4)

        self.assertEqual(result, 0)
        self.assertEqual(model.calls, [ANCHOR_TEXT, BELOW_QUERY])
        self.assertEqual(collection.query_calls, [])
        self.assertEqual(manager.recall_manager.active_recalls, {})

    def test_legacy_sync_backend_embedding_failure_raises(self):
        manager, model, collection = self._make_legacy_manager()
        model.error = ConnectionError("local embedding model unavailable")

        with self.assertRaises(RuntimeError) as ctx:
            manager.recall(INTENT_QUERY, min_score=0.4)

        self.assertIn("回忆门控计算 embedding 失败", str(ctx.exception))
        self.assertIsInstance(ctx.exception.__cause__, ConnectionError)
        self.assertEqual(collection.query_calls, [])
        self.assertIsNone(manager._recall_intent_vector)

    # ------------------------------------------------------------------
    # 配置与既有统计接口
    # ------------------------------------------------------------------

    def test_defaults_nested_config_and_existing_stats_keys(self):
        manager, _ = self._make_manager()
        stats = manager.get_stats()
        self.assertEqual(
            stats["recall_gate"],
            {"enabled": True, "threshold": 0.36, "anchor_cached": False},
        )
        for key in ("rules", "conversations", "recall"):
            self.assertIn(key, stats)
        self.assertEqual(
            stats["rules"],
            {"user_rules_count": 0, "project_conventions_count": 0},
        )
        self.assertIn("total_conversations", stats["conversations"])
        self.assertIn("active_count", stats["recall"])
        self.assertEqual(manager.get_memory_prompt(), "")

        nested, _ = self._make_manager(
            recall_config={"recall": {"enabled": False, "threshold": 0.5}}
        )
        self.assertEqual(
            nested.get_stats()["recall_gate"],
            {"enabled": False, "threshold": 0.5, "anchor_cached": False},
        )

    def test_invalid_recall_config_is_rejected_explicitly(self):
        invalid_configs = [
            {"threshold": 1.5},
            {"threshold": -0.1},
            {"threshold": "0.5"},
            {"threshold": True},
            {"enabled": "false"},
            {"recall": "not-a-dict"},
            [],
        ]
        for config in invalid_configs:
            with self.subTest(config=config):
                with self.assertRaises(ValueError):
                    self._make_manager(recall_config=config)

    def test_sync_recall_on_async_backend_still_raises_before_embedding(self):
        manager, client = self._make_manager()

        with self.assertRaises(RuntimeError) as ctx:
            manager.recall(INTENT_QUERY)

        self.assertIn("recall_async", str(ctx.exception))
        self.assertEqual(client.calls, [])


if __name__ == "__main__":
    unittest.main()
