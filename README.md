# astrbot_plugin_lorebook

SillyTavern 风格的世界书(Lorebook)插件,用于 [AstrBot](https://github.com/AstrBotDevs/AstrBot)。

LLM 对话时根据当前消息和历史上下文,动态注入相关的背景知识(角色设定、世界观、规则等),让 AI 像在酒馆里一样"记得"你的世界。

## 特性

- **三种触发模式**:常驻 / 关键词 / 向量语义
- **关键词支持**:子串匹配、正则(`/.../` 包裹)、AND / OR / NOT 逻辑、主关键词 + 次关键词组合
- **递归扫描**:命中条目的内容继续触发其它条目,模拟联想效应,可防循环
- **插入位置**:主提示词前 / 主提示词后 / 对话历史指定深度
- **优先级 + Token 预算**:命中过多时自动按 priority 降序丢弃,留出预算
- **分组互斥**:同 group 内只触发权重最高的一条
- **当前轮触发控制**:默认只按当前用户消息触发,避免 QQ 历史上下文里旧人名导致条目反复注入
- **余温保留 + 粘性修正**:命中后可额外保留 N 轮; sticky/cooldown 只由本轮新触发刷新,不会残留自续命
- **粘性 + 冷却**:sticky 触发后保留 N 轮,cooldown 触发后 N 轮内不再触发
- **会话隔离**:不同会话(session_id)各自独立维护 sticky/cooldown 状态
- **酒馆 JSON 兼容**:`/lore_import` 直接导入 SillyTavern Lorebook v2 JSON
- **折叠列表可读**:WebUI 折叠条目显示「归属人格｜世界书名｜条目标题｜触发模式」
- **向量检索**:OpenAI 兼容接口,默认硅基流动免费 `BAAI/bge-m3`,无本地模型依赖
- **零额外 Python 依赖**:纯标准库实现

## 安装

在 AstrBot 管理面板的"插件市场"搜索 `lorebook`,或克隆到 `data/plugins/`:

```bash
cd AstrBot/data/plugins
git clone https://github.com/anrrow/astrbot_plugin_lorebook
```

重启 AstrBot 即可。

## 使用

### 在管理面板配置

进入 AstrBot WebUI → 插件 → `astrbot_plugin_lorebook` → 设置,直接添加世界书条目。新增条目时可选择「角色/机器人条目」「全局世界观条目」「常驻规则条目」或旧版通用条目。

每条目的关键字段:

| 字段 | 说明 |
|---|---|
| `display_label` | 折叠列表显示名,默认自动生成 |
| `world_name` | 世界书名/角色名,如「季野」「谢莹」 |
| `owner_persona` | 归属机器人/人格,也参与人格过滤；留空=全局 |
| `title` | 条目标题(给自己看的) |
| `content` | 将被注入到 LLM 提示词的实际内容 |
| `trigger_mode` | `constant`(常驻) / `keyword`(关键词) / `vector`(语义) |
| `keywords` | 关键词,逗号或换行分隔。`/.../` 视为正则 |
| `position` | 插入位置:`before_main` / `after_main` / `at_depth` |
| `priority` | 优先级,token 不够时低优先丢弃 |

### 命令

- `/lore_status` — 查看当前状态
- `/lore_test <文本>` — 测试某段文本会命中哪些条目
- `/lore_reload` — 在配置面板改完后重载条目
- `/lore_list` — 列出条目的显示名、归属、触发模式和关键词
- `/lore_reset` — 清空当前会话的世界书触发残留
- `/lore_export` — 导出全部条目为 JSON
- `/lore_import <JSON>` — 追加导入(兼容 SillyTavern Lorebook JSON)
- `/lore_import replace <JSON>` — 替换全部

### 启用向量检索(可选)

1. 注册 [硅基流动](https://cloud.siliconflow.cn)(免费送额度)
2. 创建 API Key,粘贴到插件配置的 `vector.api_key`
3. 开启 `vector.enabled`
4. `/lore_reload`

也支持任何 OpenAI 兼容的 embedding API(改 `api_base` / `model` 即可)。

## 工作原理

```
当前用户消息(默认) / 用户消息 + 历史上下文(关闭 trigger_current_only 后)
       ↓
    扫描文本
       ↓
┌──────────────┬──────────────┐
│  关键词匹配   │   向量检索    │  (并行)
└──────┬───────┴───────┬──────┘
       └───────┬───────┘
               ↓
          合并去重
               ↓
   应用 cooldown + probability
               ↓
       合并 activation/sticky 残留
       (残留不会给自己续命)
               ↓
       递归扫描扩展
       (深度 ≤ max_recursion_depth)
               ↓
       按 priority 降序排
               ↓
       分组互斥(同 group 留最高 weight)
               ↓
       Token 预算控制
               ↓
   按 position 分桶(before / after / at_depth)
               ↓
      ┌─────────┴─────────┐
      ↓                   ↓
 拼接到 system_prompt   插入到 contexts
```

## 目录结构

```
astrbot_plugin_lorebook/
├── main.py                 # 插件入口、LLM hook、命令
├── metadata.yaml
├── _conf_schema.json       # AstrBot 自动渲染配置面板
├── requirements.txt
└── core/
    ├── models.py           # Entry 数据模型
    ├── matcher.py          # 关键词匹配(正则/and/or/not)
    ├── vector.py           # 远程 embedding(OpenAI 兼容)
    ├── recursive.py        # 递归扫描
    ├── injector.py         # 注入构建(token 预算 + 分桶)
    ├── manager.py          # 总调度
    └── storage.py          # 数据目录 + 酒馆 JSON 解析
```

## License

MIT
