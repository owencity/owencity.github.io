#!/usr/bin/env python3
"""Offline re-scoring of the paired raw/compact context-quality example.

Standard library only: no network, no model calls, no exec/eval.
The data files are only read, never written.
"""
import argparse
import json
import math
import re
import sys
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"
EXTENDED_DIR = DATA_DIR / "extended"
MODES = ("raw", "compact")
CASE_KEYS = {"name", "group", "n", "raw", "compact", "expected"}
ROW_KEYS = {"run", "position", "name", "mode", "input", "output", "ms", "answer"}
VALUE_KINDS = {"int", "bool", "str", "list[int]"}
MERGE_FIELD = "merge"

# Exact synthetic noise used in this dataset. Anything else is preserved.
TAG = re.compile(r"\[([EHL]\d+)\] .*")
NOISE = {
    "H": "작업자 연결 유지. 현재 작업 폴더 정상, 대기열 확인.",
    "L": "CI 캐시 읽기 진행 중. 의존성 색인 조회 완료.",
}
QUESTION = "질문:"
FENCE = "```"
OPEN_FENCE = re.compile(r"```[A-Za-z0-9_+.-]*")  # standalone, optional language


def require(condition, message):
    if not condition:
        raise ValueError(message)


# --------------------------------------------------------------- filter

def split_blocks(raw):
    """Split a prompt into (tag, lines) blocks; tag is "E1", "H0", ... or "".

    Untagged lines belong to the block above them, a question line starts a
    new untagged block, and nothing inside a code fence is parsed.
    Only standalone ``` fences (optional language) are supported. Returns
    None (ambiguous) for an unclosed fence, tildes, 4+ backticks, or any
    other backtick outside fence content.
    """
    blocks, in_fence = [], False
    for line in raw.split("\n"):
        if "~~~" in line:
            return None
        if in_fence:
            fence = line == FENCE
            if not fence and FENCE in line:
                return None
        else:
            fence = OPEN_FENCE.fullmatch(line) is not None
            if not fence and "`" in line:
                return None
        tag = None if in_fence or fence else TAG.fullmatch(line)
        if tag:
            blocks.append((tag.group(1), [line]))
        elif not blocks or (not in_fence and line.startswith(QUESTION)):
            blocks.append(("", [line]))
        else:
            blocks[-1][1].append(line)
        if fence:
            in_fence = not in_fence
    return None if in_fence else blocks


def is_noise(tag, lines):
    letter = tag[:1]
    return letter in NOISE and lines == [f"[{tag}] {NOISE[letter]}"]


def compact_prompt(raw):
    """Return (compact text, removed block count), or (raw, 0) on ambiguity.

    Drops exact H/L noise and an E block that repeats the previous kept E
    block verbatim (noise in between is ignored). A repeat after any other
    kept block is retained; one id with two payloads falls back to raw.
    """
    blocks = split_blocks(raw)
    if blocks is None:
        return raw, 0
    kept, removed, payloads, previous = [], 0, {}, None
    for tag, lines in blocks:
        if is_noise(tag, lines):
            removed += 1
            continue
        is_evidence = tag.startswith("E")
        if is_evidence:
            if payloads.setdefault(tag, lines) != lines:
                return raw, 0
            if lines == previous:
                removed += 1
                continue
        previous = lines if is_evidence else None
        kept.extend(lines)
    return "\n".join(kept), removed


# ----------------------------------------------------------- validation

def _unique_keys(pairs):
    obj = {}
    for key, value in pairs:
        require(key not in obj, f"duplicate key {key!r}")
        obj[key] = value
    return obj


def _bad_constant(name):
    raise ValueError(f"non-standard constant {name}")


def load_jsonl(path):
    rows = []
    with open(path, encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            where = f"{Path(path).name}:{number}"
            try:
                row = json.loads(line, object_pairs_hook=_unique_keys,
                                 parse_constant=_bad_constant)
            except ValueError as exc:
                raise ValueError(f"{where}: {exc}") from None
            require(type(row) is dict, f"{where}: expected an object")
            rows.append(row)
    return rows


def kind(value):
    """Strict type name: bool is never int, list items must be ints."""
    if type(value) is list:
        return "list[int]" if all(type(v) is int for v in value) else "list[?]"
    return type(value).__name__


def same(left, right):
    return kind(left) == kind(right) and left == right


def validate_cases(rows):
    """Check case schema and that the filter regenerates every compact prompt."""
    require(rows, "no cases")
    cases, fields = {}, {}
    for row in rows:
        require(set(row) == CASE_KEYS, f"case keys {sorted(row)}")
        name = row["name"]
        require(all(type(row[k]) is str for k in ("name", "group", "raw", "compact")),
                f"{name!r}: name, group, raw and compact must be strings")
        require(name not in cases, f"{name}: duplicate case")
        require(name.startswith(row["group"] + "-"), f"{name}: does not match its group")
        require(type(row["n"]) is int and row["n"] >= 0, f"{name}: n must be an int >= 0")
        expected = row["expected"]
        require(type(expected) is dict and expected, f"{name}: expected must be a non-empty object")
        require(all(kind(v) in VALUE_KINDS for v in expected.values()),
                f"{name}: unsupported expected value type")
        require(fields.setdefault(row["group"], set(expected)) == set(expected),
                f"{name}: fields differ within group {row['group']}")
        text, removed = compact_prompt(row["raw"])
        require(text == row["compact"], f"{name}: filter does not regenerate compact")
        require(removed == row["n"], f"{name}: filter removed {removed} blocks, n is {row['n']}")
        cases[name] = row
    return cases


def validate_rows(rows, cases):
    """Check typed fields, per-run uniqueness/completeness/pairing and tokens.

    Warm-up calls were excluded upstream, so every row is a measurement.
    Compact prompts that are not smaller than raw are kept and reported.
    Returns {run: [rows]} sorted by run.
    """
    require(rows, "no observations")
    runs = {}
    for row in rows:
        where = f"run {row.get('run')!r} position {row.get('position')!r}"
        require(set(row) == ROW_KEYS, f"{where}: keys {sorted(row)}")
        for key in ("run", "position", "input", "output", "ms"):
            require(type(row[key]) is int and row[key] > 0, f"{where}: {key} must be a positive int")
        require(type(row["mode"]) is str and row["mode"] in MODES, f"{where}: bad mode {row['mode']!r}")
        require(type(row["name"]) is str and row["name"] in cases, f"{where}: unknown case {row['name']!r}")
        expected, answer = cases[row["name"]]["expected"], row["answer"]
        require(type(answer) is dict and set(answer) == set(expected), f"{where}: answer fields differ")
        for key, value in expected.items():
            require(kind(answer[key]) == kind(value),
                    f"{where}: {key} must be {kind(value)}, got {kind(answer[key])}")
        runs.setdefault(row["run"], []).append(row)

    size = 2 * len(cases)
    slots = sorted((name, mode) for name in cases for mode in MODES)
    for run, items in runs.items():
        by_position = {r["position"]: r for r in items}
        require(len(items) == size and sorted(by_position) == list(range(1, size + 1)),
                f"run {run}: positions must be exactly 1..{size}")
        require(sorted((r["name"], r["mode"]) for r in items) == slots,
                f"run {run}: every case must appear once per mode")
        for first in range(1, size, 2):
            require(by_position[first]["name"] == by_position[first + 1]["name"],
                    f"run {run}: positions {first} and {first + 1} are not one pair")

    tokens = {}
    for row in rows:
        key = (row["name"], row["mode"])
        require(tokens.setdefault(key, row["input"]) == row["input"],
                f"{key}: input tokens differ between runs")
    for name, case in cases.items():
        if case["raw"] == case["compact"]:
            require(tokens[(name, "raw")] == tokens[(name, "compact")],
                    f"{name}: control input tokens differ")
    return dict(sorted(runs.items()))


# -------------------------------------------------------------- scoring

def mean(values):
    values = list(values)
    return sum(values) / len(values) if values else math.nan


def field_hits(answer, expected):
    return {key: same(answer[key], value) for key, value in expected.items()}


def mode_stats(rows, cases):
    hits = [field_hits(r["answer"], cases[r["name"]]["expected"]) for r in rows]
    return {
        "rows": len(rows),
        "exact": sum(all(h.values()) for h in hits),
        "correct": sum(sum(h.values()) for h in hits),
        "fields": sum(len(h) for h in hits),
        "ms": mean(r["ms"] for r in rows),
        "input": mean(r["input"] for r in rows),
        "output": mean(r["output"] for r in rows),
        "total": mean(r["input"] + r["output"] for r in rows),
    }


def false_positive_merges(rows, cases):
    """Rows answering merge=true where merge=false is expected."""
    return [r for r in rows
            if cases[r["name"]]["expected"].get(MERGE_FIELD) is False
            and r["answer"].get(MERGE_FIELD) is True]


def pairs(runs):
    """Yield (run, name, {mode: row}) for every pair."""
    for run, items in runs.items():
        grouped = {}
        for row in items:
            grouped.setdefault(row["name"], {})[row["mode"]] = row
        for name, pair in sorted(grouped.items()):
            yield run, name, pair


def field_changes(runs, cases):
    """(run, name, gained, lost): fields compact got right and raw missed, and vice versa."""
    changes = []
    for run, name, pair in pairs(runs):
        expected = cases[name]["expected"]
        raw = field_hits(pair["raw"]["answer"], expected)
        compact = field_hits(pair["compact"]["answer"], expected)
        gained = [k for k in expected if compact[k] and not raw[k]]
        lost = [k for k in expected if raw[k] and not compact[k]]
        if gained or lost:
            changes.append((run, name, gained, lost))
    return changes


def control_stats(runs, cases):
    """Identical-prompt pairs: answer agreement and first/second slot timing."""
    first, second, agree = [], [], 0
    for _, name, pair in pairs(runs):
        case = cases[name]
        if case["raw"] != case["compact"]:
            continue
        a, b = sorted(pair.values(), key=lambda r: r["position"])
        first.append(a["ms"])
        second.append(b["ms"])
        agree += all(same(a["answer"][k], b["answer"][k]) for k in case["expected"])
    return {"cases": sum(c["raw"] == c["compact"] for c in cases.values()),
            "pairs": len(first), "agree": agree,
            "first_ms": mean(first), "second_ms": mean(second)}


def percent_cut(raw, compact):
    return (raw - compact) / raw * 100 if raw else math.nan


def run_summary(items, cases):
    """One run: sums by mode, % reductions and paired correct-field changes."""
    sums = {mode: {key: sum(r[key] for r in items if r["mode"] == mode)
                   for key in ("input", "output", "ms")} for mode in MODES}
    deltas = []
    for _, name, pair in pairs({None: items}):
        expected = cases[name]["expected"]
        score = {m: sum(field_hits(pair[m]["answer"], expected).values()) for m in MODES}
        deltas.append(score["compact"] - score["raw"])
    return {**sums,
            "input_cut": percent_cut(sums["raw"]["input"], sums["compact"]["input"]),
            "time_cut": percent_cut(sums["raw"]["ms"], sums["compact"]["ms"]),
            "improved": sum(d > 0 for d in deltas),
            "regressed": sum(d < 0 for d in deltas),
            "unchanged": sum(d == 0 for d in deltas)}


def flipped_pairs(first, second):
    """Number of pairs whose raw/compact order differs between two runs."""
    def raw_first(items):
        pos = {(r["name"], r["mode"]): r["position"] for r in items}
        return {name: pos[(name, "raw")] < pos[(name, "compact")] for name, _ in pos}
    a, b = raw_first(first), raw_first(second)
    return sum(a[name] != b.get(name) for name in a)


def report(cases, rows, runs):
    groups = ", ".join(sorted({c["group"] for c in cases.values()}))
    out = [
        f"cases {len(cases)} ({groups}), runs {len(runs)}, observations {len(rows)}; "
        "warm-up excluded upstream, every row scored",
        f"filter: {len(cases)}/{len(cases)} compact prompts regenerated from raw, "
        f"{sum(c['n'] for c in cases.values())} noise/repeat blocks removed",
        f"{'run':<5}{'mode':<9}{'rows':>5}{'exact':>7}{'fields':>9}"
        f"{'avg_ms':>9}{'avg_in':>9}{'avg_out':>9}{'avg_total':>11}",
    ]
    for label, items in [(str(run), items) for run, items in runs.items()] + [("all", rows)]:
        for mode in MODES:
            s = mode_stats([r for r in items if r["mode"] == mode], cases)
            ratio = f"{s['correct']}/{s['fields']}"
            out.append(f"{label:<5}{mode:<9}{s['rows']:>5}{s['exact']:>7}{ratio:>9}"
                       f"{s['ms']:>9.1f}{s['input']:>9.1f}{s['output']:>9.1f}{s['total']:>11.1f}")

    for run, items in runs.items():
        s = run_summary(items, cases)
        raw, com = s["raw"], s["compact"]
        out.append(f"run {run} sums raw/compact: input {raw['input']}/{com['input']}, "
                   f"output {raw['output']}/{com['output']}, "
                   f"total {raw['input'] + raw['output']}/{com['input'] + com['output']}, "
                   f"wall ms {raw['ms']}/{com['ms']}")
        out.append(f"run {run} input reduction {s['input_cut']:.1f}%, time reduction "
                   f"{s['time_cut']:.1f}%; pairs by correct fields: improved {s['improved']}, "
                   f"regressed {s['regressed']}, unchanged {s['unchanged']}")

    all_pairs = list(pairs(runs))
    raw_first = sum(p["raw"]["position"] < p["compact"]["position"] for _, _, p in all_pairs)
    out.append(f"order: raw first in {raw_first}/{len(all_pairs)} pairs")
    if len(runs) == 2:
        out.append(f"opposite order between runs: "
                   f"{flipped_pairs(*runs.values())}/{len(cases)} pairs")
    for mode in MODES:
        hits = false_positive_merges([r for r in rows if r["mode"] == mode], cases)
        where = ", ".join(f"{r['name']} run {r['run']}" for r in hits) or "none"
        out.append(f"false-positive merge [{mode}]: {len(hits)} ({where})")
    changes = field_changes(runs, cases)
    out.append(f"gained/lost fields, compact vs raw: {len(changes)} pair(s)")
    for run, name, gained, lost in changes:
        out.append(f"  run {run} {name}: gained {', '.join(gained) or '-'}; "
                   f"lost {', '.join(lost) or '-'}")
    c = control_stats(runs, cases)
    out.append(f"controls (raw == compact): {c['cases']} cases, {c['pairs']} pairs, "
               f"answers agree {c['agree']}/{c['pairs']}, "
               f"avg ms first slot {c['first_ms']:.1f} vs second {c['second_ms']:.1f}")
    return out


def main(data_dir=DATA_DIR):
    data_dir = Path(data_dir)
    cases = validate_cases(load_jsonl(data_dir / "cases.jsonl"))
    rows = load_jsonl(data_dir / "observations.jsonl")
    runs = validate_rows(rows, cases)
    print("\n".join(report(cases, rows, runs)))
    return 0


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Re-score the context-quality example offline.")
    parser.add_argument("--extended", action="store_true", help="use data/extended")
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = parse_args()
    try:
        sys.exit(main(EXTENDED_DIR if args.extended else DATA_DIR))
    except (OSError, ValueError) as exc:
        print(f"validation failed: {exc}", file=sys.stderr)
        sys.exit(1)
