#!/usr/bin/env python3
"""LongMemEval retrieval recall (R@k) harness for CarryMem.

This measures retrieval only. No LLM answers, no judge, no API key.

For each question the harness runs three steps:
  1. Ingest every haystack session turn into a fresh CarryMem database.
  2. Store the haystack session id as the memory `session_id` metadata.
  3. Recall with the question text and score the first k distinct sessions.

A question counts as a hit when at least one gold ``answer_session_ids``
entry appears in the first k retrieved sessions.

Usage:
    cd benchmarks
    python run_longmemeval_r5.py --num-questions 100
    python run_longmemeval_r5.py --num-questions 100 --vector
    python run_longmemeval_r5.py --split oracle --num-questions 20
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import sys
import tempfile
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

BENCHMARKS_DIR = Path(__file__).resolve().parent
DATA_DIR = BENCHMARKS_DIR / "LongMemEval" / "data"
SRC_DIR = BENCHMARKS_DIR.parent / "src"
DEFAULT_OUT_DIR = BENCHMARKS_DIR / "results"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

SPLIT_FILES = {
    "oracle": "longmemeval_oracle.json",
    "s": "longmemeval_s_cleaned.json",
    "m": "longmemeval_m_cleaned.json",
}


def load_questions(split: str, num_questions: int, seed: int, only_type: str = "", only_ids: str = "") -> list[dict]:
    path = DATA_DIR / SPLIT_FILES[split]
    if not path.exists():
        raise SystemExit(
            f"Missing dataset: {path}\n"
            "Download it first:\n"
            f"  curl -L -o {path} "
            "https://hf-mirror.com/datasets/xiaowu0162/longmemeval-cleaned/resolve/main/"
        )
    data = json.loads(path.read_text())
    if only_ids:
        wanted = {part.strip() for part in only_ids.split(",") if part.strip()}
        data = [item for item in data if item.get("question_id") in wanted]
        print(f"Filtered to explicit question ids: {len(data)} questions")
    if only_type:
        data = [item for item in data if item.get("question_type") == only_type]
        print(f"Filtered to question_type={only_type}: {len(data)} questions")
    counts = Counter(item.get("question_type", "unknown") for item in data)
    print(f"Dataset: {path.name} — {len(data)} questions")
    for name, count in sorted(counts.items()):
        print(f"  {name}: {count}")

    if num_questions <= 0 or num_questions >= len(data):
        return data

    # Stratified sample. Keep the type mix of the full split.
    rng = random.Random(seed)
    by_type: dict[str, list[dict]] = defaultdict(list)
    for item in data:
        by_type[item.get("question_type", "unknown")].append(item)

    picked: list[dict] = []
    for _name, items in sorted(by_type.items()):
        share = max(1, round(num_questions * len(items) / len(data)))
        picked.extend(rng.sample(items, min(share, len(items))))

    rng.shuffle(picked)
    picked = picked[:num_questions]
    return picked


def ingest_question(cm, item: dict) -> tuple[int, int]:
    """Store every haystack turn. Returns (sessions, turns)."""
    sessions = item.get("haystack_sessions", []) or []
    session_ids = item.get("haystack_session_ids", []) or []
    stored_turns = 0
    for idx, session in enumerate(sessions):
        sid = session_ids[idx] if idx < len(session_ids) else f"session_{idx}"
        for msg in session or []:
            text = (msg.get("content") or "").strip()
            if not text:
                continue
            role = (msg.get("role") or "user").lower()
            if role == "assistant":
                text = "[Assistant said] " + text
            try:
                cm.classify_and_remember(text, session_id=sid)
                stored_turns += 1
            except Exception:  # noqa: BLE001 - one bad turn must not kill the run
                continue
    return len(sessions), stored_turns


def rank_sessions(hits: list[dict], limit: int) -> list[str]:
    """Collapse memory hits into a ranked list of distinct session ids."""
    ranked: list[str] = []
    for hit in hits:
        meta = hit.get("metadata") or {}
        sid = meta.get("session_id") if isinstance(meta, dict) else None
        sid = sid or hit.get("session_id")
        if not sid:
            continue
        if sid not in ranked:
            ranked.append(str(sid))
        if len(ranked) >= limit:
            break
    return ranked


def run(args) -> dict:
    from carrymem import CarryMem

    logging.disable(logging.WARNING)
    for noisy in ("carrymem", "sentence_transformers", "httpx"):
        logging.getLogger(noisy).setLevel(logging.ERROR)

    questions = load_questions(args.split, args.num_questions, args.seed, args.only_type, args.question_ids)
    if args.shard:
        index, total = (int(x) for x in args.shard.split("/"))
        if not 0 <= index < total:
            raise SystemExit(f"bad --shard {args.shard}, expected k/n with 0 <= k < n")
        questions = [q for pos, q in enumerate(questions) if pos % total == index]
        print(f"Shard {index}/{total}: {len(questions)} questions")
    print(f"Selected: {len(questions)} questions (seed={args.seed})")
    print(f"Config: vector={'on' if args.vector else 'off'} limit={args.limit}")

    rows: list[dict] = []
    started = time.perf_counter()

    for i, item in enumerate(questions, 1):
        qid = item.get("question_id", f"q{i}")
        qtype = item.get("question_type", "unknown")
        gold = set(item.get("answer_session_ids") or [])
        question = item.get("question", "")

        db_path = tempfile.mktemp(suffix=".db")
        cm = None
        try:
            cm = CarryMem(
                storage="sqlite",
                db_path=db_path,
                # Pass the flag explicitly: the product default is now "on",
                # so a missing key would silently turn the FTS run into a
                # vector run.
                config={"enable_vector_search": bool(args.vector)},
            )
            n_sessions, n_turns = ingest_question(cm, item)
            hits = cm.recall_memories(query=question, limit=args.recall_limit)
            ranked = rank_sessions(hits, args.limit)
            best_rank = next((pos for pos, sid in enumerate(ranked, 1) if sid in gold), 0)
            rows.append(
                {
                    "question_id": qid,
                    "question_type": qtype,
                    "question": question,
                    "answer": item.get("answer", ""),
                    "gold_sessions": sorted(gold),
                    "ranked_sessions": ranked,
                    "best_rank": best_rank,
                    "hit@1": best_rank == 1,
                    "hit@5": 0 < best_rank <= 5,
                    "hit@10": 0 < best_rank <= 10,
                    "n_sessions": n_sessions,
                    "n_turns_ingested": n_turns,
                    "n_hits": len(hits),
                }
            )
            status = f"rank={best_rank}" if best_rank else "MISS"
            elapsed = time.perf_counter() - started
            rate = i / elapsed
            print(f"[{i}/{len(questions)}] {qid} {qtype} -> {status} " f"({n_turns} turns, {rate:.2f} q/s)")
        except Exception as err:  # noqa: BLE001 - report and continue
            print(f"[{i}/{len(questions)}] {qid} ERROR: {err}")
            rows.append(
                {
                    "question_id": qid,
                    "question_type": qtype,
                    "error": str(err),
                    "hit@1": False,
                    "hit@5": False,
                    "hit@10": False,
                }
            )
        finally:
            if cm is not None:
                try:
                    cm.close()
                except Exception:  # noqa: BLE001
                    pass
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(db_path + suffix)
                except OSError:
                    pass

    scored = [r for r in rows if "error" not in r]
    overall = {
        "n_questions": len(rows),
        "n_scored": len(scored),
        "r@1": sum(r["hit@1"] for r in scored) / len(scored) if scored else 0.0,
        "r@5": sum(r["hit@5"] for r in scored) / len(scored) if scored else 0.0,
        "r@10": sum(r["hit@10"] for r in scored) / len(scored) if scored else 0.0,
        "avg_turns": (sum(r["n_turns_ingested"] for r in scored) / len(scored) if scored else 0.0),
    }

    per_type: dict[str, dict] = {}
    for qtype, items in sorted(
        ((t, [r for r in scored if r["question_type"] == t]) for t in {r["question_type"] for r in scored}),
        key=lambda kv: kv[0],
    ):
        if not items:
            continue
        per_type[qtype] = {
            "n": len(items),
            "r@1": sum(r["hit@1"] for r in items) / len(items),
            "r@5": sum(r["hit@5"] for r in items) / len(items),
            "r@10": sum(r["hit@10"] for r in items) / len(items),
        }

    return {
        "timestamp": datetime.now().isoformat(),
        "split": args.split,
        "shard": args.shard,
        "vector_search": bool(args.vector),
        "seed": args.seed,
        "recall_limit": args.recall_limit,
        "duration_seconds": round(time.perf_counter() - started, 1),
        "overall": overall,
        "per_type": per_type,
        "rows": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="LongMemEval R@k for CarryMem")
    parser.add_argument("--split", default="s", choices=sorted(SPLIT_FILES))
    parser.add_argument("--num-questions", type=int, default=100)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--limit", type=int, default=10, help="ranked sessions kept")
    parser.add_argument("--recall-limit", type=int, default=40, help="memory hits requested from CarryMem")
    parser.add_argument("--vector", action="store_true", help="enable vector search (slower ingestion)")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    parser.add_argument("--shard", default="", help="k/n — run only every n-th question, for parallel runs")
    parser.add_argument("--only-type", default="", help="restrict to one question_type, e.g. temporal-reasoning")
    parser.add_argument("--question-ids", default="", help="comma-separated question_id list, for a targeted rerun")
    args = parser.parse_args()

    payload = run(args)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    mode = "vector" if args.vector else "fts"
    shard_tag = f"_shard{args.shard.replace('/', 'of')}" if args.shard else ""
    out_path = out_dir / (f"longmemeval_r5_{args.split}_{mode}{shard_tag}_{datetime.now():%Y%m%d_%H%M%S}.json")
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False))

    ov = payload["overall"]
    print("\n" + "=" * 62)
    print(f"LongMemEval R@k — split={payload['split']} mode={mode}")
    print("=" * 62)
    print(f"  Questions scored : {ov['n_scored']} / {ov['n_questions']}")
    print(f"  R@1              : {ov['r@1'] * 100:.1f}%")
    print(f"  R@5              : {ov['r@5'] * 100:.1f}%")
    print(f"  R@10             : {ov['r@10'] * 100:.1f}%")
    print(f"  Avg turns/query  : {ov['avg_turns']:.0f}")
    print(f"  Duration         : {payload['duration_seconds']} s")
    print("\n  Per question type:")
    for qtype, stats in payload["per_type"].items():
        print(
            f"    {qtype:<30} n={stats['n']:<4} "
            f"R@1={stats['r@1'] * 100:5.1f}%  "
            f"R@5={stats['r@5'] * 100:5.1f}%  "
            f"R@10={stats['r@10'] * 100:5.1f}%"
        )
    print(f"\n  Saved: {out_path}")


if __name__ == "__main__":
    main()
