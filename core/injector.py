"""注入构建。

输入命中的条目列表,产出三类注入文本:
  - before_main: 拼到 system_prompt 头部
  - after_main:  拼到 system_prompt 尾部
  - at_depth:    插入到 contexts(对话历史)的指定深度

处理:
  1. 分组互斥(同 group 内只保留 group_weight 最大的一条)
  2. 按 priority 降序排
  3. token 预算控制(min_activations 强制保底)
  4. 按 position 分组拼装
"""

from __future__ import annotations

from typing import Iterable

from .models import (
    Entry,
    InjectionResult,
    POS_AFTER_MAIN,
    POS_AT_DEPTH,
    POS_BEFORE_MAIN,
)


# 简单 token 估算:GPT/Claude 系列,英文 ~4 字符/token,中文 ~1.5 字符/token
# 这里取保守估计,每个字符约 0.5 token
def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    n_cjk = sum(1 for c in text if ord(c) > 127)
    n_ascii = len(text) - n_cjk
    # 中文 ~1 token/字,英文 ~4 字符/token
    return int(n_cjk + n_ascii / 4) + 1


def _resolve_groups(entries: list[Entry]) -> list[Entry]:
    """同 group 内只保留 group_weight 最高的一条。空 group 不参与互斥。"""
    seen_groups: dict[str, Entry] = {}
    survivors: list[Entry] = []
    for e in entries:
        if not e.group:
            survivors.append(e)
            continue
        winner = seen_groups.get(e.group)
        if winner is None or e.group_weight > winner.group_weight:
            seen_groups[e.group] = e
    survivors.extend(seen_groups.values())
    # 保持原序(以 priority 为主)
    survivors.sort(key=lambda x: x.priority, reverse=True)
    return survivors


def _render_entry(entry: Entry, entry_template: str) -> str:
    return (
        entry_template
        .replace("{title}", entry.title or "")
        .replace("{content}", entry.content or "")
    )


def build_injection(
    entries: Iterable[Entry],
    *,
    token_budget: int,
    min_activations: int,
    wrap_template: str,
    entry_template: str,
    default_position: str,
    default_depth: int,
) -> InjectionResult:
    """构建注入结果。"""

    result = InjectionResult()

    # 1. 去重 + 分组互斥
    seen_ids: set[str] = set()
    deduped: list[Entry] = []
    for e in entries:
        if e.id in seen_ids:
            continue
        seen_ids.add(e.id)
        deduped.append(e)
    survivors = _resolve_groups(deduped)

    if not survivors:
        return result

    # 2. token 预算控制
    used_tokens = 0
    chosen: list[Entry] = []
    for idx, e in enumerate(survivors):
        rendered = _render_entry(e, entry_template)
        cost = estimate_tokens(rendered)
        # 强制保底前 N 条
        if idx < min_activations:
            chosen.append(e)
            used_tokens += cost
            continue
        if used_tokens + cost <= token_budget:
            chosen.append(e)
            used_tokens += cost
        else:
            result.dropped_by_budget.append(e)

    if not chosen:
        return result

    result.matched_entries = chosen

    # 3. 按 position 分桶
    before: list[Entry] = []
    after: list[Entry] = []
    at_depth_buckets: dict[int, list[Entry]] = {}

    for e in chosen:
        pos = e.position or default_position
        if pos == POS_BEFORE_MAIN:
            before.append(e)
        elif pos == POS_AT_DEPTH:
            d = e.depth if e.depth is not None else default_depth
            at_depth_buckets.setdefault(d, []).append(e)
        else:  # AFTER_MAIN
            after.append(e)

    # 4. 渲染每一桶
    def _join(items: list[Entry]) -> str:
        if not items:
            return ""
        body = "\n\n".join(_render_entry(e, entry_template) for e in items)
        return wrap_template.replace("{content}", body)

    result.before_main = _join(before)
    result.after_main = _join(after)
    for depth, items in sorted(at_depth_buckets.items()):
        text = _join(items)
        if text:
            result.at_depth.append((depth, text))

    return result
