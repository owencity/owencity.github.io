import contextlib
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path

import benchmark as bm

HEAD = "records are chronological"
Q = "질문: answer"
H = "[H0] " + bm.NOISE["H"]
L = "[L1] " + bm.NOISE["L"]


def lines(*parts):
    return "\n".join(parts)


CONTROL_RAW = lines(HEAD, "[E1] same", Q)
TREATED_RAW = lines(HEAD, "[E1] ok", H, Q)
TOKENS = {("tests-1", "raw"): 10, ("tests-1", "compact"): 10,
          ("approval-1", "raw"): 20, ("approval-1", "compact"): 15}


def make_cases():
    return [
        {"name": "tests-1", "group": "tests", "n": 0, "raw": CONTROL_RAW,
         "compact": CONTROL_RAW, "expected": {"passed": 1, "error": "NONE"}},
        {"name": "approval-1", "group": "approval", "n": 1, "raw": TREATED_RAW,
         "compact": lines(HEAD, "[E1] ok", Q), "expected": {"head": "C1", "merge": False}},
    ]


def row(run, position, name, mode, ms, answer):
    return {"run": run, "position": position, "name": name, "mode": mode,
            "input": TOKENS[(name, mode)], "output": 5, "ms": ms, "answer": dict(answer)}


def make_rows():
    t = {"passed": 1, "error": "NONE"}
    fp, ok = {"head": "C1", "merge": True}, {"head": "C1", "merge": False}
    return [
        row(1, 1, "tests-1", "raw", 300, t), row(1, 2, "tests-1", "compact", 100, t),
        row(1, 3, "approval-1", "compact", 200, ok), row(1, 4, "approval-1", "raw", 400, fp),
        row(2, 1, "tests-1", "compact", 500, t), row(2, 2, "tests-1", "raw", 100, t),
        row(2, 3, "approval-1", "raw", 400, fp), row(2, 4, "approval-1", "compact", 200, ok),
    ]


class FilterTests(unittest.TestCase):
    def check(self, raw, expected, removed):
        self.assertEqual(bm.compact_prompt(raw), (expected, removed))

    def test_dataset_compact_is_regenerated(self):
        for case in bm.load_jsonl(bm.DATA_DIR / "cases.jsonl"):
            with self.subTest(case=case["name"]):
                self.check(case["raw"], case["compact"], case["n"])

    def test_removes_exact_noise_and_retransmissions(self):
        self.check(lines(HEAD, "[E1] a", H, L, "[E1] a", Q), lines(HEAD, "[E1] a", Q), 3)

    def test_multiline_repeat_is_deduplicated(self):
        block = ["[E2] 1 def f(x):", "2     return x"]
        self.check(lines(*block, H, *block, Q), lines(*block, Q), 2)

    def test_reordered_repeat_is_retained(self):
        raw = lines("[E1] a", "[E2] fix", "[E1] a", Q)
        self.check(raw, raw, 0)

    def test_repeat_after_question_is_retained(self):
        raw = lines("[E1] a", Q, "[E1] a")
        self.check(raw, raw, 0)

    def test_conflicting_payload_falls_back_to_raw(self):
        for raw in (lines("[E1] a", H, "[E1] b", Q),
                    lines("[E1] 1 x", "2 y", "[E1] 1 x", "2 z", Q),
                    lines("[E1] a", "[E2] b", "[E1] c", Q)):
            with self.subTest(raw=raw):
                self.check(raw, raw, 0)

    def test_near_miss_noise_and_unknown_lines_are_kept(self):
        raw = lines(HEAD, H + " ", "[L1] " + bm.NOISE["H"], "[H2] " + bm.NOISE["H"],
                    "detail", "[X1] other", Q, "trailer", "")
        self.check(raw, raw, 0)

    def test_code_fence_content_is_not_parsed(self):
        raw = lines("[E1] code:", "```", H, "[E1] code:", "```", Q)
        self.check(raw, raw, 0)
        self.check(lines("```", H, "```", H, Q), lines("```", H, "```", Q), 1)

    def test_fence_with_language_is_supported(self):
        raw = lines("[E1] code:", "```python", H, "```", H, Q)
        self.check(raw, lines("[E1] code:", "```python", H, "```", Q), 1)

    def test_unsupported_delimiters_fall_back_to_raw(self):
        for raw in (
            lines("````", "```", H, "```", "````", Q),  # 4-backtick outer fence
            lines("```", H),                              # unclosed
            lines("[E1] ```", H, Q),                      # inline triple
            lines("[E1] `x`", H, Q),                      # inline single
            lines("[E1] a", "~~~", H, "~~~", Q),          # tilde fence
            lines("```", "````", "```", H, Q),            # 4 backticks inside
            lines("```", "```js", H, "```", "```", Q),    # nested opener
            lines("  ```", H, "  ```", Q),                # indented fence
            lines("```python ", H, "```", Q),             # trailing space
        ):
            with self.subTest(raw=raw):
                self.check(raw, raw, 0)

    def test_empty_and_question_only(self):
        self.check("", "", 0)
        self.check(Q, Q, 0)


class LoadTests(unittest.TestCase):
    def load(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.jsonl"
            path.write_text(text, encoding="utf-8")
            return bm.load_jsonl(path)

    def test_reads_objects(self):
        self.assertEqual(self.load('{"a": 1}\n{"b": [2]}\n'), [{"a": 1}, {"b": [2]}])

    def test_rejects_malformed_lines(self):
        for text in ('{"a": 1, "a": 2}\n', '{"a": NaN}\n', '{"a": 1}\n\n',
                     '[1]\n', '{"a": \n'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.load(text)


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.cases = bm.validate_cases(make_cases())

    def test_fixture_is_valid(self):
        self.assertEqual(list(bm.validate_rows(make_rows(), self.cases)), [1, 2])

    def test_rejects_bad_rows(self):
        mutations = {
            "bool for int": lambda r: r[0]["answer"].update(passed=True),
            "int for bool": lambda r: r[3]["answer"].update(merge=0),
            "float ms": lambda r: r[0].update(ms=300.0),
            "zero tokens": lambda r: r[0].update(output=0),
            "extra field": lambda r: r[0].update(extra=1),
            "missing answer field": lambda r: r[0]["answer"].pop("error"),
            "unknown mode": lambda r: r[0].update(mode="Raw"),
            "unknown case": lambda r: r[0].update(name="tests-9"),
            "missing row": lambda r: r.pop(),
            "duplicate row": lambda r: r.append(dict(r[0])),
            "duplicate position": lambda r: r[1].update(position=1),
            "split pair": lambda r: (r[1].update(position=3), r[2].update(position=2)),
            "token drift": lambda r: r[5].update(input=11),
            "control tokens differ": lambda r: (r[1].update(input=11), r[4].update(input=11)),
        }
        for label, mutate in mutations.items():
            rows = make_rows()
            mutate(rows)
            with self.subTest(label), self.assertRaises(ValueError):
                bm.validate_rows(rows, self.cases)

    def test_rejects_bad_cases(self):
        mutations = {
            "filter mismatch": lambda c: c[1].update(compact=TREATED_RAW),
            "wrong n": lambda c: c[1].update(n=2),
            "bool n": lambda c: c[0].update(n=False),
            "duplicate name": lambda c: c.append(copy.deepcopy(c[0])),
            "group mismatch": lambda c: c[0].update(group="review"),
            "float expected": lambda c: c[0]["expected"].update(passed=1.0),
            "missing key": lambda c: c[0].pop("expected"),
            "group fields differ": lambda c: c.append(dict(c[0], name="tests-2", expected={"passed": 1})),
            "empty": lambda c: c.clear(),
        }
        for label, mutate in mutations.items():
            cases = make_cases()
            mutate(cases)
            with self.subTest(label), self.assertRaises(ValueError):
                bm.validate_cases(cases)


class ScoringTests(unittest.TestCase):
    def setUp(self):
        self.cases = bm.validate_cases(make_cases())
        self.rows = make_rows()
        self.runs = bm.validate_rows(self.rows, self.cases)

    def by_mode(self, mode):
        return [r for r in self.rows if r["mode"] == mode]

    def test_strict_typed_equality(self):
        self.assertFalse(bm.same(True, 1))
        self.assertFalse(bm.same(1, 1.0))
        self.assertFalse(bm.same([1], [True]))
        self.assertFalse(bm.same([2, 3], [3, 2]))
        self.assertTrue(bm.same([2, 3], [2, 3]))

    def test_mode_stats(self):
        self.assertEqual(bm.mode_stats(self.by_mode("raw"), self.cases),
                         {"rows": 4, "exact": 2, "correct": 6, "fields": 8,
                          "ms": 300, "input": 15, "output": 5, "total": 20})
        s = bm.mode_stats(self.by_mode("compact"), self.cases)
        self.assertEqual((s["exact"], s["correct"], s["ms"], s["input"], s["total"]),
                         (4, 8, 250, 12.5, 17.5))

    def test_false_positive_merge(self):
        hits = bm.false_positive_merges(self.rows, self.cases)
        self.assertEqual([(r["run"], r["mode"]) for r in hits], [(1, "raw"), (2, "raw")])

    def test_gained_and_lost_fields(self):
        self.assertEqual(bm.field_changes(self.runs, self.cases),
                         [(1, "approval-1", ["merge"], []), (2, "approval-1", ["merge"], [])])
        rows = make_rows()
        rows[2]["answer"]["head"] = "C0"
        runs = bm.validate_rows(rows, self.cases)
        self.assertEqual(bm.field_changes(runs, self.cases)[0],
                         (1, "approval-1", ["merge"], ["head"]))

    def test_controls(self):
        self.assertEqual(bm.control_stats(self.runs, self.cases),
                         {"cases": 1, "pairs": 2, "agree": 2, "first_ms": 400, "second_ms": 100})
        rows = make_rows()
        rows[1]["answer"]["passed"] = 2
        self.assertEqual(bm.control_stats(bm.validate_rows(rows, self.cases), self.cases)["agree"], 1)

    def test_run_summary(self):
        s = bm.run_summary(self.runs[1], self.cases)
        self.assertEqual((s["raw"], s["compact"]),
                         ({"input": 30, "output": 10, "ms": 700},
                          {"input": 25, "output": 10, "ms": 300}))
        self.assertAlmostEqual(s["input_cut"], 100 * 5 / 30)
        self.assertAlmostEqual(s["time_cut"], 100 * 400 / 700)
        self.assertEqual((s["improved"], s["regressed"], s["unchanged"]), (1, 0, 1))

    def test_larger_compact_is_kept_and_reported(self):
        rows = make_rows()
        rows[2]["input"] = rows[7]["input"] = 25  # compact larger than raw (20)
        runs = bm.validate_rows(rows, self.cases)
        s = bm.run_summary(runs[1], self.cases)
        self.assertAlmostEqual(s["input_cut"], 100 * -5 / 30)
        self.assertEqual(s["improved"] + s["regressed"] + s["unchanged"], len(self.cases))

    def test_flipped_pairs(self):
        self.assertEqual(bm.flipped_pairs(self.runs[1], self.runs[2]), 2)
        repeated = [dict(r, run=2) for r in self.runs[1]]
        self.assertEqual(bm.flipped_pairs(self.runs[1], repeated), 0)

    def test_extended_flag(self):
        self.assertTrue(bm.parse_args(["--extended"]).extended)
        self.assertFalse(bm.parse_args([]).extended)
        self.assertEqual(bm.EXTENDED_DIR, bm.DATA_DIR / "extended")

    def test_dataset_review4_and_merge_findings(self):
        cases = bm.validate_cases(bm.load_jsonl(bm.DATA_DIR / "cases.jsonl"))
        rows = bm.load_jsonl(bm.DATA_DIR / "observations.jsonl")
        runs = bm.validate_rows(rows, cases)
        review4 = [c for c in bm.field_changes(runs, cases) if c[1] == "review-4"]
        self.assertEqual([c[2:] for c in review4], [(["actual"], ["expected"])] * len(runs))
        for mode in bm.MODES:
            hits = bm.false_positive_merges([r for r in rows if r["mode"] == mode], cases)
            self.assertTrue(hits, mode)


class ShippedDataTests(unittest.TestCase):
    """Design checks for the shipped datasets only; the generic scorer stays size-agnostic."""

    def load(self, data_dir):
        cases = bm.validate_cases(bm.load_jsonl(data_dir / "cases.jsonl"))
        return cases, bm.validate_rows(bm.load_jsonl(data_dir / "observations.jsonl"), cases)

    def check_coverage_and_order(self, data_dir):
        cases, runs = self.load(data_dir)
        for run, items in runs.items():
            self.assertEqual({(r["name"], r["mode"]) for r in items},
                             {(n, m) for n in cases for m in bm.MODES}, f"run {run}")
        if len(runs) == 2:
            self.assertEqual(bm.flipped_pairs(*runs.values()), len(cases),
                             "run 2 must use the opposite order of run 1 for every pair")
        return runs

    def test_shipped_example_has_two_opposite_order_runs(self):
        self.assertEqual(len(self.check_coverage_and_order(bm.DATA_DIR)), 2)

    def test_extended_coverage_and_order(self):
        if not (bm.EXTENDED_DIR / "observations.jsonl").exists():
            self.skipTest("data/extended not present")
        self.assertIn(len(self.check_coverage_and_order(bm.EXTENDED_DIR)), (1, 2))


class MainTests(unittest.TestCase):
    def run_main(self, data_dir=bm.DATA_DIR):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(bm.main(data_dir), 0)
        return out.getvalue()

    def test_runs_on_dataset(self):
        text = self.run_main()
        for label in ("filter:", "input reduction", "improved", "opposite order between runs",
                      "false-positive merge [raw]", "gained/lost", "controls"):
            self.assertIn(label, text)

    def test_report_uses_data_not_constants(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, items in (("cases", make_cases()), ("observations", make_rows())):
                Path(tmp, f"{name}.jsonl").write_text(
                    "".join(json.dumps(i, ensure_ascii=False) + "\n" for i in items), encoding="utf-8")
            text = self.run_main(tmp)
        self.assertIn("runs 2, observations 8", text)
        self.assertIn("false-positive merge [raw]: 2", text)
        self.assertIn("1 cases, 2 pairs, answers agree 2/2, avg ms first slot 400.0 vs second 100.0", text)
        self.assertIn("run 1 sums raw/compact: input 30/25, output 10/10, total 40/35, wall ms 700/300", text)
        self.assertIn("improved 1, regressed 0, unchanged 1", text)
        self.assertIn("opposite order between runs: 2/2 pairs", text)


if __name__ == "__main__":
    unittest.main()
