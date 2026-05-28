"""LorebookManager:协调 entries(来自 config) + 向量 + 匹配 + 注入。"""

from __future__ import annotations

import random
from typing import Any

from .injector import build_injection
from .matcher import scan_keywords
from .models import (
    Entry,
    InjectionResult,
    TriggerState,
    TRIGGER_VECTOR,
    TRIGGER_CONSTANT,
)
from .recursive import recursive_expand
from .storage import get_data_dir
from .vector import VectorStore


class LorebookManager:
    """世界书管理器。"""

    def __init__(self, config: Any | None = None) -> None:
        # config 是 AstrBotConfig(继承 dict),可能为 None
        self.config = config
        self.entries: list[Entry] = []
        self._entry_map: dict[str, Entry] = {}
        self._vector: VectorStore | None = None
        # session_id -> TriggerState
        self._states: dict[str, TriggerState] = {}

    # ---------- 生命周期 ----------

    async def initialize(self) -> None:
        """从 config 加载 entries 并准备向量。"""
        self._reload_entries_from_config()
        await self._maybe_build_vectors()

    async def reload(self) -> None:
        """重新从 config 加载(用户在 dashboard 改了配置后调用)。

        AstrBot 在 dashboard 保存配置后,插件内存里的 self.config 对象
        不一定会自动同步,这里尝试从磁盘强制重读一次,保证 reload 拿到最新值。
        """
        self._refresh_config_from_disk()
        self._reload_entries_from_config()
        await self._maybe_build_vectors()

    def _refresh_config_from_disk(self) -> None:
        """尝试从磁盘重新读取插件配置文件,覆盖内存 config 的内容。

        AstrBot 配置存放在 data/config/<plugin_name>_config.json。
        读不到就静默跳过,沿用内存里的 config。
        """
        if self.config is None:
            return
        try:
            from .storage import PLUGIN_NAME

            try:
                from astrbot.core.utils.astrbot_path import get_astrbot_data_path  # type: ignore
                base = get_astrbot_data_path()
            except Exception:
                base = "data"

            import json
            import os

            # 兼容几种可能的配置文件命名
            candidates = [
                os.path.join(base, "config", f"{PLUGIN_NAME}_config.json"),
                os.path.join(base, "config", f"{PLUGIN_NAME}.json"),
            ]
            for path in candidates:
                if os.path.exists(path):
                    with open(path, "r", encoding="utf-8") as f:
                        disk_cfg = json.load(f)
                    if isinstance(disk_cfg, dict):
                        # 原地更新,保留 self.config 的对象引用和 save_config 方法
                        self.config.clear()
                        self.config.update(disk_cfg)
                    return
        except Exception:
            # 读盘失败不影响,沿用内存 config
            pass

    def _reload_entries_from_config(self) -> None:
        """从 config 加载 entries。template_list 不会自动生成 id,
        这里给没 id 的补一个并写回 config,保证 sticky/cooldown 状态稳定。"""
        from .models import _new_id

        raw_list: list = []
        if self.config is not None:
            raw_list = list(self.config.get("entries", []) or [])

        needs_persist = False
        self.entries = []
        for raw in raw_list:
            if not isinstance(raw, dict):
                continue
            if not raw.get("id"):
                raw["id"] = _new_id()
                needs_persist = True
            # template_list 自带 __template_key 字段,from_dict 会自动过滤
            self.entries.append(Entry.from_dict(raw))

        if needs_persist and self.config is not None:
            self.config["entries"] = raw_list
            save = getattr(self.config, "save_config", None)
            if callable(save):
                try:
                    save()
                except Exception:
                    pass

        self._entry_map = {e.id: e for e in self.entries}

    async def _maybe_build_vectors(self) -> None:
        vcfg = {}
        if self.config is not None:
            vcfg = self.config.get("vector") or {}
        if not vcfg.get("enabled"):
            self._vector = None
            return
        try:
            cache_path = get_data_dir() / "vectors.json"
            self._vector = VectorStore(vcfg, cache_path)
            await self._vector.build(self.entries)
        except Exception:
            self._vector = None

    # ---------- entries 写回 ----------

    async def save_entries(self, entries: list[dict[str, Any]]) -> None:
        """覆盖式写入 entries 到 config,并 save_config 持久化。"""
        if self.config is None:
            return
        self.config["entries"] = entries
        save = getattr(self.config, "save_config", None)
        if callable(save):
            try:
                save()
            except Exception:
                pass
        await self.reload()

    async def append_entries(self, new_entries: list[dict[str, Any]]) -> int:
        """追加条目(用于 /lore_import)。返回新增数量。"""
        if self.config is None:
            return 0
        existing = list(self.config.get("entries", []) or [])
        existing.extend(new_entries)
        await self.save_entries(existing)
        return len(new_entries)

    # ---------- 触发状态 ----------

    def _state_for(self, session_id: str) -> TriggerState:
        isolated = True
        if self.config is not None:
            isolated = bool(self.config.get("session_isolation", True))
        if not isolated:
            session_id = "__global__"
        state = self._states.get(session_id)
        if state is None:
            state = TriggerState()
            self._states[session_id] = state
        return state

    def _tick_state(self, state: TriggerState) -> None:
        for k in list(state.sticky_remaining.keys()):
            state.sticky_remaining[k] -= 1
            if state.sticky_remaining[k] <= 0:
                state.sticky_remaining.pop(k, None)
        for k in list(state.cooldown_remaining.keys()):
            state.cooldown_remaining[k] -= 1
            if state.cooldown_remaining[k] <= 0:
                state.cooldown_remaining.pop(k, None)

    # ---------- 扫描文本构造 ----------

    @staticmethod
    def build_scan_text(
        current: str,
        contexts: list[dict[str, Any]] | None,
        scan_depth: int,
    ) -> str:
        parts: list[str] = []
        if contexts and scan_depth > 0:
            for msg in contexts[-scan_depth:]:
                if not isinstance(msg, dict):
                    continue
                role = msg.get("role")
                if role not in ("user", "assistant"):
                    continue
                content = msg.get("content")
                if isinstance(content, str):
                    parts.append(content)
                elif isinstance(content, list):
                    for item in content:
                        if isinstance(item, dict) and item.get("type") == "text":
                            parts.append(item.get("text", ""))
        if current:
            parts.append(current)
        return "\n".join(p for p in parts if p)

    # ---------- 核心搜索 ----------

    async def search(
        self,
        *,
        prompt: str,
        contexts: list[dict[str, Any]] | None = None,
        session_id: str = "__default__",
        persona_id: str = "",
        ignore_persona: bool = False,
    ) -> InjectionResult:
        if self.config is None or not self.config.get("enabled", True):
            return InjectionResult()
        if not self.entries:
            return InjectionResult()

        # 人格过滤: 空 personas 列表 = 全局生效; 否则要求 persona_id 在列表中
        # ignore_persona=True 时跳过过滤(供 /lore_test all 调试用)
        if ignore_persona:
            effective_entries = list(self.entries)
        else:
            effective_entries = [
                e for e in self.entries
                if not e.personas or persona_id in e.personas
            ]
        if not effective_entries:
            return InjectionResult()

        scan_depth_global = int(self.config.get("scan_depth", 4))
        case_sensitive = bool(self.config.get("case_sensitive", False))
        whole_word = bool(self.config.get("match_whole_words", False))

        scan_text = self.build_scan_text(prompt, contexts, scan_depth_global)

        state = self._state_for(session_id)

        # 1. 关键词 + 常驻
        kw_hits = scan_keywords(
            effective_entries,
            scan_text,
            case_sensitive=case_sensitive,
            whole_word=whole_word,
        )

        # 2. 向量
        vec_hits: list[Entry] = []
        if self._vector is not None:
            try:
                scored = await self._vector.search(scan_text, effective_entries)
                vec_hits = [e for e, _ in scored]
            except Exception:
                vec_hits = []

        # 3. 合并去重
        seen_ids: set[str] = set()
        primary_hits: list[Entry] = []
        for e in kw_hits + vec_hits:
            if e.id in seen_ids:
                continue
            seen_ids.add(e.id)
            primary_hits.append(e)

        # 4. 概率 + 冷却
        filtered: list[Entry] = []
        for e in primary_hits:
            if state.cooldown_remaining.get(e.id):
                continue
            if e.trigger_mode != TRIGGER_CONSTANT and e.probability < 100:
                if random.randint(1, 100) > e.probability:
                    continue
            filtered.append(e)

        # 5. sticky 残留(同时校验人格,避免切换人格后带入上一个人格的粘性条目)
        effective_ids = {e.id for e in effective_entries}
        for sid in list(state.sticky_remaining.keys()):
            if sid in self._entry_map and sid not in seen_ids and sid in effective_ids:
                e = self._entry_map[sid]
                if e.enabled:
                    filtered.append(e)
                    seen_ids.add(sid)
                else:
                    state.sticky_remaining.pop(sid, None)

        # 6. 递归(同样限定在当前人格可见的条目内,防止跨人格泄漏)
        max_recursion = int(self.config.get("max_recursion_depth", 3))
        if max_recursion > 0 and filtered:
            expanded = recursive_expand(
                filtered,
                effective_entries,
                max_depth=max_recursion,
                case_sensitive=case_sensitive,
                whole_word=whole_word,
            )
        else:
            expanded = filtered

        # 7. 构建注入
        result = build_injection(
            expanded,
            token_budget=int(self.config.get("token_budget", 1500)),
            min_activations=int(self.config.get("min_activations", 0)),
            wrap_template=self.config.get(
                "wrap_template", "[Lorebook]\n{content}\n[/Lorebook]"
            ),
            entry_template=self.config.get(
                "entry_template", "## {title}\n{content}"
            ),
            default_position=self.config.get("default_position", "after_main"),
            default_depth=int(self.config.get("default_depth", 0)),
        )

        # 8. 更新 sticky / cooldown
        self._tick_state(state)
        for e in result.matched_entries:
            if e.sticky > 0:
                state.sticky_remaining[e.id] = e.sticky
            if e.cooldown > 0:
                state.cooldown_remaining[e.id] = e.cooldown

        return result
