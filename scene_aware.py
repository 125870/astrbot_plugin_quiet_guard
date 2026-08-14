"""
场景感知联动模块（quiet_guard v1.6.0）

联动「上下文场景感知增强」(astrbot_plugin_context_aware) 判断一条消息
究竟是不是在跟本机(bot)说话，用于给 批评截断 / 被动截断 防误判：

  * 群友之间互道晚安、话题收尾 —— 不该截断本机与该用户；
  * 群友批评的是别人（@别人/引用别人/聊天场景）—— 不该触发批评截断；
  * 只有高置信度地判定"这话是对 bot 说的"，才允许触发截断。

判定优先级（由强到弱）：
  1. context_aware 已注入当前消息记录（event extra）—— 直接采用其 talking_to；
  2. 联动 context_aware 推断引擎：用其 SceneAnalyzer + 会话历史实时推断；
  3. 内置基础降级：私聊 / @bot / 引用bot / 唤醒词前缀 —— 命中则视为对 bot 说；
  4. 仍无法判断 —— 返回 unknown，由上层 strict_unknown 策略决定（默认不触发）。

设计原则：
  * 只读联动：不修改 context_aware 任何状态，全部 try/except 兜底；
  * 纯加法：context_aware 未安装/未激活时自动降级，绝不报错；
  * 零 Token：全部为本地规则计算。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Optional

logger = logging.getLogger("quiet_guard.scene_aware")

# context_aware 插件注入到事件 extra 的键（与其 ExtraKeys.CURRENT_MESSAGE_RECORD 保持一致）
EXTRA_CURRENT_MESSAGE_RECORD = "_context_aware_current_message_record"
# context_aware 插件的注册名
CONTEXT_AWARE_NAME = "astrbot_plugin_context_aware"


@dataclass
class SceneVerdict:
    """场景判定结果。

    talking_to_bot:
      True  —— 高置信度：这话是对 bot 说的（允许触发截断）
      False —— 明确不是对 bot 说（群聊场景 / 指向他人，禁止触发）
      None  —— 无法判断（由 strict_unknown 策略决定）
    source: 判定来源（context_aware_extra / context_aware_engine / builtin / unknown）
    detail: 判定细节（供日志与仪表盘展示）
    """

    talking_to_bot: Optional[bool]
    source: str
    detail: str


def find_context_aware_instance() -> Any:
    """通过 AstrBot star 注册表查找 context_aware 插件实例。

    未安装 / 未激活 / 内部异常一律返回 None，保证零侵入。
    """
    try:
        from astrbot.core.star.star import star_map
    except Exception:
        return None
    for md in star_map.values():
        try:
            if md and getattr(md, "activated", True) and md.name == CONTEXT_AWARE_NAME:
                return md.star_cls
        except Exception:
            continue
    # 兜底：按模块路径关键字匹配（兼容改名/别名）
    for md in star_map.values():
        try:
            if (
                md
                and getattr(md, "activated", True)
                and md.module_path
                and "context_aware" in str(md.module_path)
            ):
                return md.star_cls
        except Exception:
            continue
    return None


def should_block(verdict: SceneVerdict, strict_unknown: bool) -> bool:
    """按 strict_unknown 策略决定：该判定结果是否允许触发/维持截断。

    True  = 允许（判定为对 bot 说话，或严格模式关闭且未知）
    False = 禁止（明确不是对 bot 说话，或严格模式开启且未知）
    """
    if verdict.talking_to_bot is True:
        return True
    if verdict.talking_to_bot is False:
        return False
    # None：无法判断，由严格模式兜底
    return not strict_unknown


def allow_trigger(verdict: SceneVerdict, strict_unknown: bool) -> bool:
    """触发分支专用：是否允许本次消息触发新的截断。"""
    return should_block(verdict, strict_unknown)


def builtin_judge(
    event: Any, text: str, bot_id: str, bot_name: str = ""
) -> Optional[bool]:
    """内置基础降级判断：命中即视为对 bot 说话，否则返回 None（无法判断）。

    覆盖：私聊 / @bot / 引用bot消息 / 唤醒词（bot 昵称前缀）。
    """
    if not bot_id:
        return None
    # 私聊：天然就是跟 bot 说话
    try:
        if event.is_private_chat():
            return True
    except Exception:
        pass
    try:
        comps = event.get_messages() or []
    except Exception:
        comps = []
    for comp in comps:
        t = getattr(comp, "target", None)
        if t is not None and str(t) == str(bot_id):
            return True  # @bot
    for comp in comps:
        sid = getattr(comp, "sender_id", None)
        if sid is not None and str(sid) == str(bot_id):
            return True  # 引用的是 bot 的消息
    # 唤醒词：文本以 bot 昵称开头（如「222 你闭嘴」）
    t = (text or "").strip()
    if t:
        names = [n.strip() for n in str(bot_name or "").replace(",", " ").split() if n.strip()]
        for n in names:
            low_t = t.lower()
            if low_t.startswith(n.lower()) or low_t.startswith("@" + n.lower()):
                return True
    return None


class SceneAwareJudger:
    """场景感知判定器（联动 context_aware + 内置降级）。"""

    def __init__(self, instance_finder: Optional[Callable[[], Any]] = None):
        self._instance_finder = instance_finder or find_context_aware_instance

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------
    def judge(self, event: Any, text: str, allow_builtin: bool = True) -> SceneVerdict:
        """同步判定（测试 / 非异步环境用）。

        allow_builtin=False：context_aware 不可用时不再降级内置判断，
        直接返回 unknown，由上层 strict_unknown 策略保守处理。
        """
        verdict = self._judge_from_extra(event)
        if verdict is not None:
            return verdict
        verdict = self._judge_via_engine(event)
        if verdict is not None:
            return verdict
        # 私聊是天然高置信信号：不依赖 context_aware，也不受 allow_builtin 关闭影响
        try:
            if event.is_private_chat():
                return SceneVerdict(True, "builtin", "私聊（天然对bot说话）")
        except Exception:
            pass
        if not allow_builtin:
            return SceneVerdict(
                None, "unknown", "context_aware 不可用且关闭内置降级（保守不触发）"
            )
        return self._judge_builtin(event, text)

    async def judge_async(
        self, event: Any, text: str, allow_builtin: bool = True
    ) -> SceneVerdict:
        """异步判定（生产环境用）：比同步版多拿到 Bot 上次回复对象，规则4 更准。"""
        verdict = self._judge_from_extra(event)
        if verdict is not None:
            return verdict
        verdict = await self._judge_via_engine_async(event)
        if verdict is not None:
            return verdict
        # 私聊是天然高置信信号：不依赖 context_aware，也不受 allow_builtin 关闭影响
        try:
            if event.is_private_chat():
                return SceneVerdict(True, "builtin", "私聊（天然对bot说话）")
        except Exception:
            pass
        if not allow_builtin:
            return SceneVerdict(
                None, "unknown", "context_aware 不可用且关闭内置降级（保守不触发）"
            )
        return self._judge_builtin(event, text)

    # ------------------------------------------------------------------
    # 内部实现
    # ------------------------------------------------------------------
    @staticmethod
    def _judge_from_extra(event: Any) -> Optional[SceneVerdict]:
        """1) context_aware 已注入当前消息记录（通常 guard 在最前读不到，但保留兼容）。"""
        try:
            rec = event.get_extra(EXTRA_CURRENT_MESSAGE_RECORD, None)
        except Exception:
            return None
        if rec is None:
            return None
        tt = getattr(rec, "talking_to", None)
        if tt is None:
            return None
        if tt == "bot":
            return SceneVerdict(True, "context_aware_extra", "talking_to=bot（明确对bot说话）")
        if tt == "group":
            return SceneVerdict(False, "context_aware_extra", "talking_to=group（群聊场景，未指向bot）")
        return SceneVerdict(False, "context_aware_extra", f"talking_to={tt}（指向他人）")

    def _judge_via_engine(self, event: Any) -> Optional[SceneVerdict]:
        """2) 联动 context_aware 推断引擎（同步路径，历史用内存列表）。"""
        ca = self._safe_instance()
        if ca is None:
            return None
        analyzer = getattr(ca, "_analyzer", None)
        sessions = getattr(ca, "_sessions", None)
        if analyzer is None or sessions is None:
            return None
        try:
            msg = analyzer.extract_message(event)
            if msg is None:
                return None
            history = self._safe_history(sessions, event)
            if history is None:
                return None
            reason = analyzer.infer_addressee(msg, history)
            return _verdict_from_message(msg, reason)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[quiet_guard] context_aware 引擎联动失败(同步): {type(e).__name__}: {e}")
            return None

    async def _judge_via_engine_async(self, event: Any) -> Optional[SceneVerdict]:
        """2) 联动 context_aware 推断引擎（异步路径，可拿到 Bot 上次回复对象）。"""
        ca = self._safe_instance()
        if ca is None:
            return None
        analyzer = getattr(ca, "_analyzer", None)
        sessions = getattr(ca, "_sessions", None)
        if analyzer is None or sessions is None:
            return None
        try:
            msg = analyzer.extract_message(event)
            if msg is None:
                return None
            umo = getattr(event, "unified_msg_origin", None)
            bot_replied_to = ""
            bot_replied_to_name = ""
            history: list = []
            if umo:
                try:
                    if hasattr(sessions, "has_session") and sessions.has_session(umo):
                        snap = await sessions.get_snapshot_async(umo)
                        history = list(getattr(snap, "messages", []) or [])
                        bot_replied_to = str(getattr(snap, "bot_last_replied_to", "") or "")
                        bot_replied_to_name = str(
                            getattr(snap, "bot_last_replied_to_name", "") or ""
                        )
                except Exception:  # noqa: BLE001
                    history = self._safe_history(sessions, event) or []
            reason = analyzer.infer_addressee(
                msg,
                history,
                bot_replied_to=bot_replied_to,
                bot_replied_to_name=bot_replied_to_name,
            )
            return _verdict_from_message(msg, reason)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[quiet_guard] context_aware 引擎联动失败(异步): {type(e).__name__}: {e}")
            return None

    @staticmethod
    def _safe_history(sessions: Any, event: Any) -> Optional[list]:
        """从 context_aware 会话管理器安全读取历史消息（失败返回 None）。"""
        umo = getattr(event, "unified_msg_origin", None)
        if not umo:
            return None
        try:
            if hasattr(sessions, "has_session") and not sessions.has_session(umo):
                return []
            msgs = sessions.get_messages_list(umo)
            return list(msgs) if msgs else []
        except Exception:  # noqa: BLE001
            return None

    def _judge_builtin(self, event: Any, text: str) -> SceneVerdict:
        """3) 内置基础降级。"""
        bot_id = ""
        bot_name = ""
        try:
            bot_id = str(event.get_self_id() or "")
        except Exception:
            pass
        try:
            bot_name = str(event.get_self_name() or "")
        except Exception:
            pass
        r = builtin_judge(event, text, bot_id, bot_name)
        if r is not None:
            return SceneVerdict(
                r, "builtin", "私聊/@bot/引用bot/唤醒词命中" if r else "builtin_neg"
            )
        return SceneVerdict(None, "unknown", "无法判断对话对象（保守不触发）")

    def _safe_instance(self) -> Any:
        try:
            return self._instance_finder()
        except Exception:  # noqa: BLE001
            return None


def _verdict_from_message(msg: Any, reason: str) -> SceneVerdict:
    """把 context_aware 的推断结果转成 SceneVerdict。"""
    tt = getattr(msg, "talking_to", "group")
    if tt == "bot":
        return SceneVerdict(True, "context_aware_engine", f"推断规则: {reason}")
    if tt == "group":
        return SceneVerdict(False, "context_aware_engine", f"推断规则: {reason}（群聊场景）")
    return SceneVerdict(False, "context_aware_engine", f"推断规则: {reason}（指向 {tt}）")
