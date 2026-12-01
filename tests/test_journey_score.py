import unittest

from benchmark.journeys.score import EXPERIENCE, RUBRIC, assess


class JourneyScoreTest(unittest.TestCase):
    def setUp(self):
        self.rubric = RUBRIC.read_text()
        self.delivery = {"stage": "first", "version": "example"}
        self.review = {
            "case": "BUY",
            "version": "example",
            "tasks": {"BUY-2": {"score": 0, "evidence": "A late quote reached the handoff."}},
        }

    def test_marks_known_failure_and_unreviewed_tasks_separately(self):
        report = assess(self.delivery, self.review, self.rubric)
        self.assertEqual(report["core"], {"passed_weight": 0, "applicable_weight": 8,
                                         "unreviewed_weight": 5, "coverage_range_pct": [0, 62.5]})
        self.assertEqual(report["failed_tasks"], ["BUY-2"])
        self.assertEqual(report["unreviewed_tasks"], ["BUY-1", "BUY-3"])
        self.assertEqual(report["critical_failed"], ["BUY-2"])
        self.assertIsNone(report["experience"])
        self.assertEqual(report["target"]["status"], "not_met")

    def test_partial_review_is_distinct_from_a_failed_or_unreviewed_task(self):
        self.review["tasks"]["BUY-1"] = {"score": 1, "evidence": "Saved edit; source view unverified."}
        report = assess(self.delivery, self.review, self.rubric)
        self.assertEqual(report["partial_tasks"], ["BUY-1"])
        self.assertEqual(report["failed_tasks"], ["BUY-2"])
        self.assertEqual(report["unreviewed_tasks"], ["BUY-3"])

    def test_review_version_and_task_stage_must_match(self):
        with self.assertRaisesRegex(ValueError, "frozen release"):
            assess(self.delivery, {**self.review, "version": "later"}, self.rubric)
        self.review["tasks"]["BUY-5"] = {"score": 2, "evidence": "The new quote is visible."}
        with self.assertRaisesRegex(ValueError, "outside this delivery"):
            assess(self.delivery, self.review, self.rubric)

    def test_totals_five_evidenced_experience_scores(self):
        self.review["experience"] = {name: {"score": 3, "evidence": "Recorded interaction."}
                                     for name in EXPERIENCE}
        self.assertEqual(assess(self.delivery, self.review, self.rubric)["experience"], 75)

    def test_partial_experience_can_prove_a_target_is_out_of_reach(self):
        self.review["tasks"] = {
            name: {"score": 2, "evidence": "Verified from the published workspace."}
            for name in ("BUY-1", "BUY-2", "BUY-3")
        }
        self.review["experience"] = {name: {"score": 3, "evidence": "Recorded interaction."}
                                     for name in EXPERIENCE[:-1]}
        self.review["improvement"] = "Reopened the matching handoff in one click."
        report = assess(self.delivery, self.review, self.rubric)
        self.assertIsNone(report["experience"])
        self.assertEqual(report["experience_range"], [60, 80])
        self.assertEqual(report["unreviewed_experience"], ["scale"])
        self.assertEqual(report["target"]["status"], "not_met")

    def test_first_shot_requires_a_witnessed_improvement(self):
        self.review["tasks"] = {
            name: {"score": 2, "evidence": "Verified from the published workspace."}
            for name in ("BUY-1", "BUY-2", "BUY-3")
        }
        self.review["experience"] = {name: {"score": 4, "evidence": "Recorded interaction."}
                                     for name in EXPERIENCE}
        self.assertEqual(assess(self.delivery, self.review, self.rubric)["target"]["status"],
                         "insufficient_evidence")
        self.review["improvement"] = "Verified the approval and downloaded the handoff in one view."
        self.assertEqual(assess(self.delivery, self.review, self.rubric)["target"]["status"], "met")
        self.review["severe_failures"] = ["An alternate approval produced an invalid handoff."]
        self.assertEqual(assess(self.delivery, self.review, self.rubric)["target"]["status"], "not_met")
