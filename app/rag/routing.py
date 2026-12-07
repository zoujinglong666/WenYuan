"""规则路由：零成本判断输入是否需要检索知识库。

这是 Agentic RAG 路由的第一道闸 —— 问候/感谢/告别这类闲聊直接被
确定性规则拦下，一次 LLM 调用都不花，闲聊的首字延迟从「全链路数秒」
降到「纯生成」。规则拿不准的一律放行检索（宁多检不漏检）。
"""

from __future__ import annotations

#: 闲聊特征词（小写匹配）
_CHITCHAT_HINTS = (
    "你好",
    "您好",
    "哈喽",
    "hello",
    "hi",
    "在吗",
    "谢谢",
    "多谢",
    "感谢",
    "thanks",
    "thank you",
    "辛苦了",
    "再见",
    "拜拜",
    "bye",
    "晚安",
    "早安",
    "下午好",
    "早上好",
)

#: 提问特征 —— 出现任一即视为业务问题，不再当闲聊
_QUESTION_HINTS = (
    "?",
    "？",
    "吗",
    "呢",
    "怎么",
    "如何",
    "什么",
    "哪些",
    "哪个",
    "为什么",
    "多少",
    "几",
    "何时",
    "流程",
    "制度",
    "标准",
    "规定",
)

#: 超过这个长度基本不可能还是纯寒暄
_MAX_CHITCHAT_LEN = 10


def rule_route(question: str) -> bool:
    """返回 True = 需要检索（业务问题），False = 闲聊可直答。

    判定顺序刻意保守：任何提问特征、数字、长度超限都直接判检索；
    只有「短、无疑问特征、命中闲聊词表」才判闲聊。
    """
    q = question.strip()
    low = q.lower()

    if not q or len(q) > _MAX_CHITCHAT_LEN:
        return True
    if any(hint in q for hint in _QUESTION_HINTS):
        return True
    if any(ch.isdigit() for ch in q):  # 编号/数字大概率是业务问题
        return True
    if any(hint in low for hint in _CHITCHAT_HINTS):
        return False
    return True  # 不确定 → 检索
