"""Evaluation run on the LIVE search (P7-17; brief section 8, FR-005, UC-06 steps 2-4, SPEC 5.3).

Usage (from the repository root, database running):
    python evaluation/run_eval.py run   <label> [text|image|joint|passages|hybrid]   # ask every question, write runs/<label>/
    python evaluation/run_eval.py run   <label> reformulated v1|v2   # P7-33: the LLM rewrites each question first
    python evaluation/run_eval.py score <label> [--force]   # human-judgement table -> runs/<label>/human_scores.md

A run folder is evidence: 'run' writes summary.md once, when the run is made, and nothing rewrites it.
'score' (after judgements were added) writes a NEW file, runs/<label>/human_scores.md, and refuses to
overwrite it unless --force. It takes the model and thresholds of the run from the run's own files
(meta.txt, or the "- Model:" line of its summary.md), never from the current .env / settings.

The optional mode (P7-30) is the retrieval mode of backend/retrieval.py; without it, RETRIEVAL_MODE
(environment or .env, default text). It is written in meta.txt and in the summary.

"reformulated" (P7-33) asks the LLM ONCE per question (backend/reformulate.py, prompt v1 or v2), with a
pause between calls and retries on 429/5xx, and writes runs/<label>/reformulations.csv: the rewritten
question, its status, HTTP status, retries and time, and an empty "check" column for a person
(faithful / cause_added / intent_changed). The same rewrite is used in both scopes.

'run' asks every question of evaluation/questions.csv in two scopes:
    own = only the handbook named in the question (comparable with the 15B-only baseline, EVALUATION 3.3)
    all = every searchable handbook (what a learner gets)
and keeps, for each scope:
    - the top 5 figures from rank(): the same database query as GET /search, BEFORE the threshold;
    - whether retrieve() answers or says "no answer found": the threshold of the live system.
It writes runs/<label>/ranked.csv (one row per returned figure) and adds every new
(question, handbook, figure) pair of an answerable question to evaluation/judgements.csv.

Human judgements (SPEC 5.3), evaluation/judgements.csv, column score:
    2 = the expected figure. Pre-filled, because SPEC 5.3 defines 2 as the expected figure.
        A person may also give 2 to another figure that is just as correct
        (for example the same diagram in the other handbook; EVALUATION 3.3).
    1 = related but not the expected figure;  0 = not relevant;  empty = not judged yet.
A score that is already written is never changed by this script.
Figures are identified by handbook id + printed figure number, not by database id,
so the judgements survive a reload of the database.

Two sets of metrics are reported:
    auto  = a hit is the expected figure (same handbook AND same figure number);
    human = a hit is a figure scored 2; computed only on questions whose 5 figures are all judged.
"""
import csv
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "evaluation"))
from backend import retrieval  # noqa: E402  (retrieval.rank is looked up at call time: tests replace it)
from baseline_retrieval import TOP_K, summarize  # noqa: E402

QUESTIONS = ROOT / "evaluation" / "questions.csv"
JUDGEMENTS = ROOT / "evaluation" / "judgements.csv"
RUNS = ROOT / "evaluation" / "runs"
SCOPES = ("own", "all")
REFORMULATION_FIELDS = ["question_id", "type", "question", "reformulated", "status", "http_status",
                        "retries", "ms", "check"]
REFORMULATION_PAUSE = 6     # seconds between two LLM calls (the free tier refuses bursts: 429)
TYPES = ("topic", "symptom")
RANKED_FIELDS = ["question_id", "type", "scope", "answered", "rank", "db_id", "handbook_id",
                 "figure_number", "printed_page", "score", "expected"]
JUDGEMENT_FIELDS = ["question_id", "handbook_id", "figure_number", "score", "judge", "note"]
EXPECTED_JUDGE = "expected figure (SPEC 5.3)"


def read_csv(path):
    if not Path(path).exists():
        return []
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def write_csv(path, fields, rows):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:   # csv writes CRLF line endings
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def answerable(question):
    return question["type"] != "no-answer"


def run_questions(questions, index, embed=None, k=TOP_K, mode="text", reformulated=None):
    """One row per returned figure, for every question and scope (see the module docstring).

    mode: a mode of backend/retrieval.py: the same ranking as the live search in that mode.
    reformulated: {question id: rewritten question or None} for the "reformulated" mode (P7-33)."""
    reformulated = reformulated or {}
    embed = embed or retrieval.embed_query
    rows = []
    for q in questions:
        vector = embed(q["question"])
        for scope in SCOPES:
            handbooks = [q["handbook"]] if scope == "own" else None
            rewrite = reformulated.get(q["id"])
            ranked, _best_text = retrieval.rank_query(index, q["question"], vector, k, handbooks, mode, rewrite)
            if not ranked:
                raise RuntimeError(f"{q['id']}: no figure returned in scope {scope}: is the database empty?")
            found = retrieval.retrieve(q["question"], k, index, vector, handbooks, mode, rewrite)
            for position, (figure_db_id, score) in enumerate(ranked, start=1):
                d = index.documents[figure_db_id]
                rows.append({
                    "question_id": q["id"], "type": q["type"], "scope": scope,
                    "answered": int(found["reason"] is None), "rank": position, "db_id": figure_db_id,
                    "handbook_id": d["handbook_id"], "figure_number": d["figure_number"],
                    "printed_page": d["printed_page"], "score": f"{score:.4f}",
                    "expected": int(answerable(q) and d["handbook_id"] == q["handbook"]
                                    and d["figure_number"] == q["figure_number"]),
                })
    return rows


def key(row):
    return row["question_id"], row["handbook_id"], row["figure_number"]


def merge_judgements(existing, ranked_rows):
    """existing rows unchanged, plus one new row per new pair of an answerable question."""
    merged = list(existing)
    seen = {key(r) for r in existing}
    for r in ranked_rows:
        if r["type"] == "no-answer" or key(r) in seen:
            continue
        seen.add(key(r))
        is_expected = str(r["expected"]) == "1"
        merged.append({"question_id": r["question_id"], "handbook_id": r["handbook_id"],
                       "figure_number": r["figure_number"], "score": "2" if is_expected else "",
                       "judge": EXPECTED_JUDGE if is_expected else "", "note": ""})
    return merged


def scores_from(judgements):
    """{(question, handbook, figure): 0|1|2} for the rows that are judged. A bad value stops the run."""
    scores = {}
    for r in judgements:
        value = (r.get("score") or "").strip()
        if value == "":
            continue
        if value not in ("0", "1", "2"):
            raise ValueError(f"judgements.csv: score must be 0, 1, 2 or empty, got {value!r} for {key(r)}")
        scores[key(r)] = int(value)
    return scores


def group(rows):
    """{(question_id, scope): [rows in rank order]}"""
    out = {}
    for r in rows:
        out.setdefault((r["question_id"], r["scope"]), []).append(r)
    for v in out.values():
        v.sort(key=lambda r: int(r["rank"]))
    return out


def auto_rank(rows):
    return next((int(r["rank"]) for r in rows if str(r["expected"]) == "1"), None)


def human_rank(rows, scores):
    """(rank of the first figure scored 2 or None, True if every figure is judged)."""
    complete = all(key(r) in scores for r in rows)
    first = next((int(r["rank"]) for r in rows if scores.get(key(r)) == 2), None)
    return first, complete


def evaluate_run(ranked_rows, questions, scores):
    """Metrics per scope, as plain numbers (used by the summary and by the tests)."""
    groups = group(ranked_rows)
    by_type = {q["id"]: q["type"] for q in questions}
    result = {}
    for scope in SCOPES:
        ids = [qid for (qid, s) in groups if s == scope]
        ans = [i for i in ids if by_type.get(i) != "no-answer"]
        noans = [i for i in ids if by_type.get(i) == "no-answer"]
        auto = [auto_rank(groups[(i, scope)]) for i in ans]
        human = [human_rank(groups[(i, scope)], scores) for i in ans]
        human_done = [r for r, complete in human if complete]
        answered = {i: str(groups[(i, scope)][0]["answered"]) == "1" for i in ids}
        result[scope] = {
            "answerable": len(ans), "no_answer": len(noans),
            "auto": summarize(auto) if auto else None,
            "auto_ranks": dict(zip(ans, auto)),
            # P7-33: topic and symptom questions apart (the improvement targets the symptom ones)
            "by_type": {t: summarize([r for i, r in zip(ans, auto) if by_type.get(i) == t])
                        for t in TYPES if any(by_type.get(i) == t for i in ans)},
            "human": summarize(human_done) if human_done else None,
            "human_judged": len(human_done),
            "human_ranks": {i: r for i, (r, complete) in zip(ans, human) if complete},
            "no_answer_correct": sum(1 for i in noans if not answered[i]),
            "false_refusals": [i for i in ans if not answered[i]],
            "top1": {i: (groups[(i, scope)][0]["handbook_id"], groups[(i, scope)][0]["figure_number"],
                         float(groups[(i, scope)][0]["score"])) for i in ids},
        }
    return result


def fmt(metrics):
    if metrics is None:
        return "n/a | n/a | n/a"
    return f"{metrics['Hit@1']:.3f} | {metrics[f'Hit@{TOP_K}']:.3f} | {metrics[f'MRR@{TOP_K}']:.3f}"


def mode_details(mode):
    """What the retrieval mode used, for the summary (P7-30): only the parts that mode really uses."""
    parts = []
    if mode in ("image", "joint"):
        parts.append(f"image model {retrieval.IMAGE_MODEL_NAME}")
    if mode in ("passages", "hybrid"):
        parts.append(f"{retrieval.CHUNK_CANDIDATES} nearest passages")
    if mode in ("joint", "hybrid"):
        parts.append(f"RRF k={retrieval.RRF_K}, {retrieval.CANDIDATES} candidates per list")
    return f" ({'; '.join(parts)})" if parts else ""


def reformulation_lines(rows):
    """Summary lines about the LLM rewrites of a "reformulated" run (P7-33)."""
    if not rows:
        return []
    ok = [r for r in rows if r["status"] == "ok"]
    failed = {}
    for r in rows:
        if r["status"] != "ok":
            failed[r["status"]] = failed.get(r["status"], 0) + 1
    times = sorted(int(r["ms"]) for r in rows if str(r.get("ms", "")).isdigit())
    median = times[len(times) // 2] if times else "?"
    retries = sum(int(r["retries"]) for r in rows if str(r.get("retries", "")).isdigit())
    checked = [r for r in rows if (r.get("check") or "").strip()]
    lines = ["", "LLM rewrites (reformulations.csv): one call per question, the same rewrite in both scopes.", "",
             "| LLM calls | Rewrites used | Failed (searched with the original only) | Retries | Median time |",
             "| --- | --- | --- | --- | --- |",
             f"| {len(rows)} | {len(ok)} | {sum(failed.values())}"
             + (f" ({', '.join(f'{k}: {v}' for k, v in sorted(failed.items()))})" if failed else "")
             + f" | {retries} | {median} ms |"]
    if checked:
        counts = {}
        for r in checked:
            counts[r["check"].strip()] = counts.get(r["check"].strip(), 0) + 1
        lines += ["", "Human check of the rewrites: "
                  + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())) + f" ({len(checked)} checked)."]
    return lines


def summary_text(label, result, questions, meta, extra_lines=()):
    lines = [f"# Evaluation run `{label}`", "",
             f"- Date (UTC): {meta.get('date', '?')}; git commit: {meta.get('commit', '?')}",
             f"- Model: {meta.get('model', '?')}; thresholds (no answer, low confidence): {meta.get('thresholds', '?')}; top {TOP_K}",
             f"- Retrieval mode: {meta.get('mode', 'text')}" + mode_details(meta.get("mode", "text"))
             + (f"; rewrite prompt {meta['prompt']}" if meta.get("prompt") else ""),
             f"- Questions: {len(questions)} ({sum(answerable(q) for q in questions)} answerable, "
             f"{sum(not answerable(q) for q in questions)} no-answer)",
             "- own = only the question's handbook; all = every searchable handbook", "",
             "| Scope | Metric rule | Questions | Hit@1 | Hit@5 | MRR@5 |", "| --- | --- | --- | --- | --- | --- |"]
    for scope in SCOPES:
        r = result[scope]
        lines.append(f"| {scope} | auto (expected figure) | {r['answerable']} | {fmt(r['auto'])} |")
        lines.append(f"| {scope} | human (scored 2) | {r['human_judged']} of {r['answerable']} judged | "
                     f"{fmt(r['human'])} |")
    lines += ["", "By question type (auto rule):", "", "| Scope | Type | Questions | Hit@1 | Hit@5 | MRR@5 |",
              "| --- | --- | --- | --- | --- | --- |"]
    for scope in SCOPES:
        for t, metrics in result[scope].get("by_type", {}).items():
            n = sum(1 for q in questions if q["type"] == t)
            lines.append(f"| {scope} | {t} | {n} | {fmt(metrics)} |")
    lines += list(extra_lines)
    lines += ["", "| Scope | No-answer accuracy | Answerable questions refused by the threshold |",
              "| --- | --- | --- |"]
    for scope in SCOPES:
        r = result[scope]
        acc = f"{r['no_answer_correct']}/{r['no_answer']}" if r["no_answer"] else "n/a"
        refused = ", ".join(r["false_refusals"]) or "none"
        lines.append(f"| {scope} | {acc} | {len(r['false_refusals'])}/{r['answerable']}: {refused} |")
    lines += ["", "Per question: rank of the expected figure (auto), '-' = not in the top 5; top-1 returned.", "",
              "| Question | Type | Expected | own rank | all rank | all top-1 (score) |",
              "| --- | --- | --- | --- | --- | --- |"]
    for q in questions:
        own, all_ = result["own"], result["all"]
        top = all_["top1"].get(q["id"])
        expected = f"{q['handbook']} {q['figure_number']}" if answerable(q) else "(no answer)"
        def show(r):
            return str(r["auto_ranks"].get(q["id"]) or "-") if answerable(q) else "-"
        top_txt = f"{top[0]} {top[1]} ({top[2]:.3f})" if top else "-"
        lines.append(f"| {q['id']} | {q['type']} | {expected} | {show(own)} | {show(all_)} | {top_txt} |")
    return "\n".join(lines) + "\n"


def git_commit():
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True,
                              text=True, timeout=10).stdout.strip() or "?"
    except (OSError, subprocess.SubprocessError):
        return "?"


def check_label(label):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", label):
        sys.exit("label: letters, digits, '.', '_' and '-' only (e.g. baseline-v2)")
    return RUNS / label


def read_meta(folder):
    path = folder / "meta.txt"
    if not path.exists():
        return {}
    return dict(r.split(": ", 1) for r in path.read_text(encoding="utf-8").splitlines() if ": " in r)


def run_settings(folder, meta):
    """Model and thresholds OF THE RUN, from its own files, never from the current settings.

    Runs made after this change have "model" and "thresholds" in meta.txt. Older runs only have them in
    the "- Model:" line that summary.md got when the run was made. If neither exists, stop: guessing
    from today's .env is how the 4 Dec re-score put the wrong model on the 2026-11-11 evidence.
    """
    if meta.get("model"):
        return (f"{meta['model']}; thresholds (no answer, low confidence): {meta.get('thresholds', '?')}; "
                f"top {TOP_K}"), "meta.txt"
    summary = folder / "summary.md"
    if summary.exists():
        for line in summary.read_text(encoding="utf-8").splitlines():
            if line.startswith("- Model: "):
                return line[len("- Model: "):], "summary.md"
    sys.exit(f"{folder}: the run's model and thresholds are not in meta.txt or summary.md; "
             "not guessing them from the current settings")


def human_scores_text(label, result, settings, source, meta, judged_pairs):
    lines = [f"# Human-judgement scores of run `{label}`", "",
             f"- Run settings (from the run's {source}, written when the run was made): Model: {settings}",
             f"- Run date (UTC): {meta.get('date', '?')}; git commit of the run: {meta.get('commit', '?')}; "
             f"retrieval mode: {meta.get('mode', 'text')}",
             f"- Judgements: evaluation/judgements.csv, {judged_pairs} judged pairs; scored on "
             f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')} UTC at git commit {git_commit()}",
             "- human = a hit is the first figure scored 2; computed only on questions whose figures are all judged",
             "- The run's summary.md is not changed by this file.", "",
             "| Scope | Metric rule | Questions | Hit@1 | Hit@5 | MRR@5 |", "| --- | --- | --- | --- | --- | --- |"]
    for scope in SCOPES:
        r = result[scope]
        lines.append(f"| {scope} | auto (expected figure) | {r['answerable']} | {fmt(r['auto'])} |")
        lines.append(f"| {scope} | human (scored 2) | {r['human_judged']} of {r['answerable']} judged | "
                     f"{fmt(r['human'])} |")
    return "\n".join(lines) + "\n"


def score_run(label, force=False):
    """Human-judgement table of an existing run, in runs/<label>/human_scores.md. Never writes summary.md."""
    folder = check_label(label)
    ranked = read_csv(folder / "ranked.csv")
    if not ranked:
        sys.exit(f"{folder / 'ranked.csv'} not found: run first")
    out = folder / "human_scores.md"
    if out.exists() and not force:
        sys.exit(f"{out} already exists: add --force to replace it")
    meta = read_meta(folder)
    settings, source = run_settings(folder, meta)
    questions = read_csv(QUESTIONS)
    scores = scores_from(read_csv(JUDGEMENTS))
    text = human_scores_text(label, evaluate_run(ranked, questions, scores), settings, source, meta, len(scores))
    with open(out, "w", encoding="utf-8", newline="\r\n") as fh:
        fh.write(text)
    print(text)
    print(f"Saved to {out}")


def reformulate_all(questions, prompt, reformulate_fn=None, sleep=time.sleep, say=print):
    """One LLM rewrite per question (P7-33): (rows for reformulations.csv, {question id: text or None}).

    429 and 5xx answers are retried (the retry of evaluation/prompt_eval.py); a failure leaves None,
    so that question is searched with its original text only."""
    if reformulate_fn is None:
        import httpx

        from backend.reformulate import reformulate
        from prompt_eval import HttpLog, retrying_post   # here: prompt_eval imports this module
        log = HttpLog()
        post = retrying_post(httpx.post, log, say=say)

        def reformulate_fn(text):
            log.reset()
            out = reformulate(text, prompt, post=post)
            return {**out, "retries": log.retries}
    rows, texts = [], {}
    for n, q in enumerate(questions):
        if n:
            sleep(REFORMULATION_PAUSE)
        out = reformulate_fn(q["question"])
        texts[q["id"]] = out["text"] if out["status"] == "ok" else None
        rows.append({"question_id": q["id"], "type": q["type"], "question": q["question"],
                     "reformulated": out["text"] or "", "status": out["status"],
                     "http_status": out.get("http_status", ""), "retries": out.get("retries", 0),
                     "ms": out.get("ms", ""), "check": ""})
        say(f"  {q['id']} {out['status']}: {out['text'] or '(original question kept)'}")
    return rows, texts


def run(label, mode=None, prompt=None):
    folder = check_label(label)
    if (folder / "ranked.csv").exists():
        sys.exit(f"{folder} already exists: choose a new label (runs are kept as evidence)")
    mode = mode or retrieval.retrieval_mode()
    if mode not in retrieval.MODES:
        sys.exit(f"mode must be one of {retrieval.MODES}")
    if (mode == "reformulated") != (prompt is not None):
        sys.exit("the rewrite prompt (v1 or v2) is given with the reformulated mode, and only with it")
    questions = read_csv(QUESTIONS)
    rewrites = None
    if mode == "reformulated":
        if prompt not in ("v1", "v2"):
            sys.exit("prompt must be v1 or v2")
        reformulation_rows, rewrites = reformulate_all(questions, prompt)
        write_csv(folder / "reformulations.csv", REFORMULATION_FIELDS, reformulation_rows)
    rows = run_questions(questions, retrieval.load_index(), mode=mode, reformulated=rewrites)
    meta = {"date": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"), "commit": git_commit(), "mode": mode,
            # the settings of THIS run, kept with it (score reads them from here, not from the current .env)
            "model": retrieval.text_model(), "thresholds": str(retrieval.thresholds())}
    if prompt:
        meta["prompt"] = prompt
    write_csv(folder / "ranked.csv", RANKED_FIELDS, rows)
    with open(folder / "meta.txt", "w", encoding="utf-8", newline="\r\n") as fh:
        fh.write("".join(f"{k}: {v}\n" for k, v in meta.items()))
    before = read_csv(JUDGEMENTS)
    merged = merge_judgements(before, rows)
    write_csv(JUDGEMENTS, JUDGEMENT_FIELDS, merged)
    todo = sum(1 for r in merged if not r["score"])
    print(f"{len(merged) - len(before)} new pairs added to {JUDGEMENTS.name}; {todo} still to judge.")
    # summary.md is written once, now, while the folder is new; it is never rewritten afterwards
    questions_rows = read_csv(QUESTIONS)
    extra = reformulation_lines(read_csv(folder / "reformulations.csv"))
    text = summary_text(label, evaluate_run(rows, questions_rows, scores_from(merged)), questions_rows, meta, extra)
    with open(folder / "summary.md", "w", encoding="utf-8", newline="\r\n") as fh:
        fh.write(text)
    print(text)
    print(f"Saved to {folder / 'summary.md'}")


def main():
    args = sys.argv[1:]
    if args[:1] == ["run"] and len(args) in (2, 3, 4):
        run(args[1], args[2] if len(args) >= 3 else None, args[3] if len(args) == 4 else None)
    elif args[:1] == ["score"] and (len(args) == 2 or (len(args) == 3 and args[2] == "--force")):
        score_run(args[1], force=len(args) == 3)
    else:
        sys.exit("Usage: python evaluation/run_eval.py run <label> [text|image|joint|passages|hybrid]"
                 "  |  run <label> reformulated v1|v2  |  score <label> [--force]")


if __name__ == "__main__":
    main()
