# 规则守卫（astrbot_plugin_quiet_guard）

把「需要拦截回复」的规则直接接入 AstrBot 消息回复链路，纯规则逻辑、**零 Token 消耗**（不调用任何 LLM）。

- 插件版本：**v1.6.1**
- 作者：222
- 最低 AstrBot 版本：`>=4.17.6`

---

## 一、功能总览

| 功能 | 说明 |
| --- | --- |
| 🕐 深夜禁言 | 指定时段内一切消息（含主人）直接终止事件，不回复 |
| 🤝 被动截断 | 互道晚安 / 话题结束语命中后，对该个体截断 N 分钟不回复 |
| 😤 批评截断 | 收到针对本机的负面批评后，对该个体截断 N 分钟不回复 |
| 🎯 主动回复概率 | 自动 / 预设档位 / 手动 / 关闭 四模式，实时同步 AstrBot 主配置 |
| 🧭 场景感知联动 | 联动「上下文场景感知增强」判定是否真的在跟本机说话，防误判 |
| 🔇 总静音 | 一键关闭全部被动回复（含被艾特/引用），仅主人「守卫」指令可响应 |
| 📊 专属仪表盘 | 插件页仪表盘实时监控全部守卫状态与截断列表，可单独解除 |
| ⏱ 60 秒热载 | 自带定时器刷新状态文件、GC 过期截断、面板配置即改即生效 |

拦截通过 `event.stop_event()` 终止事件传播，不产生任何回复。

---

## 二、事件监听器与钩子（完整清单）

本插件注册了 1 个事件监听器、1 个回复后钩子、2 组 Web API：

### 1. 核心事件监听器 `guard`

```python
@filter.event_message_type(filter.EventMessageType.ALL, priority=100000)
async def guard(self, event: AstrMessageEvent)
```

- **类型**：消息事件监听器（`EventMessageType.ALL`，覆盖私聊 + 群聊）
- **优先级**：`100000`（高优先级，在回复链路最前端拦截）
- **作用**：所有消息进入回复链路前先过守卫，命中任一规则即 `event.stop_event()` 终止事件
- **判定顺序**：
  1. **主人「守卫」指令**：`text.startswith("守卫")` 且发送者为主人 → 直接执行指令并返回（不经过 LLM，禁言时段也可用）
  2. **总静音**：`_total_silence_enabled()` 为真 → 一切被动回复（含艾特/引用）全部拦截
  3. **深夜禁言**：`_quiet_enabled()` 且 `is_quiet(now, cfg)` → 拦截所有人（含主人）
  4. **场景感知判定**：仅当批评或被动截断启用时执行一次 `_scene_verdict()`，结果供两者共用
  5. **批评截断**：命中批评关键词且场景判定「对 bot 说话」→ 触发截断；已在截断期内 → 继续拦截
  6. **被动截断**：命中收尾/晚安关键词且场景判定「对 bot 说话」→ 触发截断；已在截断期内 → 继续拦截
- **豁免规则**：主人永远不被截断拦截；场景感知判定「非针对本机」时放行

### 2. 回复后钩子 `after_sent`

```python
@filter.after_message_sent()
async def after_sent(self, event: AstrMessageEvent)
```

- **类型**：回复后钩子（bot 消息发送完成后触发）
- **作用**：bot 的回复内容包含晚安关键词（`GOODNIGHT_KEYWORDS`）时，调用 `mark_bot_goodnight(sender_id)` 标记「本机已道晚安」，可能触发被动截断，形成完整的互道晚安闭环
- **注意**：被动截断关闭或发送者为主人时直接跳过

### 3. Web API（供仪表盘调用，`_register_web_api()` 注册）

| 接口 | 方法 | 说明 |
| --- | --- | --- |
| `/astrbot_plugin_quiet_guard/status` | GET | 一次性返回守卫全部实时状态（纯读，无副作用）：概率模式与生效值、各开关状态、禁言时段、截断列表（含剩余时间/原因/命中次数）等 |
| `/astrbot_plugin_quiet_guard/untruncate` | POST | 解除指定用户的截断，支持被动 / 批评 / 全部三类 |

### 4. 生命周期钩子

```python
async def initialize(self)
```

- 插件启动时创建后台任务 `_state_refresh_loop`（60 秒定时器）：刷新深夜禁言状态、GC 清理过期截断、管理概率覆盖（手动 N 分钟后自动回退 auto）、热载面板配置并同步主配置 `cmd_config.json`。

---

## 三、配置项（管理面板）

所有配置在 AstrBot 管理面板的插件配置页修改，**无需重启，60 秒内自动热载生效**；也可通过主人对话指令实时调整。

### active_probability — 主动回复概率调控

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| mode | `auto` | 概率模式：`auto` 自动调控（按群内 bot/管理员数量阶梯实时计算）；`preset` 预设档位；`manual` 手动固定值；`off` 关闭 |
| preset_level | `normal` | 预设档位：`low` 保守 0.005 / `normal` 均衡 0.02 / `high` 活跃 0.04 |
| manual_value | `0.02` | 手动固定概率值（范围 0.001~0.05，超出自动钳制） |
| manual_revert_minutes | `20` | 手动模式生效 N 分钟后自动切回 `auto` |
| p_max | `0.05` | 自动调控概率上限 |
| p_min | `0.001` | 自动调控概率下限（需 ≤ 上限） |

### total_silence — 总静音

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| enabled | `false` | 开启后停止一切被动回复（普通/艾特/引用都不回），同时停止当前会话（不调用 LLM）；仅主人「守卫」指令可响应 |

### passive_cutoff — 被动截断（互道晚安 / 话题收尾）

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| enabled | `true` | 启用被动截断 |
| cutoff_minutes | `10` | 截断时长（分钟） |
| goodnight_window_minutes | `5` | 互道晚安判定窗口（分钟） |
| extra_keywords | `[]` | 追加收尾/晚安关键词（逗号/顿号/空格分隔，如：就这样吧,聊完了,不说了） |

### criticism_cutoff — 批评截断

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| enabled | `true` | 启用批评截断 |
| cutoff_minutes | `10` | 截断时长（分钟） |
| extra_keywords | `[]` | 追加批评关键词（如：蠢死了,回答太差,不会说话） |

### quiet_hours — 深夜禁言时段

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| enabled | `true` | 启用深夜禁言 |
| start_hour | `1` | 开始小时（0-23），如 23 = 晚上 11 点起（跨零点） |
| end_hour | `7` | 结束小时（0-23），如 7 = 早上 7 点止（不含该小时）；start == end 视为不设禁言 |

### scene_aware — 场景感知联动

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| enabled | `true` | 启用场景感知联动，由 context_aware 推断对话对象，仅高置信度「对 bot 说话」才触发/维持截断 |
| fallback_builtin | `true` | context_aware 不可用时内置降级：私聊 / @bot / 引用 bot / 唤醒词前缀命中即视为对 bot 说话 |
| strict_unknown | `true` | 无法判断对话对象时保守处理：`true` 不触发截断（最保守）；`false` 按旧行为触发 |

---

## 四、主人对话指令（仅主人可用）

发送 `守卫` + 子命令，任意会话内实时生效：

| 指令 | 说明 |
| --- | --- |
| `守卫` | 显示指令菜单 |
| `守卫 状态` | 查看当前全部配置 + 实时生效概率 |
| `守卫 概率 自动` | 切回自动调控（实时计算） |
| `守卫 概率 保守\|均衡\|活跃` | 切换到预设档位 |
| `守卫 概率 关闭` | 关闭主动回复 |
| `守卫 概率 0.03` | 手动概率生效（默认 20 分钟后自动切回 auto） |
| `守卫 概率 模式` | 查看全部概率模式选项 |
| `守卫 被动 开\|关` | 启用 / 禁用被动截断 |
| `守卫 批评 开\|关` | 启用 / 禁用批评截断 |
| `守卫 批评词 添加\|删除 <词>` | 追加 / 移除批评关键词（`列表` 可查） |
| `守卫 收尾词 添加\|删除 <词>` | 追加 / 移除收尾关键词（`列表` 可查） |
| `守卫 禁言 开\|关` | 启用 / 禁用深夜禁言 |
| `守卫 禁言 <起> <止>` | 设置禁言时段，如 `守卫 禁言 23 7` |
| `守卫 静音 开\|关` | 开启 / 关闭总静音 |
| `守卫 解除 <用户ID>` | 同时解除该用户的被动 + 批评截断 |
| `守卫 被动 解除 <用户ID>` / `守卫 批评 解除 <用户ID>` | 单独解除某类截断 |

---

## 五、状态文件

与 reply_policy 库格式一致（可被旧 cron 守护读写）：

| 文件 | 内容 |
| --- | --- |
| `/root/AstrBot/data/night_silence/silence_state.json` | 深夜禁言状态 |
| `/root/AstrBot/data/passive_cutoff/state.json` | 被动截断状态（含 `cutoff_reasons` 记录截断原因：互道晚安/话题收尾） |
| `/root/AstrBot/data/critic_cutoff/state.json` | 批评截断状态（含 `cutoff_reasons` 记录命中词） |
| `/root/AstrBot/data/quiet_guard/runtime.json` | 插件运行时配置 / 覆盖 |
| `/root/AstrBot/data/proactive_prob/manual_override.json` | 手动概率覆盖（cron 守护读取应用） |
| `/root/AstrBot/data/proactive_prob/probability_status.json` | 实时生效概率状态（供「守卫 状态」显示） |

**主配置双向联动**：实时同步 `/root/AstrBot/data/cmd_config.json` 的「扩展功能→主动回复」：

- `provider_ltm_settings.active_reply.enable`（off 模式 = false，其余 = true）
- `provider_ltm_settings.active_reply.possibility_reply`（当前生效概率）

主人直接在面板改动回复概率/开关时，插件 60 秒内自动接管：改概率 → 切 manual 手动模式（20 分钟自动回退）；关开关 → 切 off。

---

## 六、专属仪表盘

插件页提供 `pages/guard/` 仪表盘（index.html / style.css / app.js），实时监控：

- 概率模式与当前生效概率
- 总静音 / 被动截断 / 批评截断 / 深夜禁言 开关状态
- 禁言时段、场景感知策略
- 截断列表：每人截断原因、剩余时间、命中次数，可单独解除（被动 / 批评分类删除）

数据来源为插件注册的 Web API（见上文接口表）。

---

## 七、文件结构

```
astrbot_plugin_quiet_guard/
├── main.py            # 插件主逻辑（v1.6.1，55KB）
├── metadata.yaml      # 插件元信息
├── _conf_schema.json  # 面板配置结构定义
├── scene_aware.py     # 场景感知联动模块
├── README.md          # 本文档
└── pages/guard/       # 专属仪表盘（index.html / style.css / app.js）
```

---

## 八、版本历史

- **v1.6.1** — 当前版本
- **v1.6.0** — 引入场景感知联动（scene_aware），批评/被动截断共用判定；修复注册装饰器版本号同步
- 更早版本见历史备份（`.bak_*` 文件）
