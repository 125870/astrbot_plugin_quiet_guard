#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
astrbot_plugin_quiet_guard —— 规则守卫插件
==========================================
把"需要拦截回复"的规则直接接入 AstrBot 消息回复链路：

  1. 深夜禁言（默认 01:00 ~ 次日07:00，时段可调/可开关）：一切消息直接终止事件，不回复。
  2. 被动截断（互道晚安 / 话题结束语，可开关/可调时长/可追加关键词）：
     对该个体截断 N 分钟不回复。
  3. 批评截断（负面批评，可开关/可调时长/可追加关键词）：
     对该个体截断 N 分钟不回复。
  4. 主动回复概率（自动/预设档位/手动/关闭 四模式）：手动固定值生效 N 分钟后自动切回 auto，
     当前生效模式与实时概率发布到：
       /root/AstrBot/data/proactive_prob/manual_override.json（cron 守护读取应用）
       /root/AstrBot/data/proactive_prob/probability_status.json（实时状态，供「守卫 状态」显示）
     并且实时同步到 AstrBot 主配置 cmd_config.json 的「扩展功能→主动回复」：
       provider_ltm_settings.active_reply.enable（off 模式=false，其余=true）
       provider_ltm_settings.active_reply.possibility_reply（当前生效概率）
     双向联动：主人直接在面板「扩展功能→主动回复」改动回复概率/开关时，
     插件 60 秒内自动接管（改概率=切 manual 手动模式，20 分钟自动回退；关开关=切 off）。

特点：
  * 纯规则逻辑，零 Token 消耗（不调用任何 LLM）。
  * 配置即改即生效：管理面板（_conf_schema.json 注册）+ 主人对话指令双通道，
    面板改动无需重启，60 秒内自动热载。
  * 插件自带 60 秒定时器：持续刷新 silence_state.json，并 GC 清理过期截断状态。
  * 拦截通过 event.stop_event() 终止事件传播，不产生任何回复。

主人对话指令（仅主人 3808095350 可用）：
  守卫 状态                      —— 查看当前全部配置 + 实时生效概率
  守卫 概率 自动                 —— 切回自动调控（实时计算）
  守卫 概率 保守|均衡|活跃       —— 切换到预设档位
  守卫 概率 关闭                 —— 关闭主动回复
  守卫 概率 0.03                 —— 手动概率生效（默认20分钟后自动切回auto）
  守卫 概率 模式                 —— 查看全部概率模式选项
  守卫 被动 开|关                —— 启用/禁用被动截断
  守卫 批评 开|关                —— 启用/禁用批评截断
  守卫 批评词 添加|删除 <词>     —— 追加/移除批评关键词（列表 可查）
  守卫 收尾词 添加|删除 <词>     —— 追加/移除收尾关键词（列表 可查）
  守卫 禁言 开|关                —— 启用/禁用深夜禁言
  守卫 禁言 <起> <止>            —— 设置禁言时段，如「守卫 禁言 23 7」
  守卫 解除 <用户ID>             —— 同时解除该用户的被动+批评截断（可单独用「守卫 被动 解除 <ID>」「守卫 批评 解除 <ID>」）

状态文件（与 reply_policy 库格式完全一致，可被旧 cron 守护读写）：
  /root/AstrBot/data/night_silence/silence_state.json
  /root/AstrBot/data/passive_cutoff/state.json
  /root/AstrBot/data/critic_cutoff/state.json
其中截断状态新增 cutoff_reasons 字段记录每人截断原因（互道晚安/话题收尾/批评命中词）。
运行时配置/覆盖（插件自身）：
  /root/AstrBot/data/quiet_guard/runtime.json
  /root/AstrBot/data/proactive_prob/manual_override.json
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta

sys.path.insert(0, "/root/AstrBot/data/reply_policy_cron/lib")
from reply_policy import (  # noqa: E402
    CriticismManager,
    DefaultConfig,
    TruncationManager,
    is_quiet,
    quiet_range_text,
)

from astrbot.api import logger  # noqa: E402
from astrbot.api.event import AstrMessageEvent, filter  # noqa: E402
from astrbot.api.message_components import Plain  # noqa: E402
from astrbot.api.star import Context, Star, register  # noqa: E402

try:  # 场景感知联动（v1.6.0）：模块与 main.py 同目录
    from .scene_aware import (
        SceneAwareJudger,
        SceneVerdict,
        allow_trigger,
        should_block,
    )
except ImportError:  # 兼容非包方式加载
    from scene_aware import (  # type: ignore[no-redef]
        SceneAwareJudger,
        SceneVerdict,
        allow_trigger,
        should_block,
    )

# ---------------------------------------------------------------------------
# 路径与常量
# ---------------------------------------------------------------------------
DATA_BASE = "/root/AstrBot/data"
NIGHT_SILENCE_STATE = os.path.join(DATA_BASE, "night_silence", "silence_state.json")
PASSIVE_STATE = os.path.join(DATA_BASE, "passive_cutoff", "state.json")
CRITIC_STATE = os.path.join(DATA_BASE, "critic_cutoff", "state.json")
RUNTIME_STATE = os.path.join(DATA_BASE, "quiet_guard", "runtime.json")
MANUAL_OVERRIDE_FILE = os.path.join(DATA_BASE, "proactive_prob", "manual_override.json")
PROBABILITY_STATE_FILE = os.path.join(DATA_BASE, "proactive_prob", "probability_state.json")
# AstrBot 主配置（面板「扩展功能→主动回复」对应 provider_ltm_settings.active_reply）
CMD_CONFIG_FILE = os.path.join(DATA_BASE, "cmd_config.json")

# 主人豁免：被动截断 / 批评截断不拦截主人（主人需要随时指挥）。
# 深夜禁言对所有人（含主人）生效，但主人的「守卫」指令随时可用。
OWNER_IDS = frozenset({"3808095350"})

STATE_REFRESH_SECONDS = 60

# 守卫指令前缀
COMMAND_PREFIX = "守卫"

# 场景感知联动（v1.6.0）：判定消息是否真的在跟本机说话，防误判
SCENE_AWARE_DEFAULTS = {
    "enabled": True,          # 启用场景感知联动
    "fallback_builtin": True,  # context_aware 不可用时降级为基础判断(@/引用/私聊/唤醒词)
    "strict_unknown": True,    # 无法判断对话对象时保守处理：不触发截断
}


# ---------------------------------------------------------------------------
# 模块级纯函数（便于独立测试）
# ---------------------------------------------------------------------------
def _to_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _to_float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_keywords(value) -> list:
    """把配置里的关键词字段解析成去重后的 str 列表。

    支持：list[str] / JSON 字符串 / 逗号、顿号、分号、换行、空格分隔的字符串。
    """
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    value = parsed
                else:
                    value = [text]
            except (json.JSONDecodeError, TypeError):
                value = [text]
        else:
            import re

            parts = re.split(r"[,，、;；\n\s]+", text)
            value = parts
    if not isinstance(value, (list, tuple, set)):
        value = [value]
    out = []
    for kw in value:
        if kw is None:
            continue
        kw = str(kw).strip()
        if kw and kw not in out:
            out.append(kw)
    return out


def build_cfg_from_panel(panel: dict) -> DefaultConfig:
    """把面板配置（dict）编译成 reply_policy 的 DefaultConfig 实例。"""
    ap = panel.get("active_probability", {}) or {}
    pc = panel.get("passive_cutoff", {}) or {}
    cc = panel.get("criticism_cutoff", {}) or {}
    qh = panel.get("quiet_hours", {}) or {}

    passive_extra = _parse_keywords(pc.get("extra_keywords"))
    critic_extra = _parse_keywords(cc.get("extra_keywords"))

    p_max = _to_float(ap.get("p_max"), 0.05)
    p_min = _to_float(ap.get("p_min"), 0.001)
    if p_min > p_max:
        p_min, p_max = p_max, p_min

    return DefaultConfig(
        P_MAX=p_max,
        P_MIN=p_min,
        PASSIVE_CUTOFF_MINUTES=max(1, _to_int(pc.get("cutoff_minutes"), 10)),
        GOODNIGHT_EXCHANGE_WINDOW=max(0, _to_int(pc.get("goodnight_window_minutes"), 5)),
        GOODNIGHT_KEYWORDS=frozenset(
            set(DefaultConfig.GOODNIGHT_KEYWORDS) | set(passive_extra)
        ),
        TOPIC_END_KEYWORDS=frozenset(
            set(DefaultConfig.TOPIC_END_KEYWORDS) | set(passive_extra)
        ),
        QUIET_START_HOUR=_to_int(qh.get("start_hour"), 1) % 24,
        QUIET_END_HOUR=_to_int(qh.get("end_hour"), 7) % 24,
        CRITICISM_CUTOFF_MINUTES=max(1, _to_int(cc.get("cutoff_minutes"), 10)),
        CRITICISM_KEYWORDS=frozenset(
            set(DefaultConfig.CRITICISM_KEYWORDS) | set(critic_extra)
        ),
    )


def default_panel_config() -> dict:
    """兜底默认配置（与 _conf_schema.json 保持一致）。"""
    return {
        "total_silence": {
            "enabled": False,
        },
        "active_probability": {
            "mode": "auto",
            "manual_value": 0.02,
            "manual_revert_minutes": 20,
            "p_max": 0.05,
            "p_min": 0.001,
        },
        "passive_cutoff": {
            "enabled": True,
            "cutoff_minutes": 10,
            "goodnight_window_minutes": 5,
            "extra_keywords": [],
        },
        "criticism_cutoff": {
            "enabled": True,
            "cutoff_minutes": 10,
            "extra_keywords": [],
        },
        "quiet_hours": {
            "enabled": True,
            "start_hour": 1,
            "end_hour": 7,
        },
        "scene_aware": dict(SCENE_AWARE_DEFAULTS),
    }


def _load_json(path: str) -> dict:
    """安全加载 JSON，损坏/缺失返回空 dict。"""
    if not os.path.exists(path):
        return {}
    try:
        # utf-8-sig 兼容 AstrBot 配置文件的 BOM 头，也兼容无 BOM 的状态文件
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        logger.warning(f"[quiet_guard] 状态文件损坏，按空状态处理: {path}")
        return {}


def _atomic_write(path: str, data: dict) -> None:
    """原子写 JSON（先写临时文件再替换），与旧 cron 守护兼容。"""
    base = os.path.dirname(path)
    os.makedirs(base, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=base)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@register("astrbot_plugin_quiet_guard", "222", "规则守卫：深夜禁言/被动截断/批评截断接入回复链路", "v1.6.1")
class QuietGuard(Star):
    """入口守卫：命中任一规则直接终止事件，不回复、不消耗 Token。"""

    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        # config 由 AstrBot 框架按 _conf_schema.json 注入（AstrBotConfig，dict 子类）
        self.config = config if isinstance(config, dict) else default_panel_config()
        # 确保结构完整（框架注入时可能缺省子项）
        self._ensure_config_shape()
        self.cfg = build_cfg_from_panel(self.config)
        self._trunc = TruncationManager(cfg=self.cfg)
        self._critic = CriticismManager(cfg=self.cfg)
        self._trunc.load_state(_load_json(PASSIVE_STATE))
        self._critic.load_state(_load_json(CRITIC_STATE))
        self._runtime: dict = self._load_runtime()
        self._bg_task: asyncio.Task | None = None
        # 上次同步到主配置「扩展功能→主动回复」的值，用于检测面板外部改动（防循环）
        self._synced_panel_ar: dict | None = None
        # 场景感知联动（v1.6.0）：判定消息是否真的在跟本机说话
        self._scene = SceneAwareJudger()
        self._scene_stats = {"used": 0, "blocked": 0, "source": "", "detail": ""}
        # 插件启动时间（仪表盘 uptime）
        self._started_at = datetime.now()
        self._register_web_api()

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    async def initialize(self):
        """启动后台定时器：刷新深夜禁言状态 + GC 截断状态 + 概率覆盖管理。"""
        self._bg_task = asyncio.create_task(self._state_refresh_loop())
        logger.info(
            f"[quiet_guard] 守卫已启动：禁言时段 {quiet_range_text(self.cfg)}，"
            f"被动/批评截断豁免主人 {sorted(OWNER_IDS)}"
        )

    async def _state_refresh_loop(self):
        """每 60 秒：热载面板配置、检测主配置外部改动、管理手动概率、刷新状态、发布概率覆盖、同步主配置。"""
        while True:
            try:
                self._reload_panel_config()
                self._detect_panel_external_change(datetime.now())
                self._tick_manual_probability(datetime.now())
                self._apply_effective_config()
                self._refresh_all_states()
                self._publish_override(datetime.now())
                await self._sync_active_reply_to_cmd(datetime.now())
            except Exception as e:  # noqa: BLE001
                logger.error(f"[quiet_guard] 状态刷新失败: {type(e).__name__}: {e}")
            await asyncio.sleep(STATE_REFRESH_SECONDS)

    # ------------------------------------------------------------------
    # 配置管理
    # ------------------------------------------------------------------
    def _ensure_config_shape(self) -> None:
        """按默认配置补齐缺失的配置小节，保证任何路径下代码可安全取值。"""
        merged = default_panel_config()
        for section, items in merged.items():
            cur = self.config.get(section)
            if not isinstance(cur, dict):
                self.config[section] = dict(items)
            else:
                for key, val in items.items():
                    cur.setdefault(key, val)

    def _reload_panel_config(self) -> None:
        """热载管理面板的配置改动（无需重启插件）。"""
        path = getattr(self.config, "config_path", None)
        if not path or not os.path.exists(path):
            return
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self.config.clear()
                self.config.update(data)
                self._ensure_config_shape()
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f"[quiet_guard] 面板配置热载失败: {type(e).__name__}: {e}")

    def _set_panel_value(self, keys, value) -> bool:
        """写入面板配置（内存+落盘）。返回是否已落盘。"""
        node = self.config
        for k in keys[:-1]:
            if not isinstance(node.get(k), dict):
                node[k] = {}
            node = node[k]
        node[keys[-1]] = value
        saver = getattr(self.config, "save_config", None)
        if callable(saver):
            try:
                saver()
                return True
            except Exception as e:  # noqa: BLE001
                logger.error(f"[quiet_guard] 配置落盘失败: {type(e).__name__}: {e}")
        return False

    def _apply_effective_config(self) -> None:
        """把当前面板配置编译成 DefaultConfig 并注入各管理器。"""
        self.cfg = build_cfg_from_panel(self.config)
        self._trunc.cfg = self.cfg
        self._critic.cfg = self.cfg

    # ------------------------------------------------------------------
    # 运行时覆盖（手动概率 20 分钟自动回退）
    # ------------------------------------------------------------------
    def _load_runtime(self) -> dict:
        return _load_json(RUNTIME_STATE)

    def _save_runtime(self) -> None:
        try:
            _atomic_write(RUNTIME_STATE, self._runtime)
        except Exception as e:  # noqa: BLE001
            logger.error(f"[quiet_guard] 运行时状态落盘失败: {type(e).__name__}: {e}")

    def _tick_manual_probability(self, now: datetime) -> None:
        """检查手动概率是否到期：到期自动切回 auto 并落盘（面板同步可见）。"""
        ap = self.config.get("active_probability", {}) or {}
        mode = str(ap.get("mode", "auto") or "auto").strip().lower()
        revert_min = max(1, _to_int(ap.get("manual_revert_minutes"), 20))

        activated = self._runtime.get("manual_activated_at")
        if mode == "manual":
            if not activated:
                self._runtime["manual_activated_at"] = now.isoformat()
                self._save_runtime()
                logger.info("[quiet_guard] 手动概率模式已激活，记录起始时间")
                return
            try:
                activated_dt = datetime.fromisoformat(activated)
            except (TypeError, ValueError):
                activated_dt = now
            if now - activated_dt >= timedelta(minutes=revert_min):
                self._set_panel_value(["active_probability", "mode"], "auto")
                self._runtime.pop("manual_activated_at", None)
                self._save_runtime()
                logger.info("[quiet_guard] 手动概率已到期，自动切回 auto")
        else:
            if activated:
                self._runtime.pop("manual_activated_at", None)
                self._save_runtime()

    def _effective_probability(self, now: datetime) -> dict:
        """返回当前生效的概率模式信息（auto / manual）。"""
        ap = self.config.get("active_probability", {}) or {}
        mode = str(ap.get("mode", "auto") or "auto").strip().lower()
        p = _to_float(ap.get("manual_value"), 0.02)
        p = max(0.0, min(1.0, p))
        if mode != "manual":
            return {"mode": "auto", "probability": None, "manual_until": None}
        revert_min = max(1, _to_int(ap.get("manual_revert_minutes"), 20))
        until = None
        activated = self._runtime.get("manual_activated_at")
        if activated:
            try:
                until = (
                    datetime.fromisoformat(activated) + timedelta(minutes=revert_min)
                ).isoformat()
            except (TypeError, ValueError):
                pass
        return {"mode": "manual", "probability": p, "manual_until": until}

    def _publish_override(self, now: datetime) -> None:
        """把生效概率发布给概率 cron 守护（manual_override.json）。"""
        eff = self._effective_probability(now)
        payload = {
            "ts": now.isoformat(),
            "mode": eff["mode"],
            "probability": eff["probability"],
            "p_min": self.cfg.P_MIN,
            "p_max": self.cfg.P_MAX,
            "manual_until": eff["manual_until"],
        }
        try:
            _atomic_write(MANUAL_OVERRIDE_FILE, payload)
        except Exception as e:  # noqa: BLE001
            logger.error(f"[quiet_guard] 概率覆盖发布失败: {type(e).__name__}: {e}")

    # ------------------------------------------------------------------
    # 主配置联动（cmd_config.json「扩展功能→主动回复」双向同步）
    # ------------------------------------------------------------------
    def _read_panel_active_reply(self) -> dict | None:
        """读取主配置『扩展功能→主动回复』当前值（enable / possibility_reply）。"""
        data = _load_json(CMD_CONFIG_FILE)
        ltm = (data or {}).get("provider_ltm_settings") or {}
        ar = ltm.get("active_reply") or {}
        if not isinstance(ar, dict):
            return None
        return {
            "enable": bool(ar.get("enable", False)),
            "possibility_reply": _to_float(ar.get("possibility_reply"), 0.0),
        }

    def _effective_probability_for_panel(self) -> dict:
        """计算应同步到主配置的 (enable, possibility_reply)。

        off → 关闭；manual → 固定用 manual_value；
        auto/preset → 优先取概率守护实时算出的 final_probability
        （probability_state.json），无则按档位兜底。
        """
        ap = self.config.get("active_probability", {}) or {}
        mode = str(ap.get("mode", "auto") or "auto").strip().lower()
        if mode == "off":
            return {"enable": False, "possibility_reply": None}
        p = None
        if mode == "manual":
            # 手动模式：必须用主人指定的固定值，不能被 cron 实时值覆盖
            p = _to_float(ap.get("manual_value"), 0.02)
        else:
            state = _load_json(PROBABILITY_STATE_FILE)
            groups = (state or {}).get("groups") or []
            if isinstance(groups, list) and groups:
                p = _to_float(groups[0].get("final_probability"), None)
            if p is None:
                if mode == "preset":
                    p = {
                        "low": 0.005,
                        "normal": 0.02,
                        "high": 0.04,
                    }.get(str(ap.get("preset_level", "normal")), 0.02)
                else:  # auto 兜底
                    p = 0.02
        p = max(self.cfg.P_MIN, min(self.cfg.P_MAX, p))
        return {"enable": True, "possibility_reply": round(p, 4)}

    async def _sync_active_reply_to_cmd(self, now: datetime) -> None:
        """把当前生效概率同步到 cmd_config.json「扩展功能→主动回复」（引擎内存+落盘，立即生效）。"""
        try:
            target = self._effective_probability_for_panel()
            cfg = self.context.get_config()
            ltm = cfg.get("provider_ltm_settings")
            if not isinstance(ltm, dict):
                ltm = {}
                cfg["provider_ltm_settings"] = ltm
            ar = ltm.get("active_reply")
            if not isinstance(ar, dict):
                ar = {}
                ltm["active_reply"] = ar
            changed = False
            if bool(ar.get("enable", False)) != target["enable"]:
                ar["enable"] = target["enable"]
                changed = True
            if target["possibility_reply"] is not None:
                cur_p = _to_float(ar.get("possibility_reply"), -1.0)
                if abs(cur_p - target["possibility_reply"]) > 1e-9:
                    ar["possibility_reply"] = target["possibility_reply"]
                    changed = True
            if changed:
                await cfg.save_config_async()
                logger.info(
                    f"[quiet_guard] 已同步主配置「扩展功能→主动回复」: "
                    f"enable={target['enable']}, possibility_reply={target['possibility_reply']}"
                )
            self._synced_panel_ar = dict(target)
        except Exception as e:  # noqa: BLE001
            logger.error(f"[quiet_guard] 同步主配置主动回复失败: {type(e).__name__}: {e}")

    def _detect_panel_external_change(self, now: datetime) -> None:
        """检测主人在面板「扩展功能→主动回复」的手动改动并接管。

        首次运行（_synced_panel_ar 为 None）只记录基准，不做接管；
        之后若面板值与上次同步值不一致，视为外部改动：
          改概率 → 切 manual 手动模式（20 分钟自动回退）；
          关开关 → 切 off；开开关 → 切回 auto。
        """
        try:
            if self._synced_panel_ar is None:
                # 首次运行：记录当前面板值为基准（下一次循环起才做差异检测）
                cur = self._read_panel_active_reply()
                if cur is not None:
                    self._synced_panel_ar = cur
                return
            cur = self._read_panel_active_reply()
            if cur is None:
                return
            synced = self._synced_panel_ar
            if (
                cur["enable"] == synced["enable"]
                and abs(cur["possibility_reply"] - synced["possibility_reply"]) < 1e-9
            ):
                return  # 与上次同步值一致，无外部改动
            ap = self.config.get("active_probability", {}) or {}
            mode = str(ap.get("mode", "auto") or "auto").strip().lower()
            if not cur["enable"] and mode != "off":
                self._set_panel_value(["active_probability", "mode"], "off")
                logger.info("[quiet_guard] 检测到面板关闭『主动回复』，概率模式切换为 off")
                return
            if cur["enable"] and mode == "off":
                self._set_panel_value(["active_probability", "mode"], "auto")
                logger.info("[quiet_guard] 检测到面板开启『主动回复』，概率模式切换为 auto")
                return
            # 概率被外部改动 → 接管为 manual 手动模式（20 分钟自动回退）
            p = max(self.cfg.P_MIN, min(self.cfg.P_MAX, cur["possibility_reply"]))
            self._set_panel_value(["active_probability", "manual_value"], p)
            self._set_panel_value(["active_probability", "mode"], "manual")
            self._runtime["manual_activated_at"] = now.isoformat()
            self._save_runtime()
            logger.info(
                f"[quiet_guard] 检测到面板手动调整回复概率为 {p}，接管为 manual 模式"
            )
        except Exception as e:  # noqa: BLE001
            logger.error(f"[quiet_guard] 检测面板外部改动失败: {type(e).__name__}: {e}")

    # ------------------------------------------------------------------
    # 状态维护
    # ------------------------------------------------------------------
    def _refresh_all_states(self) -> None:
        now = datetime.now()

        # 1) 深夜禁言状态（与旧 cron 守护同一文件，格式一致）
        silent = self._quiet_enabled() and is_quiet(now, self.cfg)
        guess = now.replace(second=0, microsecond=0)
        for _ in range(48):
            guess = guess.replace(minute=0)
            if (self._quiet_enabled() and is_quiet(guess, self.cfg)) != silent:
                break
            guess = guess + timedelta(hours=1)
        else:
            guess = None
        _atomic_write(
            NIGHT_SILENCE_STATE,
            {
                "ts": now.isoformat(),
                "is_silent": silent,
                "quiet_range": quiet_range_text(self.cfg),
                "next_change_estimate": guess.isoformat() if guess else None,
            },
        )

        # 2) 被动截断 GC + 回写
        for uid in list(self._trunc._cutoff_until.keys()):
            self._trunc.is_truncated(uid, now)
        window = timedelta(
            minutes=self.cfg.PASSIVE_CUTOFF_MINUTES + self.cfg.GOODNIGHT_EXCHANGE_WINDOW
        )
        for uid in list(self._trunc._last_goodnight.keys()):
            if (now - self._trunc._last_goodnight[uid]) > window:
                self._trunc._last_goodnight.pop(uid, None)
                self._trunc._bot_said_goodnight.pop(uid, None)
        _atomic_write(PASSIVE_STATE, self._trunc.export_state())

        # 3) 批评截断 GC + 回写
        for uid in list(self._critic._cutoff_until.keys()):
            self._critic.is_truncated(uid, now)
        _atomic_write(CRITIC_STATE, self._critic.export_state())

    def _persist(self) -> None:
        """触发状态变化后立即持久化（原子写）。"""
        try:
            _atomic_write(PASSIVE_STATE, self._trunc.export_state())
            _atomic_write(CRITIC_STATE, self._critic.export_state())
        except Exception as e:  # noqa: BLE001
            logger.error(f"[quiet_guard] 状态持久化失败: {type(e).__name__}: {e}")

    # ------------------------------------------------------------------
    # 仪表盘 Web API（由 AstrBot Dashboard 统一托管，插件页面 iframe 调用）
    # ------------------------------------------------------------------
    def _register_web_api(self) -> None:
        """注册仪表盘 API：状态查询（GET）+ 解除截断（POST）。"""
        try:
            self.context.register_web_api(
                "/astrbot_plugin_quiet_guard/status",
                self._web_status,
                ["GET"],
                "规则守卫实时状态（仪表盘）",
            )
            self.context.register_web_api(
                "/astrbot_plugin_quiet_guard/untruncate",
                self._web_untruncate,
                ["POST"],
                "解除指定用户的截断（被动/批评/全部）",
            )
            logger.info(
                "[quiet_guard] 已注册仪表盘 API: /astrbot_plugin_quiet_guard/status, "
                "/astrbot_plugin_quiet_guard/untruncate"
            )
        except Exception as e:  # noqa: BLE001
            logger.error(f"[quiet_guard] 注册仪表盘 API 失败: {type(e).__name__}: {e}")

    @staticmethod
    def _list_cutoffs(cutoff_until, reasons=None, hits=None) -> list:
        """把 {uid: datetime} 截断表整理成仪表盘可读列表（按剩余时间升序）。"""
        now = datetime.now()
        reasons = reasons or {}
        hits = hits or {}
        out = []
        for uid, until in (cutoff_until or {}).items():
            if not isinstance(until, datetime):
                continue
            remain = int((until - now).total_seconds())
            if remain <= 0:
                continue
            out.append(
                {
                    "user_id": str(uid),
                    "until": until.isoformat(),
                    "remain_seconds": remain,
                    "remain_text": f"{remain // 60}分{remain % 60}秒",
                    "reason": reasons.get(str(uid)) or "未知",
                    "hits": hits.get(str(uid), 0),
                }
            )
        out.sort(key=lambda item: item["remain_seconds"])
        return out

    @staticmethod
    def _file_mtime(path: str):
        try:
            return datetime.fromtimestamp(os.path.getmtime(path)).isoformat()
        except OSError:
            return None

    async def _web_status(self) -> dict:
        """仪表盘状态 API：一次性返回守卫全部实时状态（纯读，无副作用）。"""
        try:
            now = datetime.now()
            ap = self.config.get("active_probability", {}) or {}
            pc = self.config.get("passive_cutoff", {}) or {}
            cc = self.config.get("criticism_cutoff", {}) or {}
            qh = self.config.get("quiet_hours", {}) or {}
            eff = self._effective_probability(now)
            panel_link = self._effective_probability_for_panel()
            prob_state = _load_json(PROBABILITY_STATE_FILE)
            override = _load_json(MANUAL_OVERRIDE_FILE)
            silent_state = _load_json(NIGHT_SILENCE_STATE)
            cmd_link = self._read_panel_active_reply()

            passive_extra = _parse_keywords(pc.get("extra_keywords"))
            critic_extra = _parse_keywords(cc.get("extra_keywords"))

            mode = str(ap.get("mode", "auto") or "auto").strip().lower()
            data = {
                "server_time": now.isoformat(),
                "server_time_text": now.strftime("%Y-%m-%d %H:%M:%S"),
                "uptime_seconds": max(0, int((now - self._started_at).total_seconds())),
                "total_silence": {
                    "enabled": self._total_silence_enabled(),
                },
                "quiet_hours": {
                    "enabled": self._quiet_enabled(),
                    "start_hour": _to_int(qh.get("start_hour"), 1) % 24,
                    "end_hour": _to_int(qh.get("end_hour"), 7) % 24,
                    "range_text": quiet_range_text(self.cfg),
                    "is_silent_now": bool(
                        self._quiet_enabled() and is_quiet(now, self.cfg)
                    ),
                    "next_change_estimate": silent_state.get("next_change_estimate"),
                },
                "passive_cutoff": {
                    "enabled": self._passive_enabled(),
                    "cutoff_minutes": self.cfg.PASSIVE_CUTOFF_MINUTES,
                    "goodnight_window_minutes": self.cfg.GOODNIGHT_EXCHANGE_WINDOW,
                    "extra_keywords": passive_extra,
                    "truncating": self._list_cutoffs(
                        self._trunc._cutoff_until, self._trunc._cutoff_reasons
                    ),
                },
                "criticism_cutoff": {
                    "enabled": self._critic_enabled(),
                    "cutoff_minutes": self.cfg.CRITICISM_CUTOFF_MINUTES,
                    "extra_keywords": critic_extra,
                    "truncating": self._list_cutoffs(
                        self._critic._cutoff_until,
                        self._critic._cutoff_reasons,
                        self._critic._hits,
                    ),
                },
                "probability": {
                    "mode": mode,
                    "preset_level": str(
                        ap.get("preset_level", "normal") or "normal"
                    ).strip().lower(),
                    "manual_value": _to_float(ap.get("manual_value"), 0.02),
                    "manual_revert_minutes": max(
                        1, _to_int(ap.get("manual_revert_minutes"), 20)
                    ),
                    "manual_until": eff.get("manual_until"),
                    "effective_enable": bool(panel_link.get("enable")),
                    "effective_probability": panel_link.get("possibility_reply"),
                    "p_min": self.cfg.P_MIN,
                    "p_max": self.cfg.P_MAX,
                    "override": override,
                    "probability_state_ts": prob_state.get("ts"),
                    "probability_state_groups": prob_state.get("groups") or [],
                },
                "cmd_link": {
                    "enable": bool(cmd_link.get("enable")) if cmd_link else None,
                    "possibility_reply": cmd_link.get("possibility_reply")
                    if cmd_link
                    else None,
                },
                "scene_aware": {
                    "enabled": self._scene_cfg()["enabled"],
                    "fallback_builtin": self._scene_cfg()["fallback_builtin"],
                    "strict_unknown": self._scene_cfg()["strict_unknown"],
                    "stats": dict(self._scene_stats),
                },
                "state_files": {
                    "silence_state_mtime": self._file_mtime(NIGHT_SILENCE_STATE),
                    "passive_state_mtime": self._file_mtime(PASSIVE_STATE),
                    "critic_state_mtime": self._file_mtime(CRITIC_STATE),
                    "runtime_mtime": self._file_mtime(RUNTIME_STATE),
                    "override_mtime": self._file_mtime(MANUAL_OVERRIDE_FILE),
                },
            }
            return {"success": True, "data": data}
        except Exception as e:  # noqa: BLE001
            logger.error(f"[quiet_guard] 仪表盘状态 API 异常: {type(e).__name__}: {e}")
            return {"success": False, "error": f"{type(e).__name__}: {e}", "data": {}}

    async def _web_untruncate(self) -> dict:
        """仪表盘解除 API：单独解除指定用户的截断。

        POST body: {"user_id": "...", "kind": "passive"|"criticism"|"both"}
        kind 缺省为 both（同时解除被动+批评截断）。
        解除后立即持久化，状态文件与内存同步。
        """
        try:
            data = {}
            try:
                from quart import request as _req

                data = await _req.get_json(silent=True) or {}
            except Exception:  # noqa: BLE001
                data = {}
            user_id = str(data.get("user_id") or "").strip()
            kind = str(data.get("kind") or "both").strip().lower()
            if not user_id:
                return {"success": False, "error": "缺少 user_id 参数", "data": {}}
            if kind not in ("passive", "criticism", "both"):
                return {
                    "success": False,
                    "error": f"kind 必须是 passive/criticism/both，收到「{kind}」",
                    "data": {},
                }
            cleared: list[str] = []
            if kind in ("passive", "both"):
                had = self._trunc.is_truncated(user_id, datetime.now())
                self._trunc.reset(user_id)
                cleared.append("passive" if had else "passive(未截断)")
            if kind in ("criticism", "both"):
                had = self._critic.is_truncated(user_id, datetime.now())
                self._critic.reset(user_id)
                cleared.append("criticism" if had else "criticism(未截断)")
            self._persist()
            logger.info(f"[quiet_guard] 仪表盘解除截断: user={user_id} kind={kind} cleared={cleared}")
            return {
                "success": True,
                "data": {"user_id": user_id, "kind": kind, "cleared": cleared},
            }
        except Exception as e:  # noqa: BLE001
            logger.error(f"[quiet_guard] 仪表盘解除 API 异常: {type(e).__name__}: {e}")
            return {"success": False, "error": f"{type(e).__name__}: {e}", "data": {}}

    # ------------------------------------------------------------------
    # 开关读取
    # ------------------------------------------------------------------
    def _total_silence_enabled(self) -> bool:
        return bool((self.config.get("total_silence", {}) or {}).get("enabled", False))

    def _quiet_enabled(self) -> bool:
        return bool((self.config.get("quiet_hours", {}) or {}).get("enabled", True))

    def _passive_enabled(self) -> bool:
        return bool((self.config.get("passive_cutoff", {}) or {}).get("enabled", True))

    def _critic_enabled(self) -> bool:
        return bool((self.config.get("criticism_cutoff", {}) or {}).get("enabled", True))

    # ------------------------------------------------------------------
    # 场景感知联动（v1.6.0）：防误判
    # ------------------------------------------------------------------
    def _scene_cfg(self) -> dict:
        sa = self.config.get("scene_aware", {}) or {}
        return {
            "enabled": bool(sa.get("enabled", True)),
            "fallback_builtin": bool(sa.get("fallback_builtin", True)),
            "strict_unknown": bool(sa.get("strict_unknown", True)),
        }

    async def _scene_verdict(self, event: AstrMessageEvent, text: str) -> SceneVerdict:
        """联动 context_aware 判定当前消息是否在跟本机说话。

        返回 SceneVerdict；场景感知被禁用时直接返回"视为对bot说话"。
        """
        cfg = self._scene_cfg()
        if not cfg["enabled"]:
            return SceneVerdict(True, "disabled", "场景感知已关闭（旧行为）")
        try:
            # fallback_builtin=关 时：context_aware 不可用则返回 unknown，不降级内置判断
            verdict = await self._scene.judge_async(
                event, text, allow_builtin=cfg["fallback_builtin"]
            )
            # 统计（供仪表盘展示防误判效果）
            self._scene_stats["used"] += 1
            self._scene_stats["source"] = verdict.source
            self._scene_stats["detail"] = verdict.detail
            if verdict.talking_to_bot is False:
                self._scene_stats["blocked"] += 1
            return verdict
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[quiet_guard] 场景感知判定异常，按可触发处理: {type(e).__name__}: {e}")
            return SceneVerdict(True, "error_fallback", f"异常降级: {type(e).__name__}")

    def _scene_should_block(self, verdict: SceneVerdict) -> bool:
        """按 strict_unknown 策略决定：该判定结果是否允许触发/维持截断。

        True  = 允许（判定为对 bot 说话，或严格模式关闭且未知）
        False = 禁止（明确不是对 bot 说话，或严格模式开启且未知）
        """
        return should_block(verdict, self._scene_cfg()["strict_unknown"])

    def _scene_allow_trigger(self, verdict: SceneVerdict) -> bool:
        """触发分支专用：是否允许本次消息触发新的截断。"""
        return allow_trigger(verdict, self._scene_cfg()["strict_unknown"])

    # ------------------------------------------------------------------
    # 入口守卫：最高优先级拦截
    # ------------------------------------------------------------------
    @filter.event_message_type(filter.EventMessageType.ALL, priority=100000)
    async def guard(self, event: AstrMessageEvent):
        """所有消息进入回复链路前先过守卫。命中规则即 stop_event。"""
        now = datetime.now()
        sender_id = str(event.get_sender_id() or "")
        text = (event.get_message_str() or "").strip()
        is_owner = sender_id in OWNER_IDS

        # ===== 0. 主人「守卫」指令：随时可用（含禁言时段），不经过 LLM =====
        if is_owner and text.startswith(COMMAND_PREFIX):
            reply = self._handle_command(text, now)
            event.set_result(event.plain_result(reply))
            event.stop_event()
            return

        # ===== 1. 总静音（关闭全部被动回复）：普通消息、被艾特、被引用一律不回复，
        #            同时停止当前会话（不调用 LLM）；仅主人「守卫」指令可响应 =====
        if self._total_silence_enabled():
            logger.info(f"[quiet_guard] 总静音：拦截一切被动回复 {self._sender(event)}")
            event.stop_event()
            return

        # ===== 2. 深夜禁言（对所有人，含主人）=====
        if self._quiet_enabled() and is_quiet(now, self.cfg):
            logger.info(f"[quiet_guard] 深夜禁言：拦截 {self._sender(event)}")
            event.stop_event()
            return

        # ===== 场景感知：一次性判定（批评/被动共用，避免重复联动 context_aware）=====
        scene_verdict = None
        if self._critic_enabled() or self._passive_enabled():
            scene_verdict = await self._scene_verdict(event, text)

        # ===== 3. 批评截断（带场景感知：只有判定为对 bot 说话才触发/拦截）=====
        if self._critic_enabled():
            verdict = scene_verdict
            allow = self._scene_should_block(verdict)
            if allow and self._critic.on_message(sender_id, text, now):
                logger.info(f"[quiet_guard] 批评触发截断: {sender_id}")
                self._persist()
                if not is_owner:
                    event.stop_event()
                return
            if self._critic.is_truncated(sender_id, now) and not is_owner:
                if allow:
                    logger.info(f"[quiet_guard] 批评截断中：拦截 {sender_id}")
                    event.stop_event()
                    return
                logger.info(
                    f"[quiet_guard] 场景感知：消息非针对本机，放行 {sender_id} "
                    f"[{verdict.source}] {verdict.detail}"
                )

        # ===== 4. 被动截断（互道晚安 / 话题结束语，带场景感知）=====
        if self._passive_enabled():
            verdict = scene_verdict
            allow = self._scene_should_block(verdict)
            if allow and self._trunc.on_user_message(sender_id, text, now):
                logger.info(f"[quiet_guard] 话题收尾触发截断: {sender_id}")
                self._persist()
                if not is_owner:
                    event.stop_event()
                return
            if self._trunc.is_truncated(sender_id, now) and not is_owner:
                if allow:
                    logger.info(f"[quiet_guard] 被动截断中：拦截 {sender_id}")
                    event.stop_event()
                    return
                logger.info(
                    f"[quiet_guard] 场景感知：消息非针对本机，放行 {sender_id} "
                    f"[{verdict.source}] {verdict.detail}"
                )

    # ------------------------------------------------------------------
    # 回复后钩子：本机回复"晚安" → 标记互道晚安，可能触发截断
    # ------------------------------------------------------------------
    @filter.after_message_sent()
    async def after_sent(self, event: AstrMessageEvent):
        """bot 回复内容含晚安关键词时调用 mark_bot_goodnight。"""
        try:
            if not self._passive_enabled():
                return
            now = datetime.now()
            sender_id = str(event.get_sender_id() or "")
            if sender_id in OWNER_IDS:
                return
            result = event.get_result()
            if result is None:
                return
            reply_text = ""
            for comp in getattr(result, "chain", []) or []:
                if isinstance(comp, Plain):
                    reply_text += getattr(comp, "text", "") or ""
            if not reply_text:
                return
            lowered = reply_text.lower().strip()
            if any(k.lower() in lowered for k in self.cfg.GOODNIGHT_KEYWORDS):
                self._trunc.mark_bot_goodnight(sender_id, now)
                self._persist()
        except Exception as e:  # noqa: BLE001
            logger.error(f"[quiet_guard] after_sent 异常: {type(e).__name__}: {e}")

    # ------------------------------------------------------------------
    # 主人指令
    # ------------------------------------------------------------------
    def _handle_command(self, text: str, now: datetime) -> str:
        parts = text.strip().split()
        if len(parts) < 2:
            return self._cmd_help()
        cmd = parts[1]
        if cmd == "状态":
            return self._cmd_status(now)
        if cmd == "概率":
            return self._cmd_probability(parts[2:], now)
        if cmd == "被动":
            return self._cmd_toggle(["passive_cutoff", "enabled"], parts[2:], "被动截断")
        if cmd == "静音":
            return self._cmd_silence(parts[2:])
        if cmd == "批评":
            return self._cmd_toggle(["criticism_cutoff", "enabled"], parts[2:], "批评截断")
        if cmd == "禁言":
            return self._cmd_quiet(parts[2:])
        if cmd in ("批评词", "收尾词"):
            section = "criticism_cutoff" if cmd == "批评词" else "passive_cutoff"
            return self._cmd_keywords(section, text, parts[2:])
        if cmd == "解除":
            return self._cmd_untruncate(parts[2:])
        return self._cmd_help()

    def _cmd_help(self) -> str:
        return (
            "「守卫」指令菜单：\n"
            "· 守卫 状态 —— 查看当前配置\n"
            "· 守卫 概率 <0.001~0.05> —— 手动概率，默认20分钟后自动切回auto\n"
            "· 守卫 概率 自动 —— 立即切回自动调控\n"
            "· 守卫 被动 开|关 —— 被动截断开关\n"
            "· 守卫 批评 开|关 —— 批评截断开关\n"
            "· 守卫 批评词 添加|删除 <词>（列表 可查）\n"
            "· 守卫 收尾词 添加|删除 <词>（列表 可查）\n"
            "· 守卫 禁言 开|关 —— 深夜禁言开关\n"
            "· 守卫 禁言 <起> <止> —— 如「守卫 禁言 23 7」\n"
            "· 守卫 解除 <用户ID> —— 同时解除该用户被动+批评截断（仪表盘也可单独删）\n"
            "· 场景感知联动：context_aware 判定是否真在跟本机说话，防误判（面板可调）"
        )

    def _cmd_status(self, now: datetime) -> str:
        eff = self._effective_probability(now)
        ap = self.config.get("active_probability", {}) or {}
        pc = self.config.get("passive_cutoff", {}) or {}
        cc = self.config.get("criticism_cutoff", {}) or {}
        qh = self.config.get("quiet_hours", {}) or {}
        revert_min = max(1, _to_int(ap.get("manual_revert_minutes"), 20))

        if eff["mode"] == "manual":
            p_line = (
                f"manual（固定 {eff['probability']:.3f}，"
                f"自动回退于 {eff['manual_until'] or '?'}，回退时长{revert_min}分钟）"
            )
        else:
            p_line = f"auto（区间 {self.cfg.P_MIN:.3f}~{self.cfg.P_MAX:.3f}）"

        quiet_text = (
            f"{'开' if self._quiet_enabled() else '关'} | {self.cfg.QUIET_START_HOUR:02d}:00~次日{self.cfg.QUIET_END_HOUR:02d}:00"
        )
        passive_extra = _parse_keywords(pc.get("extra_keywords"))
        critic_extra = _parse_keywords(cc.get("extra_keywords"))
        sa = self._scene_cfg()

        return (
            "【守卫配置状态】\n"
            f"· 主动概率：{p_line}\n"
            f"· 被动截断：{'开' if self._passive_enabled() else '关'} | {self.cfg.PASSIVE_CUTOFF_MINUTES}分钟 | 追加词: {'、'.join(passive_extra) if passive_extra else '无'}\n"
            f"· 批评截断：{'开' if self._critic_enabled() else '关'} | {self.cfg.CRITICISM_CUTOFF_MINUTES}分钟 | 追加词: {'、'.join(critic_extra) if critic_extra else '无'}\n"
            f"· 深夜禁言：{quiet_text}\n"
            f"· 场景感知：{'开' if sa['enabled'] else '关'} | 内置降级{'开' if sa['fallback_builtin'] else '关'} | 未知保守{'开' if sa['strict_unknown'] else '关'} | 已防误判 {self._scene_stats['blocked']} 次"
        )

    def _cmd_probability(self, args, now: datetime) -> str:
        if not args:
            return "用法：守卫 概率 <0.001~0.05> 或 守卫 概率 自动"
        raw = args[0]
        if raw in ("自动", "auto"):
            self._set_panel_value(["active_probability", "mode"], "auto")
            self._runtime.pop("manual_activated_at", None)
            self._save_runtime()
            return "已切回自动调控（按群内bot/管理员数量阶梯计算）"
        try:
            value = float(raw)
        except ValueError:
            return f"无法解析数值「{raw}」，用法：守卫 概率 <0.001~0.05>"
        value = max(self.cfg.P_MIN, min(self.cfg.P_MAX, value))
        revert_min = max(1, _to_int(
            (self.config.get("active_probability", {}) or {}).get("manual_revert_minutes"), 20
        ))
        self._set_panel_value(["active_probability", "manual_value"], value)
        self._set_panel_value(["active_probability", "mode"], "manual")
        self._runtime["manual_activated_at"] = now.isoformat()
        self._save_runtime()
        until = now + timedelta(minutes=revert_min)
        return (
            f"已切换为手动概率 {value:.3f}（钳制区间 {self.cfg.P_MIN:.3f}~{self.cfg.P_MAX:.3f}），"
            f"{revert_min}分钟后({until.strftime('%H:%M')})自动切回auto；"
            "发「守卫 概率 自动」可提前切回"
        )

    def _cmd_toggle(self, keys, args, label: str) -> str:
        if not args or args[0] not in ("开", "关"):
            return f"用法：守卫 {label.replace('截断', '').replace('深夜', '')} 开|关"
        enabled = args[0] == "开"
        self._set_panel_value(keys, enabled)
        return f"已{'启用' if enabled else '禁用'}{label}"

    def _cmd_quiet(self, args) -> str:
        if not args:
            return "用法：守卫 禁言 开|关，或 守卫 禁言 <起> <止>（如 23 7）"
        first = args[0]
        if first in ("开", "关"):
            self._set_panel_value(["quiet_hours", "enabled"], first == "开")
            return f"已{'启用' if first == '开' else '禁用'}深夜禁言"
        if len(args) < 2:
            return "用法：守卫 禁言 <起> <止>（如 23 7），起止相等视为不设禁言"
        try:
            start = int(args[0]) % 24
            end = int(args[1]) % 24
        except ValueError:
            return "小时必须是 0~23 的整数"
        self._set_panel_value(["quiet_hours", "start_hour"], start)
        self._set_panel_value(["quiet_hours", "end_hour"], end)
        self._set_panel_value(["quiet_hours", "enabled"], True)
        if start == end:
            return f"已设置禁言 {start:02d}:00~次日{end:02d}:00（起止相等，视为不设禁言）"
        return f"已设置禁言时段：{start:02d}:00~次日{end:02d}:00"

    def _cmd_keywords(self, section: str, text: str, args) -> str:
        key = "extra_keywords"
        current = _parse_keywords((self.config.get(section, {}) or {}).get(key))
        label = "批评" if section == "criticism_cutoff" else "收尾"
        if not args:
            return f"用法：守卫 {label}词 添加 <词> / 删除 <词> / 列表"
        op = args[0]
        if op == "列表":
            if not current:
                return f"当前追加{label}关键词：无"
            return f"当前追加{label}关键词：\n" + "、".join(current)
        if op not in ("添加", "删除"):
            return f"用法：守卫 {label}词 添加 <词> / 删除 <词> / 列表"
        idx = text.find(op)
        keyword = text[idx + len(op):].strip().strip("，,、;； ")
        if not keyword:
            return f"请在「{op}」后输入关键词"
        if op == "添加":
            if keyword in current:
                return f"关键词「{keyword}」已存在"
            current.append(keyword)
            self._set_panel_value([section, key], current)
            return f"已添加{label}关键词「{keyword}」（当前 {len(current)} 个）"
        # 删除
        removed = [k for k in current if k != keyword]
        if len(removed) == len(current):
            return f"关键词「{keyword}」不存在于追加列表"
        self._set_panel_value([section, key], removed)
        return f"已删除{label}关键词「{keyword}」（剩余 {len(removed)} 个）"

    def _cmd_untruncate(self, args) -> str:
        """守卫 解除 <用户ID>：同时解除该用户的被动+批评截断。"""
        if not args:
            return "用法：守卫 解除 <用户ID>（也可在仪表盘截断列表单独删除）"
        user_id = args[0].strip()
        now = datetime.now()
        p_had = self._trunc.is_truncated(user_id, now)
        c_had = self._critic.is_truncated(user_id, now)
        self._trunc.reset(user_id)
        self._critic.reset(user_id)
        self._persist()
        lines = [f"已解除 {user_id} 的截断："]
        lines.append(f"· 被动截断：{'已解除' if p_had else '本就未截断'}")
        lines.append(f"· 批评截断：{'已解除' if c_had else '本就未截断'}")
        if not (p_had or c_had):
            lines.append("（该用户当前没有任何截断状态）")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------
    @staticmethod
    def _sender(event: AstrMessageEvent) -> str:
        uid = event.get_sender_id()
        plat = event.get_platform_name()
        return f"{uid}@{plat}" if uid else f"unknown@{plat}"
