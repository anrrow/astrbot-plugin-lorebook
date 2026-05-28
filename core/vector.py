"""向量语义检索。

通过 OpenAI 兼容的 /v1/embeddings 接口实现,默认硅基流动免费 embedding。
本地向量缓存到 data/plugin_data/astrbot_plugin_lorebook/vectors.json,
模型/内容变化时自动失效重算。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .models import Entry, TRIGGER_VECTOR


def _hash_text(text: str, model: str) -> str:
    h = hashlib.sha256()
    h.update(model.encode("utf-8"))
    h.update(b"\x00")
    h.update(text.encode("utf-8"))
    return h.hexdigest()


def _cosine(a: list[float], b: list[float]) -> float:
    """纯 Python 余弦相似度,避免强依赖 numpy。"""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na == 0 or nb == 0:
        return 0.0
    return dot / ((na ** 0.5) * (nb ** 0.5))


class VectorStore:
    """向量存储 + 检索。"""

    def __init__(self, config: dict[str, Any], cache_path: Path) -> None:
        self.config = config
        self.cache_path = cache_path
        # text_hash -> embedding
        self._cache: dict[str, list[float]] = {}
        # entry_id -> text_hash
        self._entry_index: dict[str, str] = {}
        self._loaded = False
        self._lock = asyncio.Lock()

    # ---------- 持久化缓存 ----------

    def load_cache(self) -> None:
        if not self.cache_path.exists():
            return
        try:
            with self.cache_path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            self._cache = data.get("vectors", {})
            self._entry_index = data.get("index", {})
        except (OSError, json.JSONDecodeError):
            self._cache = {}
            self._entry_index = {}

    def save_cache(self) -> None:
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            with self.cache_path.open("w", encoding="utf-8") as f:
                json.dump(
                    {"vectors": self._cache, "index": self._entry_index},
                    f,
                    ensure_ascii=False,
                )
        except OSError:
            pass

    # ---------- 远程 embedding 调用 ----------

    async def _encode(self, texts: list[str]) -> list[list[float]]:
        """调用 OpenAI 兼容的 /v1/embeddings。"""
        if not texts:
            return []

        api_base = (self.config.get("api_base") or "").rstrip("/")
        api_key = self.config.get("api_key") or ""
        model = self.config.get("model") or "BAAI/bge-m3"

        if not api_base:
            raise RuntimeError("vector.api_base 未配置")
        if not api_key:
            raise RuntimeError("vector.api_key 未配置")

        url = f"{api_base}/embeddings"
        payload = json.dumps({"model": model, "input": texts}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )

        loop = asyncio.get_running_loop()

        def _do() -> list[list[float]]:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read()
            data = json.loads(body)
            items = data.get("data") or []
            items.sort(key=lambda x: x.get("index", 0))
            return [it["embedding"] for it in items]

        return await loop.run_in_executor(None, _do)

    # ---------- build / search ----------

    async def build(self, entries: list[Entry]) -> None:
        """为所有 vector 模式的条目准备向量。已缓存的跳过。"""
        if not self.config.get("enabled"):
            return

        async with self._lock:
            if not self._loaded:
                self.load_cache()
                self._loaded = True

            model = self.config.get("model") or ""

            todo_texts: list[str] = []
            todo_hashes: list[str] = []
            new_entry_index: dict[str, str] = {}

            for e in entries:
                if not e.enabled or not e.vector_enabled:
                    continue
                if e.trigger_mode != TRIGGER_VECTOR:
                    continue
                text = (e.title + "\n" + e.content).strip()
                if not text:
                    continue
                h = _hash_text(text, model)
                new_entry_index[e.id] = h
                if h not in self._cache and h not in todo_hashes:
                    todo_texts.append(text)
                    todo_hashes.append(h)

            if todo_texts:
                try:
                    # 分批,大多数 embedding API 单次最多 16-100 条
                    batch_size = 16
                    for i in range(0, len(todo_texts), batch_size):
                        batch_texts = todo_texts[i:i + batch_size]
                        batch_hashes = todo_hashes[i:i + batch_size]
                        vecs = await self._encode(batch_texts)
                        for h, v in zip(batch_hashes, vecs):
                            self._cache[h] = v
                except Exception:
                    # 编码失败不影响主流程
                    pass

            self._entry_index = new_entry_index

            # 清理孤儿向量
            used = set(new_entry_index.values())
            self._cache = {k: v for k, v in self._cache.items() if k in used}

            self.save_cache()

    async def search(
        self, query: str, entries: list[Entry]
    ) -> list[tuple[Entry, float]]:
        """对 query 做向量检索,返回 (entry, score),按分数降序。"""
        if not self.config.get("enabled") or not query.strip():
            return []

        vector_entries = [
            e for e in entries
            if e.enabled
            and e.vector_enabled
            and e.trigger_mode == TRIGGER_VECTOR
            and e.id in self._entry_index
        ]
        if not vector_entries:
            return []

        try:
            qvec_list = await self._encode([query])
        except Exception:
            return []
        if not qvec_list:
            return []
        q = qvec_list[0]

        threshold = float(self.config.get("threshold", 0.65))
        top_k = int(self.config.get("top_k", 5))

        scored: list[tuple[Entry, float]] = []
        for e in vector_entries:
            h = self._entry_index.get(e.id)
            v = self._cache.get(h) if h else None
            if not v:
                continue
            score = _cosine(q, v)
            entry_th = e.vector_threshold if e.vector_threshold >= 0 else threshold
            if score >= entry_th:
                scored.append((e, score))

        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:top_k]
