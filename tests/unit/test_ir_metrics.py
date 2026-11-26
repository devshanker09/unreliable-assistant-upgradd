import math

import pytest

from eval.ir_metrics import mrr_at_k, ndcg_at_k, percentile, precision_at_k, recall_at_k


def test_recall_precision():
    r = ["a", "b", "c", "d"]
    assert recall_at_k(r, {"a", "d", "z"}, 4) == pytest.approx(2 / 3)
    assert recall_at_k(r, {"a", "d"}, 3) == 0.5
    assert precision_at_k(r, {"a", "c"}, 4) == 0.5 and precision_at_k([], {"a"}, 4) == 0.0
    assert recall_at_k(r, set(), 4) == 0.0


def test_mrr():
    assert mrr_at_k(["x", "a", "b"], {"a", "b"}, 4) == 0.5
    assert mrr_at_k(["x", "y"], {"a"}, 4) == 0.0
    assert mrr_at_k(["x", "y", "a"], {"a"}, 2) == 0.0  # outside the cut-off


def test_ndcg_hand_computed():
    # relevant at rank 1 and 3, 2 relevant docs: dcg = 1 + 1/log2(4) ; ideal = 1 + 1/log2(3)
    got = ndcg_at_k(["a", "x", "b"], {"a", "b"}, 4)
    assert got == pytest.approx((1 + 0.5) / (1 + 1 / math.log2(3)))
    assert ndcg_at_k(["a", "b"], {"a", "b"}, 4) == pytest.approx(1.0)
    assert ndcg_at_k(["x"], {"a"}, 4) == 0.0


def test_percentile_nearest_rank():
    v = list(range(1, 101))
    assert percentile(v, 95) == 95 and percentile(v, 50) == 50 and percentile([7], 95) == 7
    with pytest.raises(ValueError):
        percentile([], 50)
