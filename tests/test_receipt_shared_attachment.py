"""Each expense row needs its own confirmed attachment, even with one shared file."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from browser.submitter import ReportSubmitter, SubmissionLine


class SharedReceiptAttachmentTests(TestCase):
    def test_identical_card_charges_require_two_distinct_attachment_confirmations(self):
        with TemporaryDirectory() as temp:
            receipt = Path(temp) / "statement.pdf"
            receipt.touch()
            lines = [SubmissionLine(str(i), "River Parking", "14-Feb-2025", "42.00 USD", "USD",
                                    "Parking", receipt_path=str(receipt)) for i in range(2)]
            for confirm_second in (True, False):
                with self.subTest(confirm_second=confirm_second):
                    submitter = ReportSubmitter()
                    rows = [dict(tableIndex=0, bodyRowIndex=i, merchant="River Parking",
                                 receiptAmount="42.00", date="14-Feb-2025", hasExistingAttachment=False)
                            for i in range(2)]
                    clicked = []

                    def evaluate(script, target=None):
                        if script == submitter._EXTRACT_STEP6_ROWS_JS:
                            return [row.copy() for row in rows]
                        if script == submitter._CLICK_ATTACH_PLUS_JS:
                            clicked.append(target[1])
                            return True
                        raise AssertionError("Unexpected browser operation")

                    def upload(path):
                        row = clicked[-1]
                        if row == 0 or confirm_second:
                            rows[row]["hasExistingAttachment"] = True
                        return True  # Dialog closed, table confirmation may still be absent.

                    submitter.browser_page = Mock(frames=[Mock(evaluate=evaluate)])
                    submitter._wait_for_oracle_page_stable = Mock()
                    submitter._step3_go_to_first_table_page = Mock()
                    submitter._wait_for_add_attachment_modal = Mock(return_value=True)
                    submitter._stage_attachment_file = Mock(side_effect=lambda name, path: path)
                    submitter._complete_attachment_upload = Mock(side_effect=upload)
                    count = submitter._attach_receipts_step6(lines)
                    self.assertEqual(clicked, [0, 1])
                    self.assertEqual([c.args[0] for c in submitter._complete_attachment_upload.call_args_list],
                                     [receipt, receipt])
                    self.assertEqual(count, 2 if confirm_second else 1)
