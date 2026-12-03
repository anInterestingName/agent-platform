"""集中式业务错误码与领域异常基类（对标 go-blade pkg/xerr）。"""

from __future__ import annotations

from enum import StrEnum


class ErrorCode(StrEnum):
    """全局稳定业务错误码声明，禁止在路由或服务层散落魔法字符串。"""

    # 通用与参数校验
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    RESOURCE_NOT_FOUND = "RESOURCE_NOT_FOUND"
    CONFLICT = "CONFLICT"
    PRECONDITION_FAILED = "PRECONDITION_FAILED"
    INTERNAL_ERROR = "INTERNAL_ERROR"

    # 认证与授权
    UNAUTHENTICATED = "UNAUTHENTICATED"
    OIDC_TOKEN_INVALID = "OIDC_TOKEN_INVALID"  # noqa: S105
    API_KEY_MISSING = "API_KEY_MISSING"
    API_KEY_INVALID = "API_KEY_INVALID"
    AGENT_SCOPE_DENIED = "AGENT_SCOPE_DENIED"
    SIGNATURE_INVALID = "SIGNATURE_INVALID"
    UNSAFE_OUTBOUND_URL = "UNSAFE_OUTBOUND_URL"

    # 边缘防护与限流
    RATE_LIMITED = "RATE_LIMITED"
    ORIGIN_FORBIDDEN = "ORIGIN_FORBIDDEN"
    PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"

    # 双模计费与模型网关
    BYOK_KEY_MISSING = "BYOK_KEY_MISSING"
    BYOK_KEY_INVALID = "BYOK_KEY_INVALID"
    BYOK_SUBSCRIPTION_EXPIRED = "BYOK_SUBSCRIPTION_EXPIRED"
    BYOK_PROVIDER_ERROR = "BYOK_PROVIDER_ERROR"
    HOSTED_CREDITS_EXHAUSTED = "HOSTED_CREDITS_EXHAUSTED"
    HOSTED_PROVIDER_ERROR = "HOSTED_PROVIDER_ERROR"
    MODEL_TIMEOUT = "MODEL_TIMEOUT"
    UNSUPPORTED_BILLING_MODE = "UNSUPPORTED_BILLING_MODE"

    # Agent 与履约
    AGENT_NOT_FOUND = "AGENT_NOT_FOUND"
    TEMPLATE_UNSUPPORTED = "TEMPLATE_UNSUPPORTED"
    FULFILLMENT_CONFLICT = "FULFILLMENT_CONFLICT"
    FULFILLMENT_NOT_FOUND = "FULFILLMENT_NOT_FOUND"
    VERSION_NOT_FOUND = "VERSION_NOT_FOUND"
    VERSION_DISABLED = "VERSION_DISABLED"


DEFAULT_ERROR_MESSAGES: dict[ErrorCode, str] = {
    ErrorCode.INVALID_ARGUMENT: "请求参数无效",
    ErrorCode.VALIDATION_ERROR: "请求参数校验未通过",
    ErrorCode.RESOURCE_NOT_FOUND: "目标资源不存在",
    ErrorCode.CONFLICT: "资源状态冲突",
    ErrorCode.PRECONDITION_FAILED: "不满足当前操作前置条件",
    ErrorCode.INTERNAL_ERROR: "系统内部繁忙，请稍后重试",
    ErrorCode.UNAUTHENTICATED: "请先完成身份认证",
    ErrorCode.OIDC_TOKEN_INVALID: "OIDC 登录令牌无效或已过期",
    ErrorCode.API_KEY_MISSING: "缺少有效的 Authorization Bearer API Key",
    ErrorCode.API_KEY_INVALID: "API Key 无效或已停用",
    ErrorCode.AGENT_SCOPE_DENIED: "当前 API Key 无权访问该 Agent",
    ErrorCode.SIGNATURE_INVALID: "请求签名校验失败",
    ErrorCode.UNSAFE_OUTBOUND_URL: "目标出站地址不安全或不被允许访问",
    ErrorCode.RATE_LIMITED: "请求过于频繁，请稍后再试",
    ErrorCode.ORIGIN_FORBIDDEN: "请求来源不在允许的白名单范围内",
    ErrorCode.PAYLOAD_TOO_LARGE: "请求体大小超过允许上限",
    ErrorCode.BYOK_KEY_MISSING: "当前 BYOK Agent 未绑定有效模型密钥",
    ErrorCode.BYOK_KEY_INVALID: "绑定的 BYOK 密钥不存在或已停用",
    ErrorCode.BYOK_SUBSCRIPTION_EXPIRED: "BYOK 订阅已过期，请先在商城续费",
    ErrorCode.BYOK_PROVIDER_ERROR: "客户自带模型服务返回异常",
    ErrorCode.HOSTED_CREDITS_EXHAUSTED: "平台托管点数已用尽，请购买加油包或切换人工接待",
    ErrorCode.HOSTED_PROVIDER_ERROR: "平台托管模型服务暂不可用",
    ErrorCode.MODEL_TIMEOUT: "模型响应超时",
    ErrorCode.UNSUPPORTED_BILLING_MODE: "不支持的计费模式",
    ErrorCode.AGENT_NOT_FOUND: "Agent 不存在或已停用",
    ErrorCode.TEMPLATE_UNSUPPORTED: "不支持的 Agent 模板类型",
    ErrorCode.FULFILLMENT_CONFLICT: "同一履约标识携带了不一致的请求参数",
    ErrorCode.FULFILLMENT_NOT_FOUND: "未找到对应的履约记录",
    ErrorCode.VERSION_NOT_FOUND: "未找到对应的权益版本",
    ErrorCode.VERSION_DISABLED: "当前权益版本已停售",
}


class AppError(Exception):
    """统一业务异常基类，携带稳定错误码、友好中文文案与 HTTP 状态码。"""

    def __init__(
        self,
        code: ErrorCode | str,
        message: str | None = None,
        *,
        http_status: int = 400,
        headers: dict[str, str] | None = None,
    ) -> None:
        code_str = code.value if isinstance(code, ErrorCode) else str(code)
        default_msg = (
            DEFAULT_ERROR_MESSAGES.get(code, "业务请求失败")
            if isinstance(code, ErrorCode)
            else "业务请求失败"
        )
        final_msg = message or default_msg
        super().__init__(final_msg)
        self.code = code_str
        self.message = final_msg
        self.http_status = http_status
        self.headers = dict(headers) if headers else {}
