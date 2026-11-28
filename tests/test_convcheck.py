"""Unit tests.  Run with: python3 -m unittest discover -s tests -v"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from convcheck.cli import main  # noqa: E402
from convcheck.engine import compute  # noqa: E402
from convcheck.expected import compare_expected, load_expected  # noqa: E402
from convcheck.spec import SpecError, load_spec  # noqa: E402

EXAMPLE = ROOT / "examples" / "collector_upgrade.json"
GOLDEN = ROOT / "examples" / "collector_upgrade.expected.json"


def base_spec(**overrides):
    spec = {
        "old_version": "old-1",
        "new_version": "new-2",
        "polls": 3,
        "fields": [
            {
                "key": "timeout",
                "type": "integer",
                "old": {"wire": "timeout", "default": 10},
                "new": {"wire": "request_timeout", "default": 5},
            }
        ],
        "instances": [
            {"id": "i1", "start": "old", "switch_poll": 2, "config": {"timeout": 30}},
        ],
        "rules": [
            {"id": "r1", "field": "timeout", "op": ">", "threshold": 20},
        ],
    }
    spec.update(overrides)
    return spec


def load(raw):
    return load_spec(json.dumps(raw, ensure_ascii=False))


class SpecValidationTests(unittest.TestCase):
    def test_missing_default_is_an_error(self):
        raw = base_spec()
        del raw["fields"][0]["old"]["default"]
        spec, issues = load(raw)
        self.assertIsNone(spec)
        self.assertTrue(any(i.code == "missing_default" and i.level == "error" for i in issues))

    def test_unknown_config_key_is_an_error_with_suggestion(self):
        raw = base_spec()
        raw["instances"][0]["config"] = {"tmeout": 30}
        spec, issues = load(raw)
        self.assertIsNone(spec)
        error = next(i for i in issues if i.code == "unknown_config_key")
        self.assertIn("timeout", error.message)

    def test_duplicate_json_keys_rejected(self):
        text = '{"old_version":"a","new_version":"b","polls":1,"fields":[],"instances":[],"rules":[],"polls":2}'
        with self.assertRaises(SpecError) as caught:
            load_spec(text)
        self.assertIn("polls", str(caught.exception))

    def test_ambiguous_wire_between_fields_is_an_error(self):
        raw = base_spec()
        raw["fields"].append(
            {
                "key": "other",
                "type": "integer",
                "old": {"wire": "timeout", "default": 1},
                "new": {"wire": "other_new", "default": 1},
            }
        )
        spec, issues = load(raw)
        self.assertIsNone(spec)
        self.assertTrue(any(i.code == "ambiguous_wire" for i in issues))

    def test_bool_is_not_an_integer(self):
        raw = base_spec()
        raw["instances"][0]["config"] = {"timeout": True}
        spec, issues = load(raw)
        self.assertIsNone(spec)
        self.assertTrue(any(i.code == "invalid_config_value" for i in issues))

    def test_rule_threshold_type_mismatch(self):
        raw = base_spec()
        raw["rules"][0]["threshold"] = "twenty"
        spec, issues = load(raw)
        self.assertIsNone(spec)
        self.assertTrue(any(i.code == "bad_threshold" for i in issues))

    def test_numeric_op_on_string_field_rejected(self):
        raw = base_spec()
        raw["fields"] = [
            {"key": "mode", "type": "string",
             "old": {"wire": "mode", "default": "auto"},
             "new": {"wire": "mode", "default": "auto"}}
        ]
        raw["instances"][0]["config"] = {}
        raw["rules"] = [{"id": "r", "field": "mode", "op": ">", "threshold": "x"}]
        spec, issues = load(raw)
        self.assertIsNone(spec)
        self.assertTrue(any(i.code == "bad_threshold" for i in issues))

    def test_switch_poll_before_two_for_old_start(self):
        raw = base_spec()
        raw["instances"][0]["switch_poll"] = 1
        spec, issues = load(raw)
        self.assertIsNone(spec)
        self.assertTrue(any(i.code == "bad_switch_poll" for i in issues))

    def test_switch_poll_beyond_window_warns_but_validates(self):
        raw = base_spec(polls=3)
        raw["instances"][0]["switch_poll"] = 9
        spec, issues = load(raw)
        self.assertIsNotNone(spec)
        self.assertTrue(any(i.code == "never_switches" and i.level == "warning" for i in issues))

    def test_unknown_top_level_key_warns(self):
        raw = base_spec()
        raw["poll"] = 5  # typo for polls would already fail; this is a stray key
        spec, issues = load(raw)
        self.assertIsNotNone(spec)
        self.assertTrue(any(i.code == "unknown_key" for i in issues))


class EngineTests(unittest.TestCase):
    def test_old_key_ignored_after_rename(self):
        spec, issues = load(base_spec())
        self.assertIsNotNone(spec)
        result = compute(spec, issues)
        run = result.run_for("i1")
        self.assertIsNotNone(run)
        change = next(f for f in run.field_diffs if f.field_key == "timeout")
        self.assertTrue(change.changed)
        self.assertEqual(change.cause, "ignored_after_rename")
        self.assertEqual(change.new_reading.value, 5)
        self.assertEqual(change.new_reading.source, "ignored_other_wire")

    def test_verdict_flags_flip_for_old_starting_instance(self):
        spec, issues = load(base_spec())
        result = compute(spec, issues)
        verdict = result.rule_verdicts[0]
        self.assertEqual(verdict.verdict, "not_comparable")
        self.assertEqual(verdict.flip_in_window, ("i1",))

    def test_new_starting_instance_is_not_a_flip(self):
        raw = base_spec()
        raw["instances"] = [{"id": "i2", "start": "new", "config": {"request_timeout": 30}}]
        spec, issues = load(raw)
        result = compute(spec, issues)
        verdict = result.rule_verdicts[0]
        self.assertEqual(verdict.flip_in_window, ())
        self.assertEqual(verdict.new_only_changed, ("i2",))
        # A new-only mismatch is a rollback risk, not an on-line
        # comparability failure; the field is still only renamed.
        self.assertEqual(verdict.verdict, "comparable_via_mapping")

    def test_pure_rename_is_comparable_via_mapping(self):
        raw = base_spec()
        raw["fields"][0]["new"]["default"] = 10  # only renamed, default unchanged
        raw["instances"] = [
            {"id": "a", "start": "old", "switch_poll": 2,
             "config": {"timeout": 30, "request_timeout": 30}},
        ]
        spec, issues = load(raw)
        result = compute(spec, issues)
        verdict = result.rule_verdicts[0]
        self.assertEqual(verdict.verdict, "comparable_via_mapping")
        self.assertTrue(verdict.requires_mapping)
        self.assertEqual(verdict.flip_in_window, ())

    def test_unmigrated_config_makes_rule_not_comparable(self):
        spec, issues = load(base_spec())
        result = compute(spec, issues)
        verdict = result.rule_verdicts[0]
        self.assertEqual(verdict.verdict, "not_comparable")
        self.assertEqual(verdict.flip_in_window, ("i1",))

    def test_default_change_reported_only_for_unconfigured(self):
        raw = base_spec()
        raw["instances"] = [
            {"id": "configured", "start": "old", "switch_poll": 2, "config": {"request_timeout": 30}},
            {"id": "unconfigured", "start": "old", "switch_poll": 2},
        ]
        spec, issues = load(raw)
        result = compute(spec, issues)
        self.assertEqual(len(result.default_changes), 1)
        report = result.default_changes[0]
        self.assertEqual(report.unconfigured_instances, ("unconfigured",))
        self.assertFalse(report.all_configured)

    def test_default_change_absent_when_all_configured(self):
        raw = base_spec()
        raw["instances"] = [
            {"id": "i1", "start": "old", "switch_poll": 2, "config": {"request_timeout": 30}}
        ]
        spec, issues = load(raw)
        result = compute(spec, issues)
        self.assertEqual(result.default_changes, ())

    def test_dual_write_with_conflicting_values_warns(self):
        raw = base_spec()
        raw["instances"][0]["config"] = {"timeout": 30, "request_timeout": 31}
        spec, issues = load(raw)
        self.assertIsNotNone(spec)
        self.assertTrue(any(i.code == "dual_write_mismatch" for i in issues))

    def test_dual_write_matching_values_is_silent(self):
        raw = base_spec()
        raw["instances"][0]["config"] = {"timeout": 30, "request_timeout": 30}
        spec, issues = load(raw)
        self.assertIsNotNone(spec)
        self.assertFalse(any(i.code == "dual_write_mismatch" for i in issues))
        run = compute(spec, issues).run_for("i1")
        self.assertFalse(next(f for f in run.field_diffs if f.field_key == "timeout").changed)

    def test_evaluate_rule_missing_value_is_unevaluable(self):
        raw = base_spec()
        raw["fields"][0]["old"]["default"] = None
        raw["fields"][0]["new"]["default"] = None
        raw["instances"] = [{"id": "i", "start": "old", "switch_poll": 2}]
        spec, issues = load(raw)
        result = compute(spec, issues)
        run = result.run_for("i")
        self.assertEqual(run.old_snapshot.alerts["r1"].status, "unevaluable")
        self.assertEqual(run.new_snapshot.alerts["r1"].status, "unevaluable")

    def test_replay_is_deterministic(self):
        text = EXAMPLE.read_text(encoding="utf-8")
        spec1, _ = load_spec(text)
        spec2, _ = load_spec(text)
        self.assertEqual(compute(spec1).to_json(), compute(spec2).to_json())

    def test_timeline_switches_at_switch_poll(self):
        spec, issues = load(base_spec())
        run = compute(spec, issues).run_for("i1")
        self.assertEqual([p.poll for p in run.timeline], [1, 2, 3])
        self.assertEqual([p.version for p in run.timeline], ["old", "new", "new"])

    def test_instance_never_switching_has_no_flip(self):
        raw = base_spec(polls=3)
        raw["instances"][0]["switch_poll"] = 9
        spec, issues = load(raw)
        result = compute(spec, issues)
        verdict = result.rule_verdicts[0]
        self.assertEqual(verdict.verdict, "unknown")
        self.assertEqual(verdict.flip_in_window, ())


class GoldenTests(unittest.TestCase):
    def test_example_matches_golden(self):
        spec, issues = load_spec(EXAMPLE.read_text(encoding="utf-8"))
        self.assertIsNotNone(spec)
        result = compute(spec, issues)
        mismatches = compare_expected(result, load_expected(GOLDEN.read_text(encoding="utf-8")))
        self.assertEqual(mismatches, [])

    def test_corrupted_golden_is_detected(self):
        spec, issues = load_spec(EXAMPLE.read_text(encoding="utf-8"))
        result = compute(spec, issues)
        golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
        golden["A-old-then-lag"]["3"]["alerts"]["slow_poll"] = "fire"
        mismatches = compare_expected(result, load_expected(json.dumps(golden)))
        self.assertEqual(len(mismatches), 1)
        self.assertEqual(mismatches[0].target, "slow_poll")

    def test_extra_payload_key_in_expected_is_reported(self):
        spec, issues = load_spec(EXAMPLE.read_text(encoding="utf-8"))
        result = compute(spec, issues)
        golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
        golden["E-defaults-only"]["1"]["payload"]["nonexistent"] = 1
        mismatches = compare_expected(result, load_expected(json.dumps(golden)))
        self.assertTrue(any(m.kind == "payload_missing" and m.target == "nonexistent" for m in mismatches))


class CliTests(unittest.TestCase):
    def test_exit_0_on_clean_golden(self):
        import contextlib
        import io

        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = main([str(EXAMPLE), "--expected", str(GOLDEN), "--format", "text"])
        self.assertEqual(code, 0)

    def test_exit_1_on_mismatch(self):
        import contextlib
        import io
        import tempfile

        golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
        golden["A-old-then-lag"]["3"]["alerts"]["slow_poll"] = "fire"
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as handle:
            json.dump(golden, handle, ensure_ascii=False)
            path = handle.name
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = main([str(EXAMPLE), "--expected", path, "--format", "text"])
        Path(path).unlink()
        self.assertEqual(code, 1)

    def test_exit_2_on_invalid_spec(self):
        import contextlib
        import io
        import tempfile

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as handle:
            handle.write("{not json")
            path = handle.name
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = main([path])
        Path(path).unlink()
        self.assertEqual(code, 2)
        self.assertIn("JSON", err.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
