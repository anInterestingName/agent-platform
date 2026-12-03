"""电商合规硬护栏（防导流、防乱承诺、防违禁词）与轻量情绪熔断检测。"""

from __future__ import annotations

import re
from dataclasses import dataclass

# 导流私域红线（抖店/淘宝严控导流站外）
_DIVERSION_PATTERNS = [
    re.compile(r"(加|联系|发我|私信).{0,4}(微信|vx|v信|威信|微信号|qq|企微)", re.IGNORECASE),
    re.compile(r"(微信号|vx号|二维码|站外链接|扫.{0,3}码加)", re.IGNORECASE),
]

# 严禁 AI 擅自承诺赔付、免单或好评返现
_PROMISE_PATTERNS = [
    re.compile(r"(给你|为您|直接).{0,4}(免单|全额退款|退差价|赔付|赔偿\d+|补发一台)"),
    re.compile(r"(假一赔十|好评返现|返现\d+元|保证今天必到|100%今天送达)"),
]

# 明确转人工与高危客诉触发词
_EXPLICIT_HANDOFF_KEYWORDS = ("转人工", "找人工", "人工客服", "真人客服", "叫客服")
_HIGH_RISK_COMPLAINT_KEYWORDS = (
    "12315",
    "投诉",
    "举报",
    "工商局",
    "起诉",
    "法院",
    "曝光",
    "平台介入",
    "骗子",
    "黑店",
    "垃圾店铺",
)
_NEGATIVE_EMOTION_KEYWORDS = (
    "太慢了",
    "气死",
    "无语",
    "烦死了",
    "怎么还没",
    "敷衍",
    "差评",
    "退货退款",
    "不想买",
    "骗人",
)


@dataclass(frozen=True)
class EmotionAssessment:
    """单轮输入情绪与升级风险判定结果。"""

    emotion: str  # neutral / anxious / frustrated / angry
    escalation_risk: str  # low / medium / high
    explicit_handoff: bool
    is_negative: bool
    reason: str = ""


@dataclass(frozen=True)
class GuardrailVerdict:
    """输出合规检查裁决结果。"""

    allowed: bool
    rule_code: str = ""
    safe_reply: str = ""
    require_handoff: bool = False


class EcommerceGuardrail:
    """电商客服确定性输入情绪评估与输出合规拦截器。"""

    def assess_input(self, text: str) -> EmotionAssessment:
        content = text.strip()
        if any(k in content for k in _EXPLICIT_HANDOFF_KEYWORDS):
            return EmotionAssessment(
                emotion="neutral",
                escalation_risk="high",
                explicit_handoff=True,
                is_negative=False,
                reason="用户主动请求转人工",
            )
        if any(k in content for k in _HIGH_RISK_COMPLAINT_KEYWORDS):
            return EmotionAssessment(
                emotion="angry",
                escalation_risk="high",
                explicit_handoff=False,
                is_negative=True,
                reason="命中高危客诉/维权关键词",
            )
        if any(k in content for k in _NEGATIVE_EMOTION_KEYWORDS):
            return EmotionAssessment(
                emotion="frustrated",
                escalation_risk="medium",
                explicit_handoff=False,
                is_negative=True,
                reason="检测到明显负面/焦急情绪",
            )
        return EmotionAssessment(
            emotion="neutral",
            escalation_risk="low",
            explicit_handoff=False,
            is_negative=False,
        )

    def inspect_output(
        self, reply: str, *, extra_forbidden_words: list[str] | None = None
    ) -> GuardrailVerdict:
        """在回复发往渠道/用户前执行确定性合规拦截。"""
        for pat in _DIVERSION_PATTERNS:
            if pat.search(reply):
                return GuardrailVerdict(
                    allowed=False,
                    rule_code="PLATFORM_DIVERSION_BLOCKED",
                    safe_reply="您好，为保障您的交易安全，请直接在当前官方客服窗口沟通，我这边为您持续跟进处理。",
                    require_handoff=False,
                )

        for pat in _PROMISE_PATTERNS:
            if pat.search(reply):
                return GuardrailVerdict(
                    allowed=False,
                    rule_code="UNAUTHORIZED_PROMISE_BLOCKED",
                    safe_reply="您反馈的售后/赔付诉求我已登记，这类方案需要人工专员为您核实确认，正在为您优先转接人工客服。",
                    require_handoff=True,
                )

        for word in extra_forbidden_words or []:
            w = word.strip()
            if w and w in reply:
                return GuardrailVerdict(
                    allowed=False,
                    rule_code="CUSTOM_FORBIDDEN_WORD",
                    safe_reply="您好，关于您咨询的问题我需要为您进一步核实，正在为您转接人工客服处理。",
                    require_handoff=True,
                )

        return GuardrailVerdict(allowed=True, safe_reply=reply)
