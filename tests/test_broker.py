# tests/test_broker.py
import asyncio

from app.modules.search.broker import Broker, NodeResult
from app.modules.search.dsl import SearchRequest


def _item(node, asset, seg_key="asset", score=0.8):
    return {"node_id": node, "asset_id": asset, "media_type": "image",
            "rrf_score": score,
            "sources": [{"channel": "visual", "rank": 1, "score": score}],
            "segment": {"segment_key": seg_key}}


class FakeClient:
    def __init__(self, node_id, items=None, fail=False, latency=0.0):
        self.node_id, self.items, self.fail, self.latency = node_id, items or [], fail, latency

    async def run(self, req):
        if self.latency:
            await asyncio.sleep(self.latency)
        if self.fail:
            raise RuntimeError(f"node {self.node_id} failed")
        return NodeResult(node_id=self.node_id,
                          channels=[{"channel": "visual", "hits": len(self.items),
                                     "elapsed_ms": self.latency * 1000, "error": None}],
                          items=self.items, browse=False, filter_sql="",
                          elapsed_ms=self.latency * 1000)


async def _collect(agen):
    return [(n, d) async for n, d in agen]


def test_single_node_passthrough():
    broker = Broker([FakeClient("n1", [_item("n1", "A", score=0.9), _item("n1", "B", score=0.7)])])
    events = asyncio.run(_collect(broker.run_stream(SearchRequest(semantic_text="x"))))
    partial = next(d for n, d in events if n == "partial")
    done = next(d for n, d in events if n == "done")
    assert partial["node_id"] == "n1" and len(partial["items"]) == 2
    assert [it["asset_id"] for it in done["items"]] == ["A", "B"]


def test_two_nodes_same_asset_not_merged():
    broker = Broker([FakeClient("n1", [_item("n1", "X", score=0.9)]),
                     FakeClient("n2", [_item("n2", "X", score=0.8)])])
    events = asyncio.run(_collect(broker.run_stream(SearchRequest(semantic_text="x"))))
    done = next(d for n, d in events if n == "done")
    assert [(it["node_id"], it["asset_id"]) for it in done["items"]] == [("n1", "X"), ("n2", "X")]


def test_partial_failure_isolates():
    broker = Broker([FakeClient("n1", [_item("n1", "A")]), FakeClient("n2", fail=True)])
    events = asyncio.run(_collect(broker.run_stream(SearchRequest(semantic_text="x"))))
    names = [n for n, _ in events]
    assert "partial" in names and "error" in names and "done" in names
    done = next(d for n, d in events if n == "done")
    assert [it["asset_id"] for it in done["items"]] == ["A"]
    err = next(d for n, d in events if n == "error")
    assert err["node_id"] == "n2" and "failed" in err["detail"]


def test_per_asset_limit_cross_nodes():
    broker = Broker([FakeClient("n1", [_item("n1", "X", "s1", 0.9), _item("n1", "X", "s2", 0.7)]),
                     FakeClient("n2", [_item("n2", "X", "s1", 0.8)])])
    events = asyncio.run(_collect(broker.run_stream(
        SearchRequest(semantic_text="x", per_asset_limit=1))))
    done = next(d for n, d in events if n == "done")
    assert [(it["node_id"], it["asset_id"], it["segment"]["segment_key"])
            for it in done["items"]] == [("n1", "X", "s1"), ("n2", "X", "s1")]