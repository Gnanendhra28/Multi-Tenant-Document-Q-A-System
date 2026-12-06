from evaluation.run import metrics


def test_metrics():
    assert metrics(["wrong", "right"], {"right", "missing"}, 3) == {
        "recall": .5, "precision": 1/3, "mrr": .5, "hit_rate": 1.0}
    assert all(v == 0 for v in metrics([], {"missing"}, 2).values())
