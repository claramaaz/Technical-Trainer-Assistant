"""Tests for evaluation/run_eval.py (P7-17), written from SPEC 5.3 and brief section 8.

No database and no model: a fake index with two handbooks that BOTH have a figure "3-1"
(the trap of P7-25), and fixed question vectors. Run:   python -m pytest -q tests/test_run_eval.py
"""
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "evaluation"))
import run_eval  # noqa: E402
from fake_index import make_fake  # noqa: E402


def doc(handbook_id, number, page):
    return {"figure_number": number, "caption": f"Figure {number}.", "image_path": None, "passage": "",
            "printed_page": page, "handbook_id": handbook_id, "handbook": handbook_id}


@pytest.fixture
def index():
    # db id 0: HB-A 3-1, 1: HB-B 3-1, 2: HB-A 4-2
    return make_fake([doc("HB-A", "3-1", "3-3"), doc("HB-B", "3-1", "3-7"), doc("HB-A", "4-2", "4-5")],
                     np.array([[0.8, 0.0], [0.9, 0.1], [0.1, 0.9]]))


QUESTIONS = [
    # Q1 expects HB-A 3-1. Over both handbooks, HB-B 3-1 scores higher (0.90 vs 0.80).
    {"id": "Q1", "question": "q1", "type": "topic", "handbook": "HB-A", "figure_number": "3-1"},
    # Q2 has no answer: best score 0.45, under the 0.65 threshold.
    {"id": "Q2", "question": "q2", "type": "no-answer", "handbook": "HB-A", "figure_number": ""},
    # Q3 expects HB-A 4-2 and finds it first, but with 0.54 < 0.65: refused by the threshold.
    {"id": "Q3", "question": "q3", "type": "symptom", "handbook": "HB-A", "figure_number": "4-2"},
]
VECTORS = {"q1": np.array([1.0, 0.0]), "q2": np.array([0.0, 0.5]), "q3": np.array([0.0, 0.6])}


@pytest.fixture
def rows(index):
    return run_eval.run_questions(QUESTIONS, index, embed=VECTORS.__getitem__, k=3)


def ranks(rows, qid, scope):
    return [(r["handbook_id"], r["figure_number"]) for r in rows if r["question_id"] == qid and r["scope"] == scope]


def test_same_figure_number_in_another_handbook_is_not_the_expected_figure(rows):
    assert ranks(rows, "Q1", "all")[:2] == [("HB-B", "3-1"), ("HB-A", "3-1")]
    expected = [r["rank"] for r in rows if r["question_id"] == "Q1" and r["scope"] == "all" and r["expected"]]
    assert expected == [2]


def test_own_scope_searches_only_the_question_handbook(rows):
    assert {h for h, _ in ranks(rows, "Q1", "own")} == {"HB-A"}
    assert {h for h, _ in ranks(rows, "Q1", "all")} == {"HB-A", "HB-B"}


def test_auto_metrics_no_answer_accuracy_and_refusals(rows):
    result = run_eval.evaluate_run(rows, QUESTIONS, scores={})
    own, all_ = result["own"], result["all"]
    assert own["auto_ranks"] == {"Q1": 1, "Q3": 1}
    assert all_["auto_ranks"] == {"Q1": 2, "Q3": 1}
    assert all_["auto"]["Hit@1"] == 0.5 and all_["auto"]["MRR@5"] == pytest.approx((1 / 2 + 1) / 2)
    # the threshold: the no-answer question is refused (correct), Q3 is refused although its figure is first
    assert all_["no_answer_correct"] == 1 and all_["no_answer"] == 1
    assert all_["false_refusals"] == ["Q3"]


def test_new_pairs_are_added_expected_prefilled_and_judged_scores_kept(rows):
    existing = [{"question_id": "Q1", "handbook_id": "HB-B", "figure_number": "3-1",
                 "score": "2", "judge": "Clara", "note": "same diagram, other handbook"}]
    merged = run_eval.merge_judgements(existing, rows)
    by_key = {run_eval.key(r): r for r in merged}
    assert by_key[("Q1", "HB-B", "3-1")]["judge"] == "Clara"            # a person's score is never touched
    assert by_key[("Q1", "HB-A", "3-1")]["score"] == "2"                # expected figure = 2 (SPEC 5.3)
    assert by_key[("Q1", "HB-A", "4-2")]["score"] == ""                 # left for a person
    assert not any(r["question_id"] == "Q2" for r in merged)            # no-answer questions are not judged
    assert len(merged) == len(by_key)                                   # each pair once, although in both scopes
    assert run_eval.merge_judgements(merged, rows) == merged            # running again adds nothing


def test_human_metrics_only_on_fully_judged_questions(rows):
    scores = {("Q1", "HB-B", "3-1"): 2, ("Q1", "HB-A", "3-1"): 2, ("Q1", "HB-A", "4-2"): 0,
              ("Q3", "HB-A", "4-2"): 2}                                  # Q3 still has unjudged figures
    result = run_eval.evaluate_run(rows, QUESTIONS, scores)["all"]
    assert result["human_judged"] == 1
    assert result["human_ranks"] == {"Q1": 1}   # judged equally correct: a human hit at rank 1, auto rank 2
    assert result["human"]["Hit@1"] == 1.0


@pytest.mark.parametrize("bad", ["3", "yes", "-1"])
def test_a_bad_score_stops_the_run(bad):
    with pytest.raises(ValueError):
        run_eval.scores_from([{"question_id": "Q1", "handbook_id": "HB-A", "figure_number": "3-1", "score": bad}])


def test_summary_shows_both_scopes_and_the_refusal(rows):
    result = run_eval.evaluate_run(rows, QUESTIONS, scores={})
    text = run_eval.summary_text("test", result, QUESTIONS, {"date": "d", "commit": "c"})
    assert "| own | auto (expected figure) | 2 |" in text and "| all | auto (expected figure) | 2 |" in text
    assert "1/2: Q3" in text and "| all | 1/1 |" in text


def test_summary_names_only_what_the_retrieval_mode_uses():
    assert run_eval.mode_details("text") == ""
    assert "clip" in run_eval.mode_details("image") and "RRF" not in run_eval.mode_details("image")
    assert "passages" in run_eval.mode_details("passages") and "clip" not in run_eval.mode_details("passages")
    hybrid = run_eval.mode_details("hybrid")
    assert "RRF" in hybrid and "passages" in hybrid and "clip" not in hybrid


# --- P7-33: reformulated runs ---------------------------------------------------------------------

def test_metrics_are_given_per_question_type(rows):
    result = run_eval.evaluate_run(rows, QUESTIONS, scores={})
    assert set(result["all"]["by_type"]) == {"topic", "symptom"}
    assert result["all"]["by_type"]["topic"]["Hit@1"] == 0.0      # Q1: expected figure ranked 2nd
    assert result["all"]["by_type"]["symptom"]["Hit@1"] == 1.0    # Q3: ranked 1st


def test_one_llm_call_per_question_with_a_pause_and_failures_keep_the_original():
    answers = iter([{"text": "rewrite 1", "status": "ok", "http_status": 200, "retries": 0, "ms": 300},
                    {"text": None, "status": "http_error", "http_status": 429, "retries": 3, "ms": 9000},
                    {"text": "rewrite 3", "status": "ok", "http_status": 200, "retries": 1, "ms": 500}])
    pauses = []
    rows, texts = run_eval.reformulate_all(QUESTIONS, "v1", reformulate_fn=lambda q: next(answers),
                                           sleep=pauses.append, say=lambda m: None)
    assert texts == {"Q1": "rewrite 1", "Q2": None, "Q3": "rewrite 3"}
    assert pauses == [run_eval.REFORMULATION_PAUSE] * 2          # between calls, not before the first
    assert [r["check"] for r in rows] == ["", "", ""]             # left for a person
    lines = "\n".join(run_eval.reformulation_lines(rows))
    assert "| 3 | 2 | 1 (http_error: 1) | 4 | 500 ms |" in lines


def test_the_rewrite_is_used_by_the_ranking(index, monkeypatch):
    seen = []
    real = run_eval.retrieval.rank_query
    monkeypatch.setattr(run_eval.retrieval, "rank_query",
                        lambda *a, **kw: seen.append(a[6] if len(a) > 6 else None) or real(*a, **kw))
    run_eval.run_questions(QUESTIONS[:1], index, embed=VECTORS.__getitem__, k=3, mode="text",
                           reformulated={"Q1": "rewritten"})
    assert len(seen) == 4 and set(seen) == {"rewritten"}         # ranking + threshold, in both scopes


# --- PR #37 review: 'score' must never rewrite a run's summary.md (runs are evidence) ------------------

def make_run_folder(tmp_path, monkeypatch, rows, summary_bytes, meta_text):
    """A copy of a run folder in tmp_path, with the module's paths pointed at it."""
    runs = tmp_path / "runs"
    folder = runs / "old-run"
    folder.mkdir(parents=True)
    run_eval.write_csv(folder / "ranked.csv", run_eval.RANKED_FIELDS, rows)
    (folder / "meta.txt").write_text(meta_text, encoding="utf-8")
    if summary_bytes is not None:
        (folder / "summary.md").write_bytes(summary_bytes)
    questions = tmp_path / "questions.csv"
    run_eval.write_csv(questions, ["id", "question", "type", "handbook", "figure_number"], QUESTIONS)
    # Judged by hand from the fixture: Q1's expected figure is HB-A 3-1; HB-B 3-1 is the same diagram in the
    # other handbook, so a person gives it 2 as well; HB-A 4-2 is unrelated. Q3 expects HB-A 4-2.
    judgements = tmp_path / "judgements.csv"
    run_eval.write_csv(judgements, run_eval.JUDGEMENT_FIELDS, [
        {"question_id": q, "handbook_id": h, "figure_number": f, "score": s, "judge": "test", "note": ""}
        for q, h, f, s in [("Q1", "HB-A", "3-1", "2"), ("Q1", "HB-B", "3-1", "2"), ("Q1", "HB-A", "4-2", "0"),
                           ("Q3", "HB-A", "4-2", "2"), ("Q3", "HB-A", "3-1", "0"), ("Q3", "HB-B", "3-1", "0")]])
    monkeypatch.setattr(run_eval, "RUNS", runs)
    monkeypatch.setattr(run_eval, "QUESTIONS", questions)
    monkeypatch.setattr(run_eval, "JUDGEMENTS", judgements)
    # Today's settings are NOT the run's: if score used them, the file would name this model.
    monkeypatch.setattr(run_eval.retrieval, "text_model", lambda: "CURRENT-MODEL")
    monkeypatch.setattr(run_eval.retrieval, "thresholds", lambda: (0.11, 0.22))
    return folder


OLD_SUMMARY = (b"# Evaluation run `old-run`\r\n\r\n- Date (UTC): 2026-11-11 11:20; git commit: 1fff135\r\n"
               b"- Model: OLD-MODEL; threshold: 0.65; top 5\r\n\r\n| own | human (scored 2) | 0 of 2 judged |\r\n")


def test_score_leaves_summary_untouched_and_names_the_run_model(rows, tmp_path, monkeypatch):
    folder = make_run_folder(tmp_path, monkeypatch, rows, OLD_SUMMARY,
                             "date: 2026-11-11 11:20\ncommit: 1fff135\nmode: text\n")
    run_eval.score_run("old-run")
    assert (folder / "summary.md").read_bytes() == OLD_SUMMARY          # byte for byte
    text = (folder / "human_scores.md").read_text(encoding="utf-8")
    assert "OLD-MODEL; threshold: 0.65" in text
    assert "CURRENT-MODEL" not in text and "0.11" not in text
    # Hand count. all scope: Q1 auto rank 2 (HB-B 3-1 scores 0.90 > HB-A 3-1 0.80), Q3 auto rank 1
    #   -> Hit@1 1/2, MRR (1/2 + 1)/2 = 0.75; human: HB-B 3-1 is scored 2, so both questions at rank 1.
    assert "| all | auto (expected figure) | 2 | 0.500 | 1.000 | 0.750 |" in text
    assert "| all | human (scored 2) | 2 of 2 judged | 1.000 | 1.000 | 1.000 |" in text
    # own scope: Q1 searches HB-A only, so its expected figure is first.
    assert "| own | auto (expected figure) | 2 | 1.000 | 1.000 | 1.000 |" in text


def test_score_refuses_to_overwrite_human_scores_without_force(rows, tmp_path, monkeypatch):
    folder = make_run_folder(tmp_path, monkeypatch, rows, OLD_SUMMARY, "mode: text\n")
    (folder / "human_scores.md").write_text("kept", encoding="utf-8")
    with pytest.raises(SystemExit):
        run_eval.score_run("old-run")
    assert (folder / "human_scores.md").read_text(encoding="utf-8") == "kept"
    run_eval.score_run("old-run", force=True)
    assert "OLD-MODEL" in (folder / "human_scores.md").read_text(encoding="utf-8")


def test_score_uses_meta_settings_and_never_guesses(rows, tmp_path, monkeypatch):
    folder = make_run_folder(tmp_path, monkeypatch, rows, None,
                             "mode: text\nmodel: META-MODEL\nthresholds: (0.64, 0.66)\n")
    run_eval.score_run("old-run")
    assert "META-MODEL; thresholds (no answer, low confidence): (0.64, 0.66)" in \
        (folder / "human_scores.md").read_text(encoding="utf-8")
    assert not (folder / "summary.md").exists()                      # score never creates it either
    (folder / "meta.txt").write_text("mode: text\n", encoding="utf-8")   # no model anywhere: stop
    with pytest.raises(SystemExit):
        run_eval.score_run("old-run", force=True)
