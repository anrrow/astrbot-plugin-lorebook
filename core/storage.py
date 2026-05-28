"""存储相关辅助函数。

主存储是 self.config["entries"](通过 _conf_schema.json 由 AstrBot 自动持久化),
本模块只负责:
  - 解析插件数据目录(用于向量缓存)
  - 酒馆 SillyTavern Lorebook JSON 兼容导入解析
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


PLUGIN_NAME = "astrbot_plugin_lorebook"


def get_data_dir() -> Path:
    """获取插件数据目录,用于存放向量缓存等大文件。"""
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path  # type: ignore
        base = Path(get_astrbot_data_path())
    except Exception:
        base = Path("data")
    p = base / "plugin_data" / PLUGIN_NAME
    p.mkdir(parents=True, exist_ok=True)
    return p


# ---------- 酒馆 JSON 兼容 ----------

_ST_POSITION_MAP = {
    0: "before_main",   # ST: before character
    1: "after_main",    # ST: after character
    2: "at_depth",      # ST: at depth
    3: "at_depth",      # 其它细分位置统一映射
    4: "at_depth",
    5: "at_depth",
    6: "at_depth",
    "before_char": "before_main",
    "after_char": "after_main",
    "at_depth": "at_depth",
    "system": "before_main",
    "user": "at_depth",
    "assistant": "at_depth",
}


def _coerce_keywords(value: Any) -> str:
    """酒馆里 keywords 是数组,本插件用 text(逗号/换行分隔)。"""
    if isinstance(value, list):
        return "\n".join(str(x) for x in value if x)
    if isinstance(value, str):
        return value
    return ""


def parse_sillytavern_json(data: dict[str, Any]) -> list[dict[str, Any]]:
    """把酒馆 Lorebook JSON 转成本插件的 entry dict 列表。

    支持两种格式:
      - SillyTavern world info v2 (entries 是 dict,uid 为 key)
      - 本插件自身 export 格式(entries 是 list)
    """
    if not isinstance(data, dict):
        raise ValueError("导入数据必须是 JSON 对象")

    raw_entries = data.get("entries")

    # 自身格式: list
    if isinstance(raw_entries, list):
        return [d for d in raw_entries if isinstance(d, dict)]

    # 酒馆格式: dict
    out: list[dict[str, Any]] = []
    if isinstance(raw_entries, dict):
        for _uid, e in raw_entries.items():
            if not isinstance(e, dict):
                continue
            converted = _convert_st_entry(e)
            if converted:
                out.append(converted)
        return out

    # 顶层直接是 list(简化导出)
    if isinstance(data, list):
        return [d for d in data if isinstance(d, dict)]

    raise ValueError("无法识别的 entries 结构")


def _convert_st_entry(e: dict[str, Any]) -> dict[str, Any] | None:
    """单条酒馆 entry -> 本插件 entry dict。"""
    title = e.get("comment") or e.get("name") or e.get("title") or ""
    content = e.get("content") or ""
    if not (title or content):
        return None

    keywords = _coerce_keywords(e.get("key") or e.get("keys") or e.get("keywords"))
    secondary = _coerce_keywords(e.get("keysecondary") or e.get("secondary_keywords"))

    # constant / selective(关键词) / vectorized(向量)
    constant = e.get("constant", False)
    if constant:
        trigger_mode = "constant"
    elif e.get("vectorized"):
        trigger_mode = "vector"
    else:
        trigger_mode = "keyword"

    # 关键词逻辑映射 (selectiveLogic: 0=AND ANY, 1=NOT ALL, 2=NOT ANY, 3=AND ALL)
    logic_raw = e.get("selectiveLogic", 0)
    logic_map = {0: "or", 1: "not_all", 2: "not_any", 3: "and"}
    keyword_logic = logic_map.get(logic_raw, "or") if secondary else "or"

    pos = e.get("position", 1)
    position = _ST_POSITION_MAP.get(pos, "after_main")

    depth = int(e.get("depth", 0) or 0)

    return {
        "title": str(title),
        "content": str(content),
        "comment": str(e.get("comment", "")) if title != e.get("comment") else "",
        "enabled": not bool(e.get("disable", False)),
        "trigger_mode": trigger_mode,
        "keywords": keywords,
        "secondary_keywords": secondary,
        "keyword_logic": keyword_logic,
        "use_regex": bool(e.get("useRegex", False)),
        "priority": int(e.get("order", 100) or 100),
        "probability": int(e.get("probability", 100) or 100),
        "position": position,
        "depth": depth,
        "recursion_enabled": not bool(e.get("excludeRecursion", False)),
        "prevent_recursion": bool(e.get("preventRecursion", False)),
        "group": str(e.get("group", "") or ""),
        "group_weight": int(e.get("groupWeight", 100) or 100),
        "sticky": int(e.get("sticky", 0) or 0),
        "cooldown": int(e.get("cooldown", 0) or 0),
        "scan_depth": int(e.get("scanDepth", -1) or -1),
        "vector_threshold": -1.0,
    }
