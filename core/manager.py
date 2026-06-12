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


    @staticmethod
    def _entry_bindings(entry: Entry) -> set[str]:
        """返回条目绑定的人格集合。空集合代表全局条目。"""
        bindings: set[str] = set()
        if entry.owner_persona:
            bindings.add(str(entry.owner_persona).strip())
        for p in entry.personas or []:
            if p:
                bindings.add(str(p).strip())
        return {p for p in bindings if p}

    @classmethod
    def _entry_visible_for_persona(cls, entry: Entry, persona_id: str) -> bool:
        bindings = cls._entry_bindings(entry)
        return not bindings or persona_id in bindings

    @staticmethod
    def _stringify_list_value(value: Any) -> str:
        if isinstance(value, list):
            return "、".join(str(x).strip() for x in value if str(x).strip())
        if isinstance(value, str):
            return "、".join(x.strip() for x in value.replace("，", ",").replace("、", ",").split(",") if x.strip())
        return ""

    @staticmethod
    def _split_label_parts(value: str) -> list[str]:
        """拆分人工/旧版生成的展示名，避免 world_name 里混进整段标签后越叠越长。"""
        text = str(value or "").strip()
        if not text:
            return []
        normalized = text.replace("|", "｜")
        return [x.strip() for x in normalized.split("｜") if x.strip()]

    @classmethod
    def _clean_world_name(cls, value: Any) -> str:
        """world_name 只保留世界书/角色名本身。

        有些旧配置会把自动展示名误写进 world_name，形成
        “谢赢｜过去｜关键词”这种复合值，下一次自动生成就会变成
        “谢赢｜谢赢｜过去｜关键词｜过去｜关键词”。这里做一次兜底清理。
        """
        raw = str(value or "").strip()
        parts = cls._split_label_parts(raw)
        trigger_words = {"关键词", "常驻", "向量", "keyword", "constant", "vector"}
        if len(parts) >= 2 and any(p in trigger_words for p in parts):
            return parts[0]
        return raw

    @staticmethod
    def _same_label_text(a: str, b: str) -> bool:
        return str(a or "").strip().lower() == str(b or "").strip().lower()

    def _build_display_label(self, raw: dict[str, Any]) -> str:
        """生成 WebUI 折叠列表显示名。"""
        enabled = bool(raw.get("enabled", True))
        owner = str(raw.get("owner_persona", "") or "").strip()
        if not owner:
            owner = self._stringify_list_value(raw.get("personas", ""))
        owner = owner or "全局"

        world = self._clean_world_name(raw.get("world_name", ""))
        title = str(raw.get("title", "") or "").strip()

        trigger = str(raw.get("trigger_mode", "keyword") or "keyword").strip()
        trigger_label = {
            "constant": "常驻",
            "keyword": "关键词",
            "vector": "向量",
        }.get(trigger, trigger)

        parts: list[str] = []
        if owner:
            parts.append(owner)
        if world and not self._same_label_text(world, owner):
            parts.append(world)
        if title and not self._same_label_text(title, world):
            parts.append(title)
        if len(parts) <= 1 and not title and not world:
            parts.append("未命名条目")
        parts.append(trigger_label)

        prefix = "停用｜" if not enabled else ""
        return prefix + "｜".join(parts)

    def _normalize_template_key(self, raw: dict[str, Any]) -> bool:
        """把旧版通用模板尽量迁移到更具体的模板。

        如果当前 WebUI 暂时不支持 display_item，折叠状态至少不会全都显示
        “通用世界书条目”，而会显示“角色/机器人条目、全局世界观条目、常驻规则条目”。
        """
        trigger = str(raw.get("trigger_mode", "keyword") or "keyword").strip()
        has_owner = bool(str(raw.get("owner_persona", "") or "").strip()) or bool(
            self._stringify_list_value(raw.get("personas", ""))
        )
        wanted = "constant_entry" if trigger == TRIGGER_CONSTANT else ("role_entry" if has_owner else "global_entry")
        current = str(raw.get("__template_key", "") or "").strip()
        if current in ("", "entry"):
            raw["__template_key"] = wanted
            return True
        return False

    def _normalize_raw_entry(self, raw: dict[str, Any]) -> bool:
        """补齐/刷新 UI 展示字段。返回是否修改了 raw。"""
        changed = False

        # 新 schema 字段兼容老配置
        for key, default in (
            ("display_label", ""),
            ("world_name", ""),
            ("owner_persona", ""),
        ):
            if key not in raw:
                raw[key] = default
                changed = True

        cleaned_world = self._clean_world_name(raw.get("world_name", ""))
        if cleaned_world != str(raw.get("world_name", "") or "").strip():
            raw["world_name"] = cleaned_world
            changed = True

        if self._normalize_template_key(raw):
            changed = True

        auto_display = True
        if self.config is not None:
            auto_display = bool(self.config.get("auto_display_label", True))
        if auto_display:
            label = self._build_display_label(raw)
            if raw.get("display_label") != label:
                raw["display_label"] = label
                changed = True
        elif not raw.get("display_label"):
            raw["display_label"] = self._build_display_label(raw)
            changed = True

        return changed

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
            if self._normalize_raw_entry(raw):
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
        for k in list(state.activation_remaining.keys()):
            state.activation_remaining[k] -= 1
            if state.activation_remaining[k] <= 0:
                state.activation_remaining.pop(k, None)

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

        # 人格过滤: owner_persona/personas 都为空 = 全局生效; 否则要求当前 persona_id 命中绑定
        # ignore_persona=True 时跳过过滤(供 /lore_test all 调试用)
        if ignore_persona:
            effective_entries = list(self.entries)
        else:
            effective_entries = [
                e for e in self.entries
                if self._entry_visible_for_persona(e, persona_id)
            ]
        if not effective_entries:
            return InjectionResult()

        scan_depth_global = int(self.config.get("scan_depth", 4))
        case_sensitive = bool(self.config.get("case_sensitive", False))
        whole_word = bool(self.config.get("match_whole_words", False))
        trigger_current_only = bool(self.config.get("trigger_current_only", True))
        activation_keep_rounds = max(0, int(self.config.get("activation_keep_rounds", 0)))
        activation_max_silent_rounds = max(0, int(self.config.get("activation_max_silent_rounds", 5)))

        full_scan_text = self.build_scan_text(prompt, contexts, scan_depth_global)
        # 关键改动: 默认只用当前这一轮用户消息作为触发源。
        # 这样旧 QQ 上下文里曾经出现过的人名,不会在后续每一轮反复命中。
        scan_text = prompt if trigger_current_only else full_scan_text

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

        # 3. 合并去重: primary_hits 代表“本轮新触发”,后续 residual 不会刷新 sticky/cooldown
        seen_ids: set[str] = set()
        primary_hits: list[Entry] = []
        for e in kw_hits + vec_hits:
            if e.id in seen_ids:
                continue
            seen_ids.add(e.id)
            primary_hits.append(e)

        # 4. 概率 + 冷却
        filtered: list[Entry] = []
        fresh_trigger_ids: set[str] = set()
        for e in primary_hits:
            if state.cooldown_remaining.get(e.id):
                continue
            if e.trigger_mode != TRIGGER_CONSTANT and e.probability < 100:
                if random.randint(1, 100) > e.probability:
                    continue
            filtered.append(e)
            fresh_trigger_ids.add(e.id)

        # 5. activation/sticky 残留。只作为“余温”注入,不会在第 8 步刷新自身轮次。
        effective_ids = {e.id for e in effective_entries}

        for sid in list(state.activation_remaining.keys()):
            if sid in self._entry_map and sid not in seen_ids and sid in effective_ids:
                e = self._entry_map[sid]
                if e.enabled:
                    filtered.append(e)
                    seen_ids.add(sid)
                else:
                    state.activation_remaining.pop(sid, None)
            elif sid not in effective_ids:
                state.activation_remaining.pop(sid, None)

        for sid in list(state.sticky_remaining.keys()):
            if sid in self._entry_map and sid not in seen_ids and sid in effective_ids:
                e = self._entry_map[sid]
                if e.enabled:
                    filtered.append(e)
                    seen_ids.add(sid)
                else:
                    state.sticky_remaining.pop(sid, None)
            elif sid not in effective_ids:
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

        # 8. 更新 activation / sticky / cooldown
        # 只允许“本轮新触发”的条目刷新状态；残留条目不再给自己续命。
        self._tick_state(state)
        cap = activation_max_silent_rounds
        for e in result.matched_entries:
            if e.id not in fresh_trigger_ids:
                continue

            if e.trigger_mode != TRIGGER_CONSTANT and activation_keep_rounds > 0:
                state.activation_remaining[e.id] = (
                    min(activation_keep_rounds, cap) if cap > 0 else activation_keep_rounds
                )

            if e.sticky > 0:
                if e.trigger_mode == TRIGGER_CONSTANT or cap <= 0:
                    state.sticky_remaining[e.id] = e.sticky
                else:
                    state.sticky_remaining[e.id] = min(e.sticky, cap)

            if e.cooldown > 0:
                state.cooldown_remaining[e.id] = e.cooldown

        return result
