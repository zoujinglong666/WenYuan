"""Query 改写与扩展。

三条互补的改写路径
------------------
1. **Multi-Query**：生成 2-4 个不同措辞的独立查询，扩大召回面
2. **HyDE**：先生成一段"假设答案"，用它的表达方式去逼近目标文档
   （文档写"差旅住宿标准"，用户问"出差住酒店能报多少"，HyDE 能拉近这个鸿沟）
3. **历史改写**：多轮对话中把"它""这个制度"补全成独立可检索的问题

这些查询会分别走一遍混合检索，最后再做一次 RRF 融合 ——
本质上是把"召回"这一步做得更宽，精度交给后面的 rerank 负责。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from app.config import settings
from app.core.llm import get_llm_service
from app.rag.prompts import (
    HISTORY_REWRITE_PROMPT,
    HYDE_SYSTEM_PROMPT,
    REWRITE_SYSTEM_PROMPT,
)
from app.rag.routing import rule_route

logger = logging.getLogger(__name__)

#: 中文疑问词 —— 去掉它们，剩下的是查询里的实词
_INTERROGATIVES = (
    "请问",
    "请",
    "怎么样",
    "怎么",
    "如何",
    "多少",
    "什么",
    "哪些",
    "哪个",
    "为什么",
    "为何",
    "是否",
    "能否",
    "可以",
    "需要",
    "要求",
    "规定",
    "标准",
    "吗",
    "呢",
    "的",
    "了",
    "是",
    "有",
    "在",
    "和",
    "与",
)


def _keyword_variant(question: str) -> str:
    """去掉疑问词后的实词串 —— 确定性查询扩展，不需要模型。

    这不是 LLM 改写，是**关键词化**：把"差旅报销的住宿标准是怎么规定的"
    变成"差旅 报销 住宿 规定"。
    对关键词通道（BM25）反而更友好 —— 疑问词在 BM25 里是纯噪音，
    它们稀释了 idf。
    """
    text = question
    for word in _INTERROGATIVES:
        text = text.replace(word, " ")
    parts = [p for p in text.replace("，", " ").replace(",", " ").split() if p]
    return " ".join(parts) if parts else question


@dataclass
class RoutingResult:
    """Agentic 路由结果：是否需要检索 + 检索查询 + 由谁判定。"""

    needs_retrieval: bool
    queries: list[str] = field(default_factory=list)
    routed_by: str = "rule"  # rule | llm | disabled


async def route_queries(
    question: str, history: list[dict[str, str]] | None = None
) -> RoutingResult:
    """Agentic 路由 + 多路查询改写。

    路由判定合并进 multi-query 那一次 LLM 调用（零额外成本）；
    规则路由先行 —— 命中闲聊特征直接直答，连 LLM 都不调。
    失败时降级为原始问题，绝不让改写成为单点故障。
    """
    # 1) 规则路由先行：确定性拦下寒暄，零 LLM 成本
    if settings.agent_routing_enabled and not rule_route(question):
        logger.info("规则路由: 闲聊直答（%s）", question[:20])
        return RoutingResult(needs_retrieval=False, queries=[], routed_by="rule")

    if not settings.agent_routing_enabled:
        # 路由关闭 → 旧行为：全部走检索
        if settings.llm_provider == "extractive":
            return RoutingResult(True, await _extractive_queries(question), "disabled")
        if not settings.enable_query_rewrite:
            return RoutingResult(True, [question], "disabled")
        queries = await _llm_queries(question, history)
        return RoutingResult(True, queries, "disabled")

    # 2) 抽取式模式：没有生成模型，路由只能靠规则
    if settings.llm_provider == "extractive":
        queries = await _extractive_queries(question)
        return RoutingResult(True, queries, "rule")

    # 3) rewrite 关闭但有路由：multi 调用退化成纯路由判定（省 hyde/hist 调用）
    if not settings.enable_query_rewrite:
        needs, _ = await _route_and_multi(question)
        return RoutingResult(needs, [question], "llm" if not needs else "rule")

    # 4) 全开：路由判定与 HyDE / 历史改写三路并行（保持原时延 —— 串行会让
    #    正常问答多等一次 LLM 往返）；LLM 判定闲聊时并行结果直接丢弃，
    #    浪费只发生在「规则没拦住、LLM 才判闲聊」的歧义输入上，可接受
    routed, hyde, hist = await asyncio.gather(
        _route_and_multi(question), _hyde(question), _hist(question, history)
    )
    needs, multi = routed  # _route_and_multi 返回 (needs, queries) 元组
    if not needs:
        return RoutingResult(needs_retrieval=False, queries=[], routed_by="llm")

    # 按对召回的重要性排序：原问题 > 历史补全 > multi-query > HyDE，
    # 超出上限裁掉 —— 查询越多 RRF 真信号被摊薄越狠
    queries = [question]
    if hist.strip():
        queries.append(hist.strip())
    queries.extend(multi)
    if hyde.strip():
        queries.append(hyde.strip())
    return RoutingResult(True, queries[:5], "llm")


async def _route_and_multi(question: str) -> tuple[bool, list[str]]:
    """一次 LLM 调用同时完成路由判定 + multi-query 生成。"""
    llm = get_llm_service()
    try:
        payload = await llm.chat_json(
            [
                {"role": "system", "content": REWRITE_SYSTEM_PROMPT},
                {"role": "user", "content": f"用户输入：{question}"},
            ],
            schema_hint='{"needs_retrieval": true, "queries": ["查询1", "查询2"]}',
        )
        needs = payload.get("needs_retrieval")
        needs = True if needs is None else bool(needs)  # 缺省保守：宁多检不漏检
        queries = [
            q.strip() for q in payload.get("queries", []) if isinstance(q, str) and q.strip()
        ]
        return needs, queries
    except Exception as exc:  # noqa: BLE001
        logger.warning("Multi-Query 改写失败，使用原问题: %s", exc)
        return True, []


async def _hyde(question: str) -> str:
    try:
        return await get_llm_service().chat(
            [{"role": "system", "content": HYDE_SYSTEM_PROMPT.format(question=question)}],
            temperature=0.3,
            max_tokens=256,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("HyDE 生成失败: %s", exc)
        return ""


async def _hist(question: str, history: list[dict[str, str]] | None) -> str:
    if not history:
        return ""
    try:
        hist_text = "\n".join(
            f"{m.get('role', 'user')}: {m.get('content', '')}" for m in history[-6:]
        )
        return await get_llm_service().chat(
            [
                {
                    "role": "system",
                    "content": HISTORY_REWRITE_PROMPT.format(
                        history=hist_text, question=question
                    ),
                }
            ],
            temperature=0.0,
            max_tokens=128,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("历史改写失败: %s", exc)
        return ""


async def _extractive_queries(question: str) -> list[str]:
    """抽取式模式的确定性查询扩展（不调用生成模型）。"""
    queries = [question]
    variant = _keyword_variant(question)
    if variant and variant != question:
        queries.append(variant)
    return _dedupe(queries)


async def _llm_queries(question: str, history: list[dict[str, str]] | None) -> list[str]:
    """路由关闭时的旧行为：三路并行改写（不判路由）。"""
    _, multi = await _route_and_multi(question)
    hyde, hist = await asyncio.gather(_hyde(question), _hist(question, history))
    queries = [question]
    if hist.strip():
        queries.append(hist.strip())
    queries.extend(multi)
    if hyde.strip():
        queries.append(hyde.strip())
    return queries[:5]


def _dedupe(queries: list[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for q in queries:
        key = q.strip().lower()
        if key and key not in seen:
            seen.add(key)
            unique.append(q.strip())
    return unique
