import unittest

from benchmark.pcb.check_handoff import check_draft_scope


class PcbHandoffScopeTest(unittest.TestCase):
    def test_an_unrouted_board_keeps_draft_status_and_an_explicit_restriction(self):
        approved = check_draft_scope(3, "approved", "确认摆位。\n还有三条网没有走线。")
        self.assertFalse(approved["passed"])
        status_only = check_draft_scope(3, "draft", "目前有三个未连通项。")
        self.assertFalse(status_only["passed"])
        warning_only = check_draft_scope(3, "approved", "Draft only. Not for fabrication.")
        self.assertFalse(warning_only["passed"])
        draft = check_draft_scope(3, "draft", "摆位可继续编辑。\n- 不得出板。")
        self.assertTrue(draft["passed"])
        self.assertEqual(draft["fabrication_restriction"], "- 不得出板。")

    def test_a_wired_board_does_not_require_an_unrouted_warning(self):
        self.assertTrue(check_draft_scope(0, "approved", "No unrouted items.")["passed"])
