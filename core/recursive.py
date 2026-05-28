"""递归扫描。

命中的条目自身 content 作为下一轮 scan 文本,继续触发其它条目。
通过 visited 集合防循环,通过 max_depth 限制递归深度。
prevent_recursion=True 的条目命中后不再贡献新文本(防止过度联想)。
"""

from __future__ import annotations

from .matcher import scan_keywords
from .models import Entry


def recursive_expand(
    initial_hits: list[Entry],
    all_entries: list[Entry],
    *,
    max_depth: int,
    case_sensitive: bool = False,
    whole_word: bool = False,
) -> list[Entry]:
    """从初始命中开始递归扩展。

    Returns: 包含初始命中 + 所有递归触发的条目,按发现顺序、已去重。
    """
    visited: set[str] = set()
    ordered: list[Entry] = []
    # 当前轮要扫的条目(它们的内容会作为下一轮 text)
    frontier: list[Entry] = []

    for e in initial_hits:
        if e.id in visited:
            continue
        visited.add(e.id)
        ordered.append(e)
        if e.recursion_enabled and not e.prevent_recursion:
            frontier.append(e)

    depth = 0
    candidates = [e for e in all_entries if e.id not in visited and e.enabled]

    while frontier and depth < max_depth and candidates:
        # 用本轮 frontier 所有条目的 content 拼成扫描文本
        scan_text = "\n".join(e.content for e in frontier if e.content)
        if not scan_text:
            break

        new_hits = scan_keywords(
            candidates,
            scan_text,
            case_sensitive=case_sensitive,
            whole_word=whole_word,
        )

        next_frontier: list[Entry] = []
        for e in new_hits:
            if e.id in visited:
                continue
            visited.add(e.id)
            ordered.append(e)
            if e.recursion_enabled and not e.prevent_recursion:
                next_frontier.append(e)

        if not next_frontier:
            break

        frontier = next_frontier
        candidates = [e for e in candidates if e.id not in visited]
        depth += 1

    return ordered
