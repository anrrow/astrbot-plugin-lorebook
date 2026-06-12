"""数据模型定义。

Entry 即一条世界书条目,字段参考 SillyTavern Lorebook v2 spec,做了适度精简。
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any
import uuid


# 触发模式
TRIGGER_CONSTANT = "constant"   # 常驻,永远注入
TRIGGER_KEYWORD = "keyword"     # 关键词触发
TRIGGER_VECTOR = "vector"       # 向量语义触发

# 关键词逻辑
LOGIC_OR = "or"
LOGIC_AND = "and"
LOGIC_NOT_ALL = "not_all"
LOGIC_NOT_ANY = "not_any"

# 插入位置
POS_BEFORE_MAIN = "before_main"  # 主提示词前
POS_AFTER_MAIN = "after_main"    # 主提示词
POS_AT_DEPTH = "at_depth"        # 插入到 messages 中指定深度位置


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def split_keywords(s: str) -> list[str]:
    """把用户输入的关键词字符串拆成 list。

    分隔符支持: 换行、半角逗号 , 、全角逗号 ，、中文顿号 、、
                半角分号 ; 、全角分号 ；
    但 /.../ 包裹的正则段内部不拆, 避免 /灵剑.{0,3}宗/ 中的逗号被切坏。
    """
    if not s:
        return []
    # 用 ord 明确列出分隔符, 杜绝"看起来是全角实际是半角"的复制粘贴坑
    separators = {
        ord(","),   # U+002C 半角逗号
        ord("，"),  # U+FF0C 全角逗号
        ord("、"),  # U+3001 顿号
        ord(";"),   # U+003B 半角分号
        ord("；"),  # U+FF1B 全角分号
    }
    items: list[str] = []
    for line in s.split("\n"):
        if not line.strip():
            continue
        buf = ""
        in_slash = False
        for c in line:
            if c == "/":
                in_slash = not in_slash
                buf += c
            elif ord(c) in separators and not in_slash:
                if buf.strip():
                    items.append(buf.strip())
                buf = ""
            else:
                buf += c
        if buf.strip():
            items.append(buf.strip())
    return items


@dataclass
class Entry:
    """单条世界书条目。"""

    # 基础
    id: str = field(default_factory=_new_id)
    title: str = ""            # 条目标题(给人看的)
    content: str = ""          # 注入到 prompt 的实际内容
    comment: str = ""          # 备注,不参与注入
    enabled: bool = True

    # 展示 / 归属
    display_label: str = ""    # WebUI 折叠列表显示名(自动生成/可手填)
    world_name: str = ""       # 世界书名/角色名,用于自动生成 display_label
    owner_persona: str = ""    # 归属机器人/人格 ID,也参与人格过滤

    # 触发
    trigger_mode: str = TRIGGER_KEYWORD                  # constant / keyword / vector
    keywords: list[str] = field(default_factory=list)    # 主关键词,任一命中即触发(配合 logic)
    secondary_keywords: list[str] = field(default_factory=list)  # 二级关键词,可做 AND/NOT 过滤
    keyword_logic: str = LOGIC_OR                        # 主+次关键词组合逻辑
    use_regex: bool = False                              # 关键词按正则解析

    # 排序与预算
    priority: int = 100                                  # 越大越优先,token 不够时低优先丢弃
    probability: int = 100                               # 0-100,概率触发

    # 扫描行为
    scan_depth: int = -1                                 # -1 = 用全局,否则覆盖
    recursion_enabled: bool = True                       # 命中后自身内容是否参与下一轮扫描
    prevent_recursion: bool = False                      # 命中后不再被其他条目递归触发(防过度联想)

    # 插入位置
    position: str = POS_AFTER_MAIN
    depth: int = 0                                       # position=at_depth 时从末尾向前数第几条

    # 高级
    group: str = ""                                      # 分组名,同组互斥(只触发权重最高的一条)
    group_weight: int = 100                              # 组内权重
    sticky: int = 0                                      # 触发后强制保留 N 轮(0=不粘)
    cooldown: int = 0                                    # 触发后冷却 N 轮不再触发

    # 向量
    vector_enabled: bool = True                          # trigger_mode=vector 时是否参与
    vector_threshold: float = -1.0                       # -1 = 用全局阈值

    # 元数据
    created_at: float = 0.0
    updated_at: float = 0.0

    # 人格绑定
    # 空列表 = 全局生效;否则只在当前对话 persona_id 在此列表中时才触发
    personas: list[str] = field(default_factory=list)

    # ---------- 序列化 ----------

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Entry":
        """从 dict 创建 Entry,容错处理:
        - 未知字段忽略(兼容 template_list 的 __template_key 等)
        - keywords / secondary_keywords 若为字符串,按 split_keywords 拆成 list
          (正则 /.../ 内的逗号不会被切)
        """
        known = {f for f in cls.__dataclass_fields__}
        cleaned = {k: v for k, v in d.items() if k in known}

        for key in ("keywords", "secondary_keywords", "personas"):
            v = cleaned.get(key)
            if isinstance(v, str):
                cleaned[key] = split_keywords(v)
            elif v is None:
                cleaned[key] = []

        return cls(**cleaned)


@dataclass
class TriggerState:
    """sticky / cooldown / 当前轮激活记忆的运行时状态,按 session_id 隔离。"""

    sticky_remaining: dict[str, int] = field(default_factory=dict)   # entry_id -> 剩余轮次
    cooldown_remaining: dict[str, int] = field(default_factory=dict)
    activation_remaining: dict[str, int] = field(default_factory=dict)  # 直接命中后额外保留 N 轮


@dataclass
class InjectionResult:
    """一次匹配 + 构建后的注入结果。"""

    before_main: str = ""          # 拼到 system_prompt 头部
    after_main: str = ""           # 拼到 system_prompt 尾部
    at_depth: list[tuple[int, str]] = field(default_factory=list)  # (depth, text)
    matched_entries: list[Entry] = field(default_factory=list)
    dropped_by_budget: list[Entry] = field(default_factory=list)
