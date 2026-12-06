from evaluation.run import metrics
from evaluation.three_company_eval import run_three_company_evaluation


def test_metrics():
    assert metrics(["wrong", "right"], {"right", "missing"}, 3) == {
        "recall": .5, "precision": 1/3, "mrr": .5, "hit_rate": 1.0}
    assert all(v == 0 for v in metrics([], {"missing"}, 2).values())


def test_three_company_eval_runs_without_external_demo_pack(monkeypatch, tmp_path):
    monkeypatch.setenv("QA_DEMO_PACK_ROOT", str(tmp_path / "nonexistent-pack"))
    report = run_three_company_evaluation()
    assert report["ingestion"]["submitted"] == 9
    assert report["ingestion"]["indexed_documents"] == 9
    assert report["after"]["retrieval"]["recall_at_5"] == 1.0
    assert report["after"]["answer_quality"]["grounded_answer_accuracy"] >= 0.9
