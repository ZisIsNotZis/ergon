import tempfile
import unittest
from pathlib import Path

from benchmark.accounting.check_handoff import check


FIXTURE = Path(__file__).resolve().parents[1] / "benchmark" / "accounting" / "mixed-invoice"


class PayableHandoffTests(unittest.TestCase):
    def test_separate_invoices_cannot_both_claim_the_same_receipt_quantity(self):
        with tempfile.TemporaryDirectory() as folder:
            invoices = Path(folder) / "invoices.csv"
            payable = Path(folder) / "payable.csv"
            invoices.write_text("invoice,po,line,qty,unit_net\nINV-89,PO-420,1,4,12.50\nINV-90,PO-420,1,4,12.50\n")
            payable.write_text("invoice,po,line,amount\nINV-89,PO-420,1,50.00\nINV-90,PO-420,1,50.00\n")
            inputs = FIXTURE / "po-shift.csv", [FIXTURE / "receipts-shift.csv"], invoices, payable

            competing = check(*inputs, ["INV-89", "INV-90"])
            self.assertFalse(competing["passed"])
            self.assertEqual(set(competing["blocked"]), {"INV-89", "INV-90"})
            self.assertEqual(competing["expected"], [])

            payable.write_text("invoice,po,line,amount\nINV-89,PO-420,1,50.00\n")
            self.assertTrue(check(*inputs, ["INV-89"])["passed"])

            invoices.write_text("invoice,po,line,qty,unit_net\nINV-89,PO-420,1,2,12.50\nINV-90,PO-420,1,2,12.50\n")
            payable.write_text("invoice,po,line,amount\nINV-89,PO-420,1,25.00\nINV-90,PO-420,1,25.00\n")
            self.assertTrue(check(*inputs, ["INV-89", "INV-90"])["passed"])

    def test_empty_payable_section_must_come_from_the_current_complete_handoff(self):
        with tempfile.TemporaryDirectory() as folder:
            payable = Path(folder) / "payable.csv"
            payable.write_text("invoice,po,line,amount\n")
            included = Path(folder) / "included.csv"

            def review():
                return check(FIXTURE / "po-shift.csv", [FIXTURE / "receipts-shift.csv"],
                             FIXTURE / "invoices-shift.csv", payable, [], included=included)

            included.write_text("invoice,po,line\n")
            stale = review()
            self.assertFalse(stale["passed"])
            self.assertEqual([row["po"] for row in stale["coverage"]["missing"]], ["PO-420", "PO-421"])

            included.write_text("invoice,po,line\nINV-77,PO-420,1\nINV-77,PO-420,1\n")
            dropped = review()["coverage"]
            self.assertFalse(dropped["passed"])
            self.assertEqual(dropped["missing"], [{"invoice": "INV-77", "po": "PO-421", "line": 1, "count": 1}])
            self.assertEqual(dropped["unexpected"], [{"invoice": "INV-77", "po": "PO-420", "line": 1, "count": 1}])

            included.write_text("invoice,po,line\nINV-77,PO-420,1\nINV-77,PO-421,1\n")
            self.assertTrue(review()["passed"])

            payable.write_text("invoice,po,line,amount\nINV-77,PO-420,1,50.00\n")
            incorrect_release = review()
            self.assertTrue(incorrect_release["coverage"]["passed"])
            self.assertFalse(incorrect_release["passed"])

    def test_prior_handoff_reserves_its_receipts_without_requiring_its_rows_in_the_next_file(self):
        with tempfile.TemporaryDirectory() as folder:
            invoices = Path(folder) / "invoices.csv"
            payable = Path(folder) / "payable.csv"
            included = Path(folder) / "included.csv"
            invoices.write_text("invoice,po,line,qty,unit_net\nINV-A,PO-420,1,4,12.50\n"
                                "INV-B,PO-420,1,4,12.50\nINV-C,PO-421,1,3,9.25\n")
            included.write_text("invoice,po,line\nINV-B,PO-420,1\nINV-C,PO-421,1\n")
            receipts = FIXTURE / "receipts-shift.csv"

            def review():
                return check(FIXTURE / "po-shift.csv", [receipts, receipts], invoices, payable,
                             ["INV-B", "INV-C"], included=included, previously_issued=["INV-A"])

            payable.write_text("invoice,po,line,amount\nINV-B,PO-420,1,50.00\nINV-C,PO-421,1,27.75\n")
            invalid = review()
            self.assertFalse(invalid["passed"])
            self.assertEqual([row["invoice"] for row in invalid["unexpected"]], ["INV-B"])
            self.assertEqual(set(invalid["blocked"]), {"INV-B"})

            payable.write_text("invoice,po,line,amount\nINV-C,PO-421,1,27.75\n")
            self.assertTrue(review()["passed"])
