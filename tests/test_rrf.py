"""融合函数（`ekbs.retrieval.rrf`）的契约。"""

from __future__ import annotations

from ekbs.retrieval.rrf import rrf_fuse


def test_rrf_two_lane_merge() -> None:
    """两路都靠前的块胜出；只在单路且靠后的块垫底。"""
    fused = rrf_fuse([[1, 2, 3], [2, 1, 4]], k=60)
    order = [chunk_id for chunk_id, _ in fused]
    assert order[:2] == [1, 2], order
    assert order[-1] == 4, order


def test_rrf_skips_empty_lane() -> None:
    fused = rrf_fuse([[], ["a", "b"]], k=60)
    assert [item for item, _ in fused] == ["a", "b"]
