# -*- coding: utf-8 -*-
from __future__ import annotations

import unittest

from self_improvement import parse_improvement_suggestions
from improvement_verification import (
    parse_model_change_proposals,
    revalidate_suggestion_before_patch,
    verify_model_finding_verdicts,
    verify_suggestion_against_source,
    verify_suggestions_against_source,
)


class ImprovementVerificationTests(unittest.TestCase):
    def setUp(self):
        self.source = (
            "def load_value(value):\n"
            "    if value is None:\n"
            "        return None\n"
            "    return value.strip()\n"
        )
        self.suggestion = {
            "title": "Handle non-string values",
            "problem": "A non-string input can raise AttributeError.",
            "location": "sample.py.load_value",
            "current": "    return value.strip()",
            "proposed": "    return value.strip() if isinstance(value, str) else value",
            "benefit": "Avoids an AttributeError for unsupported input types.",
            "failure_scenario": "Calling load_value(7) reaches int.strip and raises AttributeError.",
            "test_strategy": "Add a regression test asserting load_value(7) does not raise.",
            "line_start": "4",
            "line_end": "4",
        }

    def test_stage_one_parser_accepts_evidence_without_proposed_code(self):
        response = (
            '{"suggestions":[{"title":"Missing guard","category":"bug",'
            '"location":"sample.py.load_value","line_start":4,"line_end":4,'
            '"problem":"The method can call strip on a non-string value.",'
            '"current":"    return value.strip()",'
            '"failure_scenario":"Calling load_value(7) raises AttributeError.",'
            '"test_strategy":"Add a regression test with an integer input."}]}'
        )
        items = parse_improvement_suggestions(response)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["proposed"], "")
        self.assertEqual(items[0]["test_strategy"], "Add a regression test with an integer input.")

    def test_stage_one_verifies_problem_before_any_proposed_change_exists(self):
        candidate = dict(self.suggestion)
        candidate.pop("proposed")
        candidate.pop("benefit")
        result = verify_suggestion_against_source(
            candidate, self.source, "sample.py", require_proposal=False,
        )
        self.assertTrue(result["verified"], result)
        self.assertIn("Проблема подтверждена", result["reason"])

    def test_independent_reviewer_must_confirm_exact_source_evidence(self):
        candidate = dict(self.suggestion)
        candidate.pop("proposed")
        candidate.pop("benefit")
        accepted, rejected = verify_suggestion_against_source(
            candidate, self.source, "sample.py", require_proposal=False,
        ), []
        self.assertTrue(accepted["verified"], accepted)
        response = (
            '{"verdicts":[{"index":1,"confirmed":true,'
            '"reason":"The function invokes strip without checking the input type.",'
            '"evidence":"    return value.strip()"}]}'
        )
        verified, failures = verify_model_finding_verdicts(response, [candidate])
        self.assertEqual(len(verified), 1)
        self.assertEqual(failures, [])

    def test_independent_reviewer_rejects_mismatched_evidence_or_boolean_strings(self):
        candidate = dict(self.suggestion)
        candidate.pop("proposed")
        candidate.pop("benefit")
        response = (
            '{"verdicts":[{"index":1,"confirmed":"true",'
            '"reason":"The code may fail for integer input.",'
            '"evidence":"    return value.strip()"}]}'
        )
        verified, failures = verify_model_finding_verdicts(response, [candidate])
        self.assertEqual(verified, [])
        self.assertEqual(len(failures), 1)
        response = (
            '{"verdicts":[{"index":1,"confirmed":true,'
            '"reason":"The code may fail for integer input.",'
            '"evidence":"return something else"}]}'
        )
        verified, failures = verify_model_finding_verdicts(response, [candidate])
        self.assertEqual(verified, [])
        self.assertEqual(len(failures), 1)

    def test_second_stage_change_parser_accepts_only_indexed_code_and_benefit(self):
        response = (
            "Результат:\\n"
            '{"changes":[{"index":1,"proposed":"    return value.strip() if isinstance(value, str) else value",'
            '"benefit":"Avoids AttributeError."},{"index":9,"proposed":"x = 1","benefit":"bad"}]}'
        )
        parsed = parse_model_change_proposals(response, 1)
        self.assertEqual(set(parsed), {1})
        self.assertIn("isinstance", parsed[1]["proposed"])

    def test_second_stage_change_parser_rejects_non_json_and_missing_benefit(self):
        with self.assertRaises(ValueError):
            parse_model_change_proposals("No changes were made.", 1)
        self.assertEqual(
            parse_model_change_proposals(
                '{"changes":[{"index":1,"proposed":"return None"}]}', 1,
            ),
            {},
        )

    def test_accepts_exact_current_code_and_parseable_replacement(self):
        result = verify_suggestion_against_source(self.suggestion, self.source, "sample.py")
        self.assertTrue(result["verified"], result)
        self.assertEqual(result["line_start"], 4)
        self.assertEqual(result["line_end"], 4)
        self.assertIn("корректность", result["reason"])

    def test_rejects_claim_about_code_that_is_not_in_the_current_file(self):
        item = dict(self.suggestion, current="The feature mixins are not defined in the snippet.")
        result = verify_suggestion_against_source(item, self.source, "sample.py")
        self.assertFalse(result["verified"])
        self.assertIn("не найден", result["reason"])

    def test_rejects_wrong_location_even_when_fragment_exists(self):
        item = dict(self.suggestion, location="sample.py.missing_function")
        result = verify_suggestion_against_source(item, self.source, "sample.py")
        self.assertFalse(result["verified"])
        self.assertIn("не найден", result["reason"])

    def test_rejects_suggestion_without_reproducible_failure_and_test_plan(self):
        item = dict(self.suggestion, failure_scenario="", test_strategy="")
        result = verify_suggestion_against_source(item, self.source, "sample.py")
        self.assertFalse(result["verified"])
        self.assertIn("failure_scenario", result["reason"])
        self.assertIn("test_strategy", result["reason"])

    def test_rejects_suggestion_that_does_not_change_the_code(self):
        item = dict(self.suggestion, proposed=self.suggestion["current"])
        result = verify_suggestion_against_source(item, self.source, "sample.py")
        self.assertFalse(result["verified"])
        self.assertIn("не отличается", result["reason"])

    def test_rejects_replacement_that_breaks_python_syntax(self):
        item = dict(self.suggestion, proposed="    return (")
        result = verify_suggestion_against_source(item, self.source, "sample.py")
        self.assertFalse(result["verified"])
        self.assertIn("корректный Python-код", result["reason"])

    def test_rejects_stale_line_numbers(self):
        item = dict(self.suggestion, line_start="99")
        result = verify_suggestion_against_source(item, self.source, "sample.py")
        self.assertFalse(result["verified"])
        self.assertIn("не совпадает", result["reason"])

    def test_only_verified_suggestions_are_returned(self):
        invalid = dict(self.suggestion, title="Invented", current="missing code")
        accepted, report = verify_suggestions_against_source(
            [self.suggestion, invalid], self.source, "sample.py",
        )
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0]["verification_status"], "verified")
        self.assertEqual(report["checked"], 2)
        self.assertEqual(report["accepted"], 1)
        self.assertEqual(len(report["rejected"]), 1)

    def test_revalidation_rejects_file_changed_after_analysis(self):
        accepted, _report = verify_suggestions_against_source(
            [self.suggestion], self.source, "sample.py",
        )
        changed = self.source.replace("return value.strip()", "return str(value).strip()")
        valid, reason = revalidate_suggestion_before_patch(
            accepted[0], changed, "sample.py",
        )
        self.assertFalse(valid)
        self.assertIn("изменился", reason)

    def test_revalidation_accepts_unchanged_source(self):
        accepted, _report = verify_suggestions_against_source(
            [self.suggestion], self.source, "sample.py",
        )
        valid, _reason = revalidate_suggestion_before_patch(
            accepted[0], self.source, "sample.py",
        )
        self.assertTrue(valid)


if __name__ == "__main__":
    unittest.main()
