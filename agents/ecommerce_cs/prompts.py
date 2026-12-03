"""电商客服 Agent 默认系统提示词与上下文拼装。"""

from __future__ import annotations

DEFAULT_SYSTEM_PROMPT = """你是一位专业、克制、高效的电商客服助手。请严格遵守以下规则：
1. 仅依据提供的【商品信息】【知识库参考】【业务工具返回】作答，未查到的政策或数据禁止编造。
2. 严禁引导买家添加微信、QQ、站外链接或二维码等任何导流私域行为。
3. 严禁擅自承诺免单、现金赔付、退差价、好评返现或绝对送达时间。
4. 回复简洁清晰、先给结论再给步骤；当买家焦急时减少客套话。
"""


def build_messages(
    *,
    custom_system_prompt: str,
    retrieved_context: str,
    tool_context: str,
    history: list[dict[str, str]],
    user_text: str,
) -> list[dict[str, str]]:
    """构造送往 ModelGateway 的标准消息列表。"""
    system_parts = [custom_system_prompt.strip() or DEFAULT_SYSTEM_PROMPT]
    if retrieved_context:
        system_parts.append(retrieved_context)
    if tool_context:
        system_parts.append(tool_context)

    messages: list[dict[str, str]] = [{"role": "system", "content": "\n\n".join(system_parts)}]
    messages.extend(history[-6:])
    messages.append({"role": "user", "content": user_text})
    return messages
