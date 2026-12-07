"""Agentic RAG 测试：闲聊路由 / 反思修正环 / 修正环上限 / SSE 兼容。

注入方式：不依赖真实 LLM / 索引 —— monkeypatch `get_llm_service` /
`get_rerank_service` 为脚本化 Fake（按调用序返回、记录调用次数），
retriever 用 stub（payload 带 channel_scores.dense，供三态闸门判定）。
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.rag.graph import RAGGraph, get_rag_graph


# ---------------------------------------------------------------------------
# 脚本化 Fake：按脚本顺序返回，记录调用轨迹
# ---------------------------------------------------------------------------


class FakeLLM:
    """chat_json / chat / chat_stream 全部脚本化。"""

    def __init__(self, json_returns: list[Any], stream_texts: list[str]):
        self.json_returns = list(json_returns)
        self.stream_texts = list(stream_texts)
        self.calls: list[str] = []

    async def chat_json(self, messages, *, schema_hint: str = "", **kw) -> dict:
        self.calls.append("chat_json")
        ret = self.json_returns.pop(0) if self.json_returns else {}
        return ret if isinstance(ret, dict) else {}

    async def chat(self, messages, *, temperature=None, max_tokens=None, **kw) -> str:
        self.calls.append("chat")
        return ""

    async def chat_stream(self, messages, *, blocks=None, **kw):
        self.calls.append("chat_stream")
        text = self.stream_texts.pop(0) if self.stream_texts else "好的。"
        for ch in text:
            yield ch


class FakeReranker:
    """按候选顺序给固定分数。"""

    def __init__(self, scores: list[float]):
        self.scores = scores

    async def rerank(self, query: str, documents: list[str], *, top_n: int | None = None):
        n = min(len(documents), top_n or len(documents), len(self.scores))
        return list(enumerate(self.scores[:n]))


class FakeRetriever:
    """前 `empty_calls` 次检索返回空（模拟首轮无命中），之后返回固定命中。"""

    def __init__(self, dense: float = 0.55, empty_calls: int = 0):
        self.dense = dense
        self.empty_calls = empty_calls
        self.search_calls = 0

    async def search(self, query: str, *, acl_ids, doc_ids=None, channel_stats=None):
        self.search_calls += 1
        empty = self.search_calls <= self.empty_calls
        if channel_stats is not None:
            channel_stats["bm25"] = 0
            channel_stats["dense"] = 0 if empty else 1
        if empty:
            return []
        return [
            {
                "chunk_id": "c1",
                "rrf_score": 0.016,
                "sources": ["dense"],
                "channel_scores": {"dense": self.dense},
                "payload": {
                    "chunk_id": "c1",
                    "parent_id": "p1",
                    "text": "差旅报销上限为 5000 元。",
                    "parent_text": "差旅报销上限为 5000 元。",
                    "filename": "差旅费报销管理制度.txt",
                    "heading_text": "报销标准",
                    "acl_ids": acl_ids,
                },
            }
        ]


def _make_graph(monkeypatch, llm: FakeLLM, retriever: FakeRetriever, scores: list[float]) -> RAGGraph:
    """patch 工厂函数再构造 —— 避免真实单例加载 ONNX / LLM 客户端。

    rewrite.py 把 get_llm_service 导入到了自己的命名空间，两个引用点都要 patch，
    否则路由测试会打真实 LLM（烧配额 + 断言不稳）。
    """
    monkeypatch.setattr("app.rag.graph.get_llm_service", lambda: llm)
    monkeypatch.setattr("app.retrieval.rewrite.get_llm_service", lambda: llm)
    monkeypatch.setattr("app.rag.graph.get_rerank_service", lambda: FakeReranker(scores))
    return RAGGraph(retriever=retriever)


async def _collect(agen):
    events = []
    async for ev in agen:
        events.append(ev)
    return events


ACL = ["public"]


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------


async def test_chitchat_routes_direct(monkeypatch):
    """闲聊「你好」→ 规则路由直答：0 次检索、LLM 仅 1 次 chat_stream、citations=[]。"""
    llm = FakeLLM(json_returns=[], stream_texts=["你好！有什么可以帮你？"])
    retriever = FakeRetriever()
    g = _make_graph(monkeypatch, llm, retriever, scores=[0.9])
    events = await _collect(g.run_stream("你好", acl_ids=ACL))

    assert retriever.search_calls == 0  # 没走检索
    assert llm.calls == ["chat_stream"]  # 只有直答生成
    deltas = [e for e in events if e["type"] == "delta"]
    assert "".join(d["text"] for d in deltas) == "你好！有什么可以帮你？"
    trace = next(e for e in events if e["type"] == "done")["trace"]
    assert trace["routed"] == "direct"
    assert trace["rounds"] == 1
    # 事件序列：trace(rewrite) → delta* → citations → done
    assert events[0]["type"] == "trace" and events[0]["stage"] == "rewrite"
    assert events[-2]["type"] == "citations" and events[-1]["type"] == "done"


async def test_rule_route_business_question(monkeypatch):
    """规则路由放行业务问题 → 走检索，routed=retrieval，rounds=1。"""
    llm = FakeLLM(
        json_returns=[{"needs_retrieval": True, "queries": ["差旅 报销 标准"]}],
        stream_texts=["单次差旅报销上限为 5000 元 [1]。"],
    )
    retriever = FakeRetriever(dense=0.55)
    g = _make_graph(monkeypatch, llm, retriever, scores=[0.72])
    events = await _collect(g.run_stream("差旅报销的住宿标准是怎么规定的", acl_ids=ACL))

    # 每条查询一次检索：原问题 + multi-query = 2 次（hist/hyde 为空被丢弃）
    assert retriever.search_calls == 2
    trace = next(e for e in events if e["type"] == "done")["trace"]
    assert trace["routed"] == "retrieval"
    assert trace["rounds"] == 1
    assert trace["reflection"] == {}
    cits = next(e for e in events if e["type"] == "citations")["citations"]
    assert len(cits) == 1 and cits[0]["filename"] == "差旅费报销管理制度.txt"


async def test_reflection_triggers_second_round(monkeypatch):
    """首轮空 → 反思触发（chat_json 修正查询）→ 第二轮命中 → rounds=2。"""
    llm = FakeLLM(
        json_returns=[
            {"needs_retrieval": True, "queries": ["口语化首轮查询"]},
            {"queries": ["差旅 报销 上限"]},  # 修正查询
        ],
        stream_texts=["单次差旅报销上限为 5000 元 [1]。"],
    )
    retriever = FakeRetriever(empty_calls=2)  # 首轮两条查询全空 → 触发反思
    g = _make_graph(monkeypatch, llm, retriever, scores=[0.66])
    events = await _collect(g.run_stream("出差住宿能报多少钱", acl_ids=ACL))

    assert retriever.search_calls == 4  # 两轮 × 每轮 2 条查询（原问题 + 修正/改写）
    trace = next(e for e in events if e["type"] == "done")["trace"]
    assert trace["rounds"] == 2
    assert trace["reflection"]["triggered"] is True
    assert trace["reflection"]["reason"] == "empty_context"
    assert trace["reflection"]["refine_queries"] == ["差旅 报销 上限"]
    cits = next(e for e in events if e["type"] == "citations")["citations"]
    assert len(cits) == 1  # 第二轮命中


@pytest.mark.asyncio
async def test_reflection_disabled_keeps_single_round(monkeypatch):
    """反思关闭 → 低分也单轮（旧行为）。"""
    from app.config import settings

    monkeypatch.setattr(settings, "agent_reflection_enabled", False)
    llm = FakeLLM(
        json_returns=[{"needs_retrieval": True, "queries": ["q"]}],
        stream_texts=["弱证据回答 [1]。"],
    )
    retriever = FakeRetriever(dense=0.55)
    g = _make_graph(monkeypatch, llm, retriever, scores=[0.20])  # 低于 reflect floor
    events = await _collect(g.run_stream("弱相关问题", acl_ids=ACL))

    assert retriever.search_calls == 2  # 单轮 × 2 条查询
    trace = next(e for e in events if e["type"] == "done")["trace"]
    assert trace["rounds"] == 1 and trace["reflection"] == {}


async def test_reflection_cap_stops_after_max_rounds(monkeypatch):
    """两轮都空 → 拒答文案，LLM 调用 = 路由 + 修正查询，无生成。"""
    llm = FakeLLM(
        json_returns=[
            {"needs_retrieval": True, "queries": ["q1"]},
            {"queries": ["修正1"]},
        ],
        stream_texts=[],
    )
    retriever = FakeRetriever(empty_calls=999)  # 永远为空 → 触发上限
    # 让第二轮也返回空（保留调用记录）
    _orig_search = retriever.search

    async def always_empty(query, *, acl_ids, doc_ids=None, channel_stats=None):
        retriever.search_calls += 1
        if channel_stats is not None:
            channel_stats["bm25"] = 0
            channel_stats["dense"] = 0
        return []

    retriever.search = always_empty  # type: ignore[method-assign]
    g = _make_graph(monkeypatch, llm, retriever, scores=[])
    events = await _collect(g.run_stream("知识库里根本没有的问题", acl_ids=ACL))

    assert retriever.search_calls == 4  # 两轮 × 每轮 2 条查询
    deltas = [e for e in events if e["type"] == "delta"]
    assert deltas and "未在知识库中检索到" in deltas[0]["text"]
    assert llm.calls.count("chat_stream") == 0  # 没有生成
    trace = next(e for e in events if e["type"] == "done")["trace"]
    assert trace["rounds"] == 2


async def test_non_stream_run_matches_stream(monkeypatch):
    """run() 与 run_stream() 共用编排：答案与引用一致。"""
    llm = FakeLLM(
        json_returns=[{"needs_retrieval": True, "queries": ["差旅 报销"]}],
        stream_texts=["单次差旅报销上限为 5000 元 [1]。"],
    )
    retriever = FakeRetriever()
    g = _make_graph(monkeypatch, llm, retriever, scores=[0.72])

    result = await g.run("差旅报销上限多少", acl_ids=ACL)
    assert "5000" in result["answer"]
    assert result["citations"][0]["filename"] == "差旅费报销管理制度.txt"
    assert result["retrieval"]["routed"] == "retrieval"
    assert result["retrieval"]["context_blocks"] == 1
