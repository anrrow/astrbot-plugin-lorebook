"""AstrBot Lorebook 插件入口。

  - on_llm_request: 在 LLM 调用前注入命中的世界书条目
  - 命令: /lore_status, /lore_test, /lore_reload, /lore_export, /lore_import
  - 条目通过 AstrBot 自动生成的配置面板管理(_conf_schema.json template_list)
"""

from __future__ import annotations

import json

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register

from .core.manager import LorebookManager
from .core.models import TRIGGER_CONSTANT, TRIGGER_VECTOR
from .core.storage import parse_sillytavern_json


PLUGIN_NAME = "astrbot_plugin_lorebook"


class _DummyReq:
    """给 /lore_status 用的占位,_get_current_persona_id 只读 persona_id 属性。"""
    persona_id = None


@register(
    PLUGIN_NAME,
    "Anrrow",
    "SillyTavern 风格世界书,LLM 对话时按关键词/语义动态注入背景知识",
    "0.2.0",
    "https://github.com/Anrrow/astrbot_plugin_lorebook",
)
class LorebookPlugin(Star):

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.config = config
        self.manager = LorebookManager(config)

    async def initialize(self) -> None:
        await self.manager.initialize()
        logger.info(
            f"[{PLUGIN_NAME}] loaded {len(self.manager.entries)} entries"
        )

    async def terminate(self) -> None:
        logger.info(f"[{PLUGIN_NAME}] terminated")

    # ---------- 取当前人格 ----------

    async def _get_current_persona_id(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> str:
        """尽力获取当前对话使用的 persona_id。

        优先级:
          1. ProviderRequest 上若已带 persona_id(部分版本有)
          2. 当前对话 Conversation.persona_id
          3. 取不到则返回空串(空串只会触发未绑定人格的全局条目)

        persona_id 为空字符串时,AstrBot 通常表示"使用默认人格";
        本插件把空串也当作一种 persona 值传给 matcher,
        因此"绑定到默认人格"的条目 personas 里填 "default" 或留空即可。
        """
        # 1. req 自带
        pid = getattr(req, "persona_id", None)
        if isinstance(pid, str) and pid:
            return pid

        # 2. 从当前对话取
        try:
            conv_mgr = self.context.conversation_manager
            uid = event.unified_msg_origin
            curr_cid = await conv_mgr.get_curr_conversation_id(uid)
            if curr_cid:
                conversation = await conv_mgr.get_conversation(uid, curr_cid)
                pid = getattr(conversation, "persona_id", None)
                if isinstance(pid, str) and pid:
                    return pid
        except Exception as ex:
            if self.config and self.config.get("debug_log"):
                logger.warning(f"[{PLUGIN_NAME}] 取 persona_id 失败: {ex}")

        # 兜底:对话取不到 persona_id 时,按机器人标识映射
        try:
            route = (self.config or {}).get("persona_route", "") or ""
            uid = event.unified_msg_origin or ""
            bot_tag = uid.split(":", 1)[0]  # "方亦楷" 或 "default"
            for line in route.splitlines():
                if "=" not in line:
                    continue
                tag, name = line.split("=", 1)
                if tag.strip() and tag.strip() == bot_tag:
                    return name.strip()
        except Exception:
            pass

        return ""

    # ---------- LLM hook ----------

    @filter.on_llm_request()
    async def on_llm_request(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """LLM 请求前注入。"""
        if self.config is None or not self.config.get("enabled", True):
            return

        try:
            prompt = getattr(req, "prompt", "") or ""
            contexts = getattr(req, "contexts", None) or []
            session_id = (
                getattr(req, "session_id", None)
                or getattr(event, "unified_msg_origin", None)
                or "__default__"
            )

            persona_id = await self._get_current_persona_id(event, req)

            result = await self.manager.search(
                prompt=prompt,
                contexts=contexts if isinstance(contexts, list) else [],
                session_id=str(session_id),
                persona_id=persona_id,
            )

            if not result.matched_entries:
                return

            # 1. system_prompt 拼接
            existing_sys = getattr(req, "system_prompt", "") or ""
            new_parts: list[str] = []
            if result.before_main:
                new_parts.append(result.before_main)
            if existing_sys:
                new_parts.append(existing_sys)
            if result.after_main:
                new_parts.append(result.after_main)
            req.system_prompt = "\n\n".join(p for p in new_parts if p)

            # 2. at_depth 插入到 contexts
            if result.at_depth and isinstance(contexts, list):
                # depth=0 = 末尾(最靠近当前 user message)
                # depth=N = 从末尾向前数 N 条
                for depth, text in result.at_depth:
                    insert_pos = max(0, len(contexts) - max(0, depth))
                    contexts.insert(
                        insert_pos, {"role": "system", "content": text}
                    )

            if self.config.get("debug_log"):
                # 详细 debug 日志: 命中列表 + system_prompt 预览 + at_depth 信息
                hits_info = ", ".join(
                    f"{(e.display_label or e.title)}[{e.trigger_mode}/{e.position}]"
                    for e in result.matched_entries
                )
                sys_len = len(req.system_prompt or "")
                logger.info(
                    f"[{PLUGIN_NAME}] injected {len(result.matched_entries)} entries: {hits_info}"
                )
                logger.info(
                    f"[{PLUGIN_NAME}] system_prompt len={sys_len} chars, "
                    f"at_depth_count={len(result.at_depth)}"
                )
                if result.before_main:
                    logger.info(
                        f"[{PLUGIN_NAME}] before_main:\n{result.before_main}"
                    )
                if result.after_main:
                    logger.info(
                        f"[{PLUGIN_NAME}] after_main:\n{result.after_main}"
                    )
                for depth, txt in result.at_depth:
                    logger.info(
                        f"[{PLUGIN_NAME}] at_depth={depth}:\n{txt}"
                    )
        except Exception as ex:
            logger.exception(f"[{PLUGIN_NAME}] on_llm_request error: {ex}")

    # ---------- 命令 ----------

    @filter.command("lore_status")
    async def cmd_status(self, event: AstrMessageEvent):
        """查看世界书状态,以及当前对话的人格 ID。"""
        cnt = len(self.manager.entries)
        enabled = sum(1 for e in self.manager.entries if e.enabled)
        constant = sum(
            1 for e in self.manager.entries
            if e.enabled and e.trigger_mode == TRIGGER_CONSTANT
        )
        vec_cnt = sum(
            1 for e in self.manager.entries
            if e.enabled and e.trigger_mode == TRIGGER_VECTOR
        )
        bound = sum(
            1 for e in self.manager.entries
            if e.owner_persona or e.personas
        )
        vcfg = (self.config or {}).get("vector") or {}

        # 当前对话人格
        curr_persona = await self._get_current_persona_id(event, _DummyReq())
        persona_show = curr_persona if curr_persona else "(默认/未设置, 空)"

        yield event.plain_result(
            "[Lorebook]\n"
            f"当前对话人格 persona_id: {persona_show}\n"
            f"总条目: {cnt} (启用 {enabled}, 绑定人格 {bound})\n"
            f"常驻: {constant} | 向量: {vec_cnt} "
            f"(后端 {'on' if vcfg.get('enabled') else 'off'})\n"
            f"全局开关: {'on' if (self.config or {}).get('enabled', True) else 'off'}\n"
            f"扫描深度: {(self.config or {}).get('scan_depth', 4)} | "
            f"递归: {(self.config or {}).get('max_recursion_depth', 3)} | "
            f"预算: {(self.config or {}).get('token_budget', 1500)}\n"
            f"当前轮触发: {'on' if (self.config or {}).get('trigger_current_only', True) else 'off'} | "
            f"额外保留: {(self.config or {}).get('activation_keep_rounds', 0)}轮 | "
            f"未提及保护: {(self.config or {}).get('activation_max_silent_rounds', 5)}轮"
        )

    @filter.command("lore_reload")
    async def cmd_reload(self, event: AstrMessageEvent):
        """从配置重新加载条目(改完配置后用)。"""
        await self.manager.reload()
        yield event.plain_result(
            f"[Lorebook] 已重载, 当前 {len(self.manager.entries)} 条条目"
        )

    @filter.command("lore_list")
    async def cmd_list(self, event: AstrMessageEvent):
        """列出当前配置中的世界书条目,方便在 QQ 里快速检查归属/标题。"""
        if not self.manager.entries:
            yield event.plain_result("[Lorebook] 当前没有世界书条目")
            return

        lines = [f"[Lorebook] 当前 {len(self.manager.entries)} 条世界书条目:"]
        for idx, e in enumerate(self.manager.entries, 1):
            owner = e.owner_persona or ("、".join(e.personas) if e.personas else "全局")
            name = e.display_label or e.title or e.id
            state = "on" if e.enabled else "off"
            kws = "、".join(e.keywords[:4]) if e.keywords else "-"
            lines.append(
                f"{idx}. {name}\n"
                f"   状态:{state}｜归属:{owner}｜触发:{e.trigger_mode}｜关键词:{kws}"
            )
        yield event.plain_result("\n".join(lines))

    @filter.command("lore_reset")
    async def cmd_reset(self, event: AstrMessageEvent):
        """清空当前会话的 activation/sticky/cooldown 状态。"""
        session_id = getattr(event, "unified_msg_origin", None) or "__default__"
        state = self.manager._state_for(str(session_id))
        state.activation_remaining.clear()
        state.sticky_remaining.clear()
        state.cooldown_remaining.clear()
        yield event.plain_result("[Lorebook] 已清空当前会话的世界书触发残留")

    @filter.command("lore_test")
    async def cmd_test(self, event: AstrMessageEvent):
        """测试某段文本会命中哪些条目, 显示完整注入内容。

        用法:
          /lore_test <文本>       按当前对话人格测试(和真实聊天一致)
          /lore_test all <文本>   无视人格, 测试所有条目(排查用)
        """
        # 鲁棒地剥掉命令名(兼容带/不带斜杠前缀的情况)
        raw = (event.message_str or "").strip()
        for prefix in ("/lore_test", "lore_test"):
            if raw.startswith(prefix):
                raw = raw[len(prefix):].strip()
                break

        ignore_persona = False
        if raw.startswith("all "):
            ignore_persona = True
            text = raw[len("all "):].strip()
        elif raw == "all":
            text = ""
        else:
            text = raw

        if not text:
            yield event.plain_result(
                "用法:\n"
                "  /lore_test <文本>      按当前人格测试\n"
                "  /lore_test all <文本>  无视人格测全部(排查用)"
            )
            return

        persona_id = await self._get_current_persona_id(event, _DummyReq())

        result = await self.manager.search(
            prompt=text,
            contexts=[],
            session_id="__lore_test__",
            persona_id=persona_id,
            ignore_persona=ignore_persona,
        )

        # 诊断: 算出有多少条因人格不匹配被挡掉
        persona_blocked = []
        if not ignore_persona:
            for e in self.manager.entries:
                if not self.manager._entry_visible_for_persona(e, persona_id):
                    persona_blocked.append(e)

        header = (
            f"[Lorebook] 当前人格: {persona_id or '(空/默认)'}"
            f"{'  [all模式:无视人格]' if ignore_persona else ''}"
        )

        if not result.matched_entries:
            msg = [header, "", "没有命中任何条目"]
            if persona_blocked and not ignore_persona:
                names = ", ".join((e.display_label or e.title or e.id) for e in persona_blocked)
                msg.append(
                    f"\n⚠ 有 {len(persona_blocked)} 条因人格不匹配被挡: {names}"
                )
                msg.append("  → 这些条目的 owner_persona/personas 没包含当前人格 ID")
                msg.append("  → 想测它们用: /lore_test all " + text)
            else:
                msg.append("提示: 检查关键词是否在文本中, 或条目 enabled=true")
            yield event.plain_result("\n".join(msg))
            return

        lines = [header, "", f"命中 {len(result.matched_entries)} 条:"]
        for e in result.matched_entries:
            lines.append(
                f"  · {(e.display_label or e.title or e.id)}  [{e.trigger_mode}] "
                f"priority={e.priority}  position={e.position}"
            )

        if persona_blocked and not ignore_persona:
            names = ", ".join((e.display_label or e.title or e.id) for e in persona_blocked)
            lines.append(
                f"\n(另有 {len(persona_blocked)} 条因人格不匹配未参与: {names})"
            )

        if result.dropped_by_budget:
            lines.append(
                f"\n⚠ 被 token 预算丢弃: {len(result.dropped_by_budget)} 条 "
                f"({', '.join((e.display_label or e.title or e.id) for e in result.dropped_by_budget)})"
            )

        if result.before_main:
            lines.append("\n━━━ 注入到 system_prompt 之前 ━━━")
            lines.append(result.before_main)

        if result.after_main:
            lines.append("\n━━━ 注入到 system_prompt 之后 ━━━")
            lines.append(result.after_main)

        if result.at_depth:
            lines.append("\n━━━ 注入到对话历史指定深度 ━━━")
            for depth, txt in result.at_depth:
                lines.append(f"[depth={depth}]")
                lines.append(txt)

        yield event.plain_result("\n".join(lines))

    @filter.command("lore_export")
    async def cmd_export(self, event: AstrMessageEvent):
        """导出当前所有条目为 JSON。"""
        entries = [e.to_dict() for e in self.manager.entries]
        text = json.dumps(
            {"version": 1, "plugin": PLUGIN_NAME, "entries": entries},
            ensure_ascii=False,
            indent=2,
        )
        yield event.plain_result(
            f"[Lorebook] 当前 {len(entries)} 条条目:\n\n```json\n{text}\n```"
        )

    @filter.command("lore_import")
    async def cmd_import(self, event: AstrMessageEvent):
        """导入条目。

        用法:
          /lore_import <JSON 字符串>   # 追加,兼容酒馆 Lorebook JSON
          /lore_import replace <JSON>  # 替换全部
        """
        body = (event.message_str or "").removeprefix("/lore_import").strip()
        if not body:
            yield event.plain_result(
                "用法: /lore_import <JSON>\n"
                "  支持酒馆 SillyTavern Lorebook JSON 和本插件导出格式\n"
                "  替换全部: /lore_import replace <JSON>"
            )
            return

        mode = "append"
        if body.startswith("replace"):
            mode = "replace"
            body = body[len("replace"):].strip()

        try:
            data = json.loads(body)
        except json.JSONDecodeError as ex:
            yield event.plain_result(f"[Lorebook] JSON 解析失败: {ex}")
            return

        try:
            parsed = parse_sillytavern_json(
                data if isinstance(data, dict) else {"entries": data}
            )
        except ValueError as ex:
            yield event.plain_result(f"[Lorebook] 解析失败: {ex}")
            return

        if not parsed:
            yield event.plain_result("[Lorebook] 没有解析到任何条目")
            return

        if mode == "replace":
            await self.manager.save_entries(parsed)
            yield event.plain_result(
                f"[Lorebook] 已替换为 {len(parsed)} 条条目"
            )
        else:
            added = await self.manager.append_entries(parsed)
            yield event.plain_result(
                f"[Lorebook] 已追加 {added} 条, 当前共 "
                f"{len(self.manager.entries)} 条"
            )
