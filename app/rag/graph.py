"""RAG 编排核心：Agentic 检索问答链路。

    路由 → [闲聊直答 | 改写 → 混合召回 → RRF → Rerank → 父块去重 →（反思修正环）→ 生成]

编排层是手动 async 生成器（`_pipeline`），不再是 LangGraph StateGraph ——
路由分支 + 反思回边加入后，手动编排的事件语义比图注册更清晰；
`run()`（非流式）与 `run_stream()`（SSE）共用同一份编排，仅事件消费方式不同。

各节点职责严格分离，这是"召回段"和"精度段"的边界所在：

- 路由：闲聊直答（零检索成本），业务问题走检索
- 改写 / 召回 / 融合：负责**宽召回**，允许多余
- Rerank：负责**排精度**，把噪音砍掉
- 父块去重：多个子块命中同一父块时只保留一次，避免上下文重复占位
- 反思修正环：compose 后用结构信号判定证据是否充分，不足时换查询词
  重试一轮（生成前触发 —— 流式下已吐的 delta 无法撤回，不能事后修）
- 生成：只喂去重后的父块，答案带 [n] 引用

失败降级策略：改写失败 → 用原问题；单路召回失败 → 另一路顶上；
两轮检索都无结果 → 不调 LLM，直接返回"未检索到相关资料"（省成本 + 防幻觉）。
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from typing import Any, TypedDict

from app.config import settings
from app.core.llm import get_llm_service
from app.core.reranker import get_rerank_service
from app.core.timing import elapsed_ms
from app.indexing.hybrid import HybridRetriever, rrf_merge
from app.rag.prompts import (
    REFINE_SYSTEM_PROMPT,
    build_answer_messages,
    build_chitchat_messages,
    render_context,
)
from app.retrieval.rewrite import _keyword_variant, route_queries

logger = logging.getLogger(__name__)

#: 最终喂给 LLM 的父块数量上限
MAX_CONTEXT_PARENTS = 6

#: 检索节点 → 界面上的轨道站点
_NODE_STAGE = {
    "rewrite": "rewrite",
    "retrieve": "retrieve",
    "rerank": "rerank",
    "compose": "compose",
}

#: 拒答文案 —— 与 generate 节点的空块分支保持一致
_REFUSAL_TEXT = (
    "未在知识库中检索到与该问题相关的资料。"
    "建议：换用更具体的关键词，或确认相关文档是否已同步。"
)


class GraphState(TypedDict, total=False):
    question: str
    history: list[dict[str, str]]
    acl_ids: list[str]
    doc_ids: list[str] | None

    # Agentic 路由 / 反思
    needs_retrieval: bool
    routed_by: str  # rule | llm | disabled
    rounds: int
    refine_queries: list[str]
    reflection: dict[str, Any]

    queries: list[str]
    candidates: list[dict[str, Any]]
    reranked: list[dict[str, Any]]
    context_blocks: list[dict[str, Any]]
    context_text: str
    answer: str
    citations: list[dict[str, Any]]
    timings: dict[str, float]

    # 检索轨迹计数：每站真实召回多少，用于把过程暴露给界面
    bm25_hits: int
    dense_hits: int
    merged: int
    reranked_count: int
    context_count: int


def _build_citations(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把上下文块转成前端可用的引用条目。"""
    return [
        {
            "index": i,
            "chunk_id": b.get("chunk_id", ""),
            "doc_id": b.get("doc_id", ""),
            "filename": b.get("filename", ""),
            "heading_text": b.get("heading_text", ""),
            "page": b.get("page"),
            "snippet": (b.get("text") or "")[:200],
        }
        for i, b in enumerate(blocks, start=1)
    ]


def _build_trace(state: dict[str, Any]) -> dict[str, Any]:
    """检索链路的真实计数与耗时。

    这一层存在的意义：界面要能回答「答案为什么可信」——
    两路各召回了多少、融合后剩多少、精排留下多少、最终喂给模型几块，
    全部来自真实执行，而不是估算。
    """
    return {
        "queries": list(state.get("queries", [])),
        "bm25_hits": state.get("bm25_hits", 0),
        "dense_hits": state.get("dense_hits", 0),
        "merged": state.get("merged", 0),
        "reranked": state.get("reranked_count", 0),
        "context_blocks": state.get("context_count", 0),
        "timings": dict(state.get("timings", {})),
        # Agentic 决策轨迹：路由去向、检索轮数、反思修正环快照
        "routed": "direct" if not state.get("needs_retrieval", True) else "retrieval",
        "rounds": state.get("rounds", 1),
        "reflection": dict(state.get("reflection") or {}),
    }


class RAGGraph:
    def __init__(self, retriever: HybridRetriever | None = None) -> None:
        self.retriever = retriever or HybridRetriever()
        self.reranker = get_rerank_service()
        self.llm = get_llm_service()

    # ---------------- 编排 ----------------

    async def run(
        self,
        question: str,
        *,
        acl_ids: list[str],
        history: list[dict[str, str]] | None = None,
        doc_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """非流式：消费同一份 `_pipeline` 事件流，还原成完整结果。"""
        initial: dict[str, Any] = {
            "question": question,
            "history": history or [],
            "acl_ids": acl_ids,
            "doc_ids": doc_ids,
            "timings": {},
        }
        answer_parts: list[str] = []
        citations: list[dict[str, Any]] = []
        trace: dict[str, Any] = {}
        async for event in self._pipeline(initial):
            if event["type"] == "delta":
                answer_parts.append(event["text"])
            elif event["type"] == "citations":
                citations = event["citations"]
            elif event["type"] == "done":
                trace = event["trace"]
        return {
            "answer": "".join(answer_parts),
            "citations": citations,
            "retrieval": trace,
            "timings": dict(trace.get("timings", {})),
        }

    async def run_stream(
        self,
        question: str,
        *,
        acl_ids: list[str],
        history: list[dict[str, str]] | None = None,
        doc_ids: list[str] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """流式执行，产出事件字典。

        事件类型（与旧协议完全兼容，前端零改动）：
          ``{"type": "trace",     "stage": ..., "trace": {...}}``  每个节点跑完就报一次
          ``{"type": "delta",     "text": "..."}``                 答案增量
          ``{"type": "citations", "citations": [...]}``            引用来源
          ``{"type": "done",      "trace": {...}}``                完成与最终耗时

        trace 里新增 routed / rounds / reflection 三个 Agentic 字段（带默认值）。
        """
        initial: dict[str, Any] = {
            "question": question,
            "history": history or [],
            "acl_ids": acl_ids,
            "doc_ids": doc_ids,
            "timings": {},
        }
        async for event in self._pipeline(initial):
            yield event

    async def _pipeline(
        self, initial: dict[str, Any]
    ) -> AsyncIterator[dict[str, Any]]:
        """编排核心。路由 → 闲聊直答 / 检索循环（含反思修正环）→ 生成。"""
        state: dict[str, Any] = dict(initial)
        question = state["question"]

        # ---- 路由（合并进 rewrite 的那次 LLM 调用，零额外成本）----
        t0 = time.perf_counter()
        routing = await route_queries(question, state.get("history"))
        timings = state.setdefault("timings", {})
        timings["rewrite"] = elapsed_ms(t0)
        state["needs_retrieval"] = routing.needs_retrieval
        state["queries"] = routing.queries or [question]
        state["routed_by"] = routing.routed_by
        state["rounds"] = 1
        state["reflection"] = {}
        yield {"type": "trace", "stage": "rewrite", "trace": _build_trace(state)}

        if not routing.needs_retrieval:
            # ---- 闲聊直答：跳过检索，零引用 ----
            history = (state.get("history") or [])[-settings.llm_history_turns * 2 :]
            messages = build_chitchat_messages(question, history)
            answer_parts: list[str] = []
            t_gen = time.perf_counter()
            async for delta in self.llm.chat_stream(messages):
                answer_parts.append(delta)
                yield {"type": "delta", "text": delta}
            timings["generate"] = elapsed_ms(t_gen)
            state["answer"] = "".join(answer_parts)
            state["citations"] = []
            yield {"type": "citations", "citations": []}
            yield {"type": "done", "trace": _build_trace(state)}
            return

        # ---- 检索循环（含反思修正环）----
        max_rounds = (
            settings.agent_max_retrieval_rounds
            if settings.agent_reflection_enabled
            else 1
        )
        for round_idx in range(max_rounds):
            if round_idx > 0:
                # 修正轮：原问题保底（retrieve 节点对首条查询加权）+ 修正查询
                state["queries"] = [question] + list(state.get("refine_queries") or [])
            update = await self._node_retrieve(state)
            state.update(update)
            yield {"type": "trace", "stage": "retrieve", "trace": _build_trace(state)}

            update = await self._node_rerank(state)
            state.update(update)
            yield {"type": "trace", "stage": "rerank", "trace": _build_trace(state)}

            update = await self._node_compose(state)
            state.update(update)
            yield {"type": "trace", "stage": "compose", "trace": _build_trace(state)}

            # ---- 证据信号评估（结构启发式，零 LLM 成本）----
            blocks = state.get("context_blocks") or []
            best_score = max(
                (b.get("rerank_score") or 0.0 for b in blocks), default=0.0
            )
            if blocks and best_score >= settings.agent_reflect_score_floor:
                break  # 证据充分
            if round_idx + 1 >= max_rounds:
                break  # 轮次用尽：有块就弱证据硬答（grounding 兜底），无块走拒答

            refine = await self._refine_queries(state, blocks, best_score)
            if not refine:
                break  # 修正查询生成失败 → 用现有结果（拒答或弱证据硬答）
            state["refine_queries"] = refine
            state["rounds"] = round_idx + 2
            state["reflection"] = {
                "triggered": True,
                "reason": "empty_context" if not blocks else "low_score",
                "best_score": round(best_score, 3),
                "refine_queries": refine,
            }
            logger.info(
                "反思修正环触发: best=%.3f blocks=%d → 修正查询 %s",
                best_score,
                len(blocks),
                refine,
            )

        blocks = state.get("context_blocks") or []
        if not blocks:
            # 两轮检索都无结果 → 不调 LLM。既省成本，也避免模型凭题面瞎编
            yield {"type": "delta", "text": _REFUSAL_TEXT}
            yield {"type": "citations", "citations": []}
            yield {"type": "done", "trace": _build_trace(state)}
            return

        # ---- 生成 ----
        history = (state.get("history") or [])[-settings.llm_history_turns * 2 :]
        messages = build_answer_messages(question, state["context_text"], history)
        answer_parts = []
        t_gen = time.perf_counter()
        async for delta in self.llm.chat_stream(messages, blocks=blocks):
            answer_parts.append(delta)
            yield {"type": "delta", "text": delta}
        timings["generate"] = elapsed_ms(t_gen)
        state["answer"] = "".join(answer_parts)
        state["citations"] = _build_citations(blocks)

        yield {"type": "citations", "citations": state["citations"]}
        yield {"type": "done", "trace": _build_trace(state)}

    async def _refine_queries(
        self, state: dict[str, Any], blocks: list[dict[str, Any]], best_score: float
    ) -> list[str]:
        """反思修正环：生成 1-3 条与首轮差异明显的修正查询。

        extractive 模式没有生成模型 → 退化为确定性关键词变体（零付费）。
        """
        question = state["question"]
        if settings.llm_provider == "extractive":
            variant = _keyword_variant(question)
            return [variant] if variant and variant != question else []

        reason = (
            "第一轮检索没有命中任何相关资料"
            if not blocks
            else f"最高相关分仅 {best_score:.2f}，证据偏弱"
        )
        used = list(state.get("queries") or [])
        user = (
            f"原问题：{question}\n"
            f"已用查询：{'、'.join(used) or '（仅原问题）'}\n"
            f"失败信号：{reason}"
        )
        try:
            payload = await self.llm.chat_json(
                [
                    {"role": "system", "content": REFINE_SYSTEM_PROMPT},
                    {"role": "user", "content": user},
                ],
                schema_hint='{"queries": ["修正查询1", "修正查询2"]}',
            )
            refine = [
                q.strip() for q in payload.get("queries", []) if isinstance(q, str) and q.strip()
            ]
            return refine[:3]
        except Exception as exc:  # noqa: BLE001
            logger.warning("修正查询生成失败: %s", exc)
            return []

    # ---------------- 节点 ----------------

    async def _node_retrieve(self, state: dict[str, Any]) -> dict[str, Any]:
        import asyncio

        t0 = time.perf_counter()
        queries = state.get("queries") or [state["question"]]

        async def _search_one(q: str) -> tuple[list[dict[str, Any]], dict[str, int]]:
            """单条查询的召回 + 该次查询的两路通道命中数。"""
            stats: dict[str, int] = {}
            hits = await self.retriever.search(
                q,
                acl_ids=state["acl_ids"],
                doc_ids=state.get("doc_ids"),
                channel_stats=stats,
            )
            return hits, stats

        results = await asyncio.gather(
            *[_search_one(q) for q in queries],
            return_exceptions=True,
        )

        # 每条改写查询内部已经做过一次 RRF；这里对多路查询的结果再融合一次
        # 原问题权重加倍：改写查询是「放大器」也可能是「噪音源」，
        # 用户真实问句的命中在融合里必须有稳定话语权 —— 它的 hits
        # 放两份参与 RRF，等价于 weight=2
        ranked_lists: list[list[dict[str, Any]]] = []
        bm25_total = 0
        dense_total = 0
        for i, r in enumerate(results):
            if isinstance(r, BaseException):
                logger.warning("查询召回失败: %s", r)
                continue
            hits, stats = r
            ranked_lists.append(hits)
            if i == 0:
                ranked_lists.append(hits)
            bm25_total += stats.get("bm25", 0)
            dense_total += stats.get("dense", 0)

        candidates = rrf_merge(
            ranked_lists,
            source_names=[f"q{i}" for i in range(len(ranked_lists))],
            k=settings.rrf_k,
            top_n=settings.retrieve_top_k,
        )
        timings = dict(state.get("timings", {}))
        timings["retrieve"] = elapsed_ms(t0)
        logger.info(
            "召回完成: %d 条查询 → bm25 %d / dense %d → 候选 %d",
            len(queries),
            bm25_total,
            dense_total,
            len(candidates),
        )
        return {
            "candidates": candidates,
            "timings": timings,
            "bm25_hits": bm25_total,
            "dense_hits": dense_total,
            "merged": len(candidates),
        }

    async def _node_rerank(self, state: GraphState) -> dict[str, Any]:
        t0 = time.perf_counter()
        candidates = state.get("candidates") or []
        if not candidates:
            return {
                "reranked": [],
                "timings": state.get("timings", {}),
                "reranked_count": 0,
            }

        # 粗筛：RRF 融合分前段已含绝大多数真命中，只把池内前 N 条送精排。
        # cross-encoder 在 CPU 上约 0.12s/条，50 条全量送要 6s —— 是全链路最慢一步
        pool = candidates[: settings.rerank_pool_size]
        if len(pool) < len(candidates):
            logger.info("精排池粗筛: %d → %d", len(candidates), len(pool))

        # 构造给 reranker 的文本：标题路径 + 正文，让精排能利用标题信号
        documents: list[str] = []
        for item in pool:
            payload = item.get("payload") or {}
            heading = payload.get("heading_text") or ""
            text = payload.get("text") or ""
            documents.append(f"{heading}\n{text}".strip() if heading else text)

        ranked = await self.reranker.rerank(
            state["question"], documents, top_n=settings.rerank_top_k
        )

        reranked: list[dict[str, Any]] = []
        for idx, score in ranked:
            item = pool[idx]
            reranked.append({**item, "rerank_score": score})

        timings = dict(state.get("timings", {}))
        timings["rerank"] = elapsed_ms(t0)
        logger.info("Rerank 完成: %d → %d", len(pool), len(reranked))
        return {"reranked": reranked, "timings": timings, "reranked_count": len(reranked)}

    async def _node_compose(self, state: GraphState) -> dict[str, Any]:
        """把子块映射回父块并去重 —— 多个子块命中同一章节时只保留一次。

        同时做两件控制幻觉的事：
        1. 丢掉精排分数低于阈值的块 —— 低相关块会诱导模型从无关条款里编答案
        2. 截断超长父块 —— 稀释关键信息还烧 token
        """
        reranked = state.get("reranked") or []
        seen_parents: set[str] = set()
        blocks: list[dict[str, Any]] = []
        dropped_low = 0

        # 相对阈值：分数分布随查询漂移，绝对阈值会把正确块误杀 ——
        # 「低于最佳分 keep_ratio」的块才是真噪音（负分块自然落网）
        scores = [item.get("rerank_score") or 0.0 for item in reranked]
        best_score = max(scores) if scores else 0.0
        cutoff = best_score * settings.rerank_keep_ratio

        for item in reranked:
            score = item.get("rerank_score") or 0.0
            # 三态离题闸门（信号分工来自评估集实测）：
            #  - cross-encoder 绝对分「过度自信」，离题也常给 0.15~0.38，
            #    单独不可信；但精排高分 ≥ rescue 线可单独证相关（纯编号/
            #    专有名词查询余弦可能很低，靠它救援）
            #  - 向量余弦分离干净（正例最低 0.500 / 负例最高 0.459），
            #    是离题判定的主力信号
            #  - 两个信号都不够强 → 离题，丢弃（宁可不答，不可编造）
            dense_score = (item.get("channel_scores") or {}).get("dense")
            on_topic = score >= settings.rerank_rescue_score or (
                dense_score is not None and dense_score >= settings.context_vector_floor
            )
            if not on_topic or score < cutoff:
                dropped_low += 1
                continue
            payload = item.get("payload") or {}
            parent_id = payload.get("parent_id") or payload.get("chunk_id")
            if parent_id in seen_parents:
                continue
            seen_parents.add(parent_id)
            text = payload.get("parent_text") or payload.get("text") or ""
            blocks.append(
                {
                    "text": text[: settings.context_block_max_chars],
                    "filename": payload.get("filename", ""),
                    "heading_text": payload.get("heading_text", ""),
                    "page": payload.get("page"),
                    "doc_id": payload.get("doc_id", ""),
                    "chunk_id": payload.get("chunk_id", ""),
                    "parent_id": parent_id,
                    "rrf_score": item.get("rrf_score", 0.0),
                    "rerank_score": score,
                }
            )
            if len(blocks) >= MAX_CONTEXT_PARENTS:
                break

        if dropped_low:
            logger.info(
                "精排低分过滤: 丢弃 %d 块（cutoff %.3f，最佳 %.3f）",
                dropped_low,
                cutoff,
                best_score,
            )

        context_text = render_context(blocks)
        return {
            "context_blocks": blocks,
            "context_text": context_text,
            "context_count": len(blocks),
        }


#: 全局单例
_rag_graph: RAGGraph | None = None


def get_rag_graph() -> RAGGraph:
    global _rag_graph
    if _rag_graph is None:
        _rag_graph = RAGGraph()
    return _rag_graph
