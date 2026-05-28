"""关键词匹配。

支持:
  - 普通子串匹配(默认不区分大小写)
  - 正则匹配(use_regex=True,或关键词以 /.../ 包裹)
  - 整词匹配(英文)
  - and / or / not_all / not_any 组合逻辑(主关键词 + 次关键词)
"""

from __future__ import annotations

import re
from typing import Iterable

from .models import (
    Entry,
    LOGIC_AND,
    LOGIC_OR,
    LOGIC_NOT_ALL,
    LOGIC_NOT_ANY,
    TRIGGER_CONSTANT,
    TRIGGER_KEYWORD,
)


def _compile_keyword(
    kw: str, use_regex: bool, case_sensitive: bool, whole_word: bool
) -> re.Pattern | None:
    """编译一个关键词为正则。空串返回 None。"""
    if not kw:
        return None
    flags = 0 if case_sensitive else re.IGNORECASE

    # 显式 /pattern/ 写法,强制按正则
    if len(kw) >= 2 and kw.startswith("/") and kw.endswith("/"):
        pattern = kw[1:-1]
        try:
            return re.compile(pattern, flags)
        except re.error:
            return None

    if use_regex:
        try:
            return re.compile(kw, flags)
        except re.error:
            return None

    # 普通子串
    if whole_word:
        # \b 对 ASCII 词边界有效,中文场景退化为子串
        if any(ord(c) > 127 for c in kw):
            return re.compile(re.escape(kw), flags)
        return re.compile(rf"\b{re.escape(kw)}\b", flags)
    return re.compile(re.escape(kw), flags)


def _any_match(patterns: Iterable[re.Pattern | None], text: str) -> bool:
    for p in patterns:
        if p is not None and p.search(text):
            return True
    return False


def _all_match(patterns: Iterable[re.Pattern | None], text: str) -> bool:
    valid = [p for p in patterns if p is not None]
    if not valid:
        return False
    return all(p.search(text) for p in valid)


def entry_matches(
    entry: Entry,
    text: str,
    *,
    case_sensitive: bool = False,
    whole_word: bool = False,
) -> bool:
    """判断 entry 是否在 text 中被触发(仅看关键词,不含向量/常驻/概率)。"""
    if entry.trigger_mode == TRIGGER_CONSTANT:
        return True
    if entry.trigger_mode != TRIGGER_KEYWORD:
        return False
    if not entry.keywords:
        return False

    primary = [
        _compile_keyword(k, entry.use_regex, case_sensitive, whole_word)
        for k in entry.keywords
    ]
    secondary = [
        _compile_keyword(k, entry.use_regex, case_sensitive, whole_word)
        for k in entry.secondary_keywords
    ]

    logic = entry.keyword_logic

    if logic == LOGIC_OR:
        # 主关键词任一命中即可;次关键词作为可选加分项,不影响触发
        return _any_match(primary, text)

    if logic == LOGIC_AND:
        # 主关键词任一命中 + 次关键词全部命中
        if not _any_match(primary, text):
            return False
        if entry.secondary_keywords:
            return _all_match(secondary, text)
        return True

    if logic == LOGIC_NOT_ALL:
        # 主关键词任一命中,且次关键词不能全部出现
        if not _any_match(primary, text):
            return False
        if entry.secondary_keywords and _all_match(secondary, text):
            return False
        return True

    if logic == LOGIC_NOT_ANY:
        # 主关键词任一命中,且次关键词一个都不能出现
        if not _any_match(primary, text):
            return False
        if entry.secondary_keywords and _any_match(secondary, text):
            return False
        return True

    return False


def scan_keywords(
    entries: list[Entry],
    text: str,
    *,
    case_sensitive: bool = False,
    whole_word: bool = False,
) -> list[Entry]:
    """对所有 entries 扫描 text,返回命中的列表(不含 vector / constant 之外的处理)。"""
    out: list[Entry] = []
    for e in entries:
        if not e.enabled:
            continue
        if e.trigger_mode == TRIGGER_CONSTANT:
            out.append(e)
            continue
        if e.trigger_mode == TRIGGER_KEYWORD and entry_matches(
            e, text, case_sensitive=case_sensitive, whole_word=whole_word
        ):
            out.append(e)
    return out
