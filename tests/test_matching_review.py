import asyncio
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from nicegui import Client, core, ui
from nicegui.events import GenericEventArguments
from PIL import Image
from starlette.requests import Request

from expense_lines_cache import (
    load_approved_matches,
    load_receipt_line_matches,
    save_analyses_snapshot,
    save_expense_lines_cache,
    save_receipt_line_matches,
)
from persistence.atomic_json import atomic_write_json
from web.service import ExpenseService, ReceiptDoc

with (
    patch("keychain_credentials.warm_up"),
    patch("web.env_paths.user_data_dir", return_value=Path("/nonexistent/matching-ui-test")),
):
    from web import app as matching


class MatchingReviewTests(unittest.IsolatedAsyncioTestCase):
    def start_patch(self, patcher):
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.receipt_path = self.data_dir / "receipt.png"
        Image.new("RGB", (20, 40), "white").save(self.receipt_path)
        self.service = ExpenseService(self.data_dir)
        save_expense_lines_cache(self.data_dir, [
            {"line_id": "one", "merchant_name": "First merchant", "amount": "18.47"},
            {"line_id": "two", "merchant_name": "Second merchant", "amount": "20.00"},
        ])
        save_receipt_line_matches(self.data_dir, {
            "one": {"best_receipt": str(self.receipt_path), "confidence": 0.81},
            "two": {"best_receipt": str(self.receipt_path), "confidence": 0.95},
        })
        self.receipt = ReceiptDoc(source_file=str(self.receipt_path), vendor="Test receipt")
        for patcher in (
            patch.object(matching, "svc", self.service),
            patch.object(matching, "page_frame"),
            patch.object(self.service, "get_receipts", side_effect=lambda: [replace(self.receipt)]),
            patch.object(core, "loop", asyncio.get_running_loop()),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.timers = self.start_patch(patch.object(ui, "timer"))
        self.navigate = self.start_patch(patch.object(ui.navigate, "to"))
        self.notify = self.start_patch(patch.object(ui, "notify"))
        self.build_page()
        await asyncio.sleep(0)

    def build_page(self, query=b"line=one&report=__uncategorized__&filter=review"):
        self.client = Client(ui.page("/matching-test"), request=None)
        self.addCleanup(self.client.delete)
        with self.client:
            matching.page_matching(Request({
                "type": "http",
                "query_string": query,
            }))

    def button(self, text):
        return next(e for e in self.client.elements.values()
                    if isinstance(e, ui.button) and e.text == text)

    def click(self, button):
        listener = next(v for v in button._event_listeners.values() if v.type == "click")
        with self.client:
            button._handle_event({"listener_id": listener.id, "args": []})

    def key(self, key):
        keyboard = next(e for e in self.client.elements.values() if isinstance(e, ui.keyboard))
        with self.client:
            keyboard._handle_key(GenericEventArguments(
                sender=keyboard,
                client=self.client,
                args={
                    "action": "keydown", "repeat": False, "key": key,
                    "code": f"Key{key.upper()}", "location": 0,
                    "altKey": False, "ctrlKey": False, "metaKey": False, "shiftKey": False,
                },
            ))

    def preview(self):
        return next(e for e in self.client.elements.values()
                    if isinstance(e, ui.html) and '<img class="pz-img"' in e.content)

    def poll(self):
        callback = next(call.args[1] for call in self.timers.call_args_list
                        if call.args[1].__name__ == "_refresh_matches")
        with self.client:
            callback()

    async def test_run_auto_match_uses_visible_report_lines(self):
        report = self.service.create_expense_report_group("Meals")
        self.service.assign_transactions_to_report(["one"], report.id)
        self.build_page(f"report={report.id}".encode())
        with (
            patch.object(matching.run, "io_bound", return_value=[]),
            patch.object(matching, "_run_receipt_ai_job") as job,
            patch.object(self.service, "run_full_matching_pipeline") as pipeline,
        ):
            self.click(self.button("Run Auto-Match"))
            await asyncio.sleep(0)
            job.assert_awaited_once()
            worker = job.call_args.args[2]
            worker("fixture", None)
            pipeline.assert_called_once_with(
                on_status=None, ai="fixture", report_id=report.id, line_ids=["one"],
            )
            self.assertIn(report.id, job.call_args.kwargs["target"])

    async def test_empty_filter_cannot_trigger_global_matching(self):
        with patch.object(matching, "_run_receipt_ai_job") as job:
            await matching._start_auto_match(report_id="empty", visible_ids=[])
            job.assert_not_awaited()

    async def test_accept_preserves_preview_selection_and_polling(self):
        preview = self.preview()
        parent = preview.parent_slot.parent
        accept = self.button("Accept")
        reject = next(e for e in self.client.elements.values() if
                      isinstance(e, ui.button) and e.text == "Reject" and "aria-label" not in e._props)
        self.assertTrue(accept._props["outline"])
        self.assertTrue(reject._props["outline"])
        self.assertEqual(accept._props["aria-pressed"], "false")

        self.click(accept)
        await asyncio.sleep(0)
        self.assertIs(self.button("Accepted"), accept)
        self.assertFalse(accept.enabled)
        self.assertNotIn("outline", accept._props)
        self.assertTrue(accept._props["unelevated"])
        self.assertEqual(accept._props["aria-pressed"], "true")
        self.assertTrue(load_approved_matches(self.data_dir)["one"]["approved"])
        self.assertEqual(self.button("Approved (1)").text, "Approved (1)")
        self.assertTrue(any(isinstance(e, ui.label) and e.text == "1/2 approved"
                            for e in self.client.elements.values()))
        self.assertIs(self.preview(), preview)
        self.assertIs(preview.parent_slot.parent, parent)
        self.poll()
        self.assertIs(self.preview(), preview)
        self.navigate.assert_not_called()

    async def test_saved_acceptance_is_shown_on_reopen(self):
        self.click(self.button("Accept"))
        self.build_page(b"line=one&report=__uncategorized__&filter=approved")
        await asyncio.sleep(0)
        accepted = self.button("Accepted")
        self.assertFalse(accepted.enabled)
        self.assertTrue(accepted._props["unelevated"])
        self.assertNotIn("outline", accepted._props)
        self.assertEqual(accepted._props["aria-pressed"], "true")
        self.assertEqual(self.button("Approved (1)").text, "Approved (1)")
        self.navigate.assert_not_called()

    async def test_unmatched_and_not_scanned_are_distinct_even_with_internal_candidates(self):
        save_receipt_line_matches(self.data_dir, {
            "one": {
                "best_receipt": None, "confidence": 0.0, "reason": "Review possible receipts.",
                "review_receipts": [str(self.receipt_path)],
            },
        })
        self.build_page(b"line=one&filter=all")
        badges = " ".join(e.content for e in self.client.elements.values() if isinstance(e, ui.html))
        self.assertIn('badge-unmatched">Unmatched', badges)
        self.assertIn('badge-unmatched">Not scanned', badges)
        self.assertNotIn("Possible receipts", badges)
        self.assertFalse(any(
            isinstance(e, ui.button) and "Possible Receipts" in e.text for e in self.client.elements.values()
        ))
        self.click(self.button("Choose receipt"))
        await asyncio.sleep(0)
        self.assertIn("Select a Receipt", {e.text for e in self.client.elements.values() if isinstance(e, ui.label)})
        self.assertIsNone(load_receipt_line_matches(self.data_dir)["one"]["best_receipt"])
        self.assertEqual(load_approved_matches(self.data_dir), {})

    async def test_high_confidence_is_reserved_for_attached_matches_not_candidate_scores(self):
        path = str(self.receipt_path)
        review = {
            "best_receipt": None, "confidence": 0.0, "reason": "Review needed: merchant unverified.",
            "review_receipts": [path], "review_receipt_scores": {path: 100},
        }
        matches = load_receipt_line_matches(self.data_dir)
        matches["one"] = review
        save_receipt_line_matches(self.data_dir, matches)
        self.timers.reset_mock()
        self.build_page(b"line=one&filter=all")

        def badges():
            return " ".join(e.content for e in self.client.elements.values() if isinstance(e, ui.html))

        self.assertIn('badge-high">95% High', badges())
        self.assertIn('badge-unmatched">Unmatched', badges())
        self.assertNotIn("100%", badges())
        self.assertTrue(self.button("Accept All High (1)").visible)
        review["review_receipt_scores"][path] = 0
        save_receipt_line_matches(self.data_dir, matches)
        self.poll()

        self.click(self.button("Choose receipt"))
        await asyncio.sleep(0)
        labels = {e.text for e in self.client.elements.values() if isinstance(e, ui.label)}
        self.assertFalse(any("Candidate score" in text for text in labels))
        self.assertIsNone(load_receipt_line_matches(self.data_dir)["one"]["best_receipt"])
        self.assertEqual(load_approved_matches(self.data_dir), {})

    async def test_unattached_suggestion_shows_score_and_reason_and_refreshes(self):
        path = str(self.receipt_path)
        suggestion = {
            "best_receipt": None, "confidence": 0.0, "decision": "review",
            "review_receipts": [path], "review_receipt_scores": {path: 100},
            "suggestion_scores": {path: 58}, "suggestion_reasons": {path: "close total"},
        }
        save_receipt_line_matches(self.data_dir, {"one": suggestion})
        self.timers.reset_mock()
        self.build_page(b"line=one&filter=all")

        def labels():
            return [el.text for el in self.client.elements.values() if isinstance(el, ui.label)]

        def badges():
            return " ".join(e.content for e in self.client.elements.values() if isinstance(e, ui.html))

        self.assertIn('badge-low">58% Low', badges())
        self.assertIn("Suggested receipt · Not linked", labels())
        self.assertIn("close total", labels())
        self.assertNotIn("No receipt matched", labels())
        self.assertNotIn("100%", badges())
        suggestion["suggestion_scores"][path] = 73
        save_receipt_line_matches(self.data_dir, {"one": suggestion})
        self.poll()
        await asyncio.sleep(0)
        self.assertIn('badge-medium">73% Medium', badges())
        self.assertNotIn("58% Low", badges())
        self.click(self.button("Choose receipt"))
        await asyncio.sleep(0)
        self.assertGreaterEqual(badges().count("73% Medium"), 4)
        self.assertFalse(any("/100" in label for label in labels()))
        self.assertIsNone(load_receipt_line_matches(self.data_dir)["one"]["best_receipt"])
        self.assertEqual(self.service.approve_all_high_confidence(), 0)

    async def test_detail_receipt_scan_indicator_updates_when_scan_data_is_cleared(self):
        def receipt_status():
            return next(
                e.content for e in self.client.elements.values()
                if isinstance(e, ui.html) and 'data-processing-item="receipt:' in e.content
            )

        self.assertIn('aria-label="Scanned"', receipt_status())
        self.receipt.analyzed = False
        self.poll()
        self.assertIn('aria-label="Not scanned"', receipt_status())
        self.assertEqual(load_receipt_line_matches(self.data_dir)["one"]["best_receipt"], str(self.receipt_path))

    async def test_details_editor_starts_with_model_category_and_description(self):
        atomic_write_json(self.service._settings_path(), {
            "portal_expense_types": ["Employee meals"], "generate_rich_descriptions": True,
        })
        matches = load_receipt_line_matches(self.data_dir)
        matches["one"].update({
            "suggested_expense_type": "Employee meals", "rich_description": "Dinner in Munich",
        })
        save_receipt_line_matches(self.data_dir, matches)
        self.build_page()
        category = next(e for e in self.client.elements.values()
                        if isinstance(e, ui.select) and e._props.get("label") == "Expense type")
        description = next(e for e in self.client.elements.values()
                           if isinstance(e, ui.input) and e._props.get("label") == "Description")
        self.assertEqual(category.value, "Employee meals")
        self.assertEqual(description.value, "Dinner in Munich")
        self.assertFalse(self.button("Save details").enabled)

    async def test_bulk_approve_links_the_shown_suggestion_and_reports_skipped_rows(self):
        path = str(self.receipt_path)
        save_receipt_line_matches(self.data_dir, {
            "one": {"review_receipts": [path], "suggestion_scores": {path: 72}},
            "two": {"reason": "Marked as receipt missing by user."},
        })
        save_analyses_snapshot(self.data_dir, [{"source_file": path, "total_amount": 18.47}])
        self.build_page(b"report=__uncategorized__")
        select_all = next(e for e in self.client.elements.values()
                          if isinstance(e, ui.checkbox) and e._props.get("aria-label") == "Select all matches")
        with self.client:
            select_all.set_value(True)
        self.click(self.button("Approve"))
        await asyncio.sleep(0)
        self.assertEqual(load_approved_matches(self.data_dir), {"one": {"source_file": path, "approved": True}})
        self.notify.assert_called_with(
            "Approved 1 selected match. Skipped 1 selected transaction. Review the receipts for those rows.",
            type="warning",
        )

    async def test_unapprove_updates_same_button_without_rebuilding_preview(self):
        preview = self.preview()
        accept = self.button("Accept")
        self.click(accept)
        self.click(self.button("Unapprove"))
        await asyncio.sleep(0)
        self.assertIs(self.button("Accept"), accept)
        self.assertTrue(accept.enabled)
        self.assertTrue(accept._props["outline"])
        self.assertNotIn("unelevated", accept._props)
        self.assertEqual(load_approved_matches(self.data_dir), {})
        self.assertIs(self.preview(), preview)
        self.poll()
        self.assertIs(self.preview(), preview)
        self.navigate.assert_not_called()

    async def test_keyboard_accept_and_reject_keep_transaction_selected(self):
        preview = self.preview()
        self.key("a")
        await asyncio.sleep(0)
        self.assertIs(self.preview(), preview)
        self.assertFalse(self.button("Accepted").enabled)
        self.key("r")
        await asyncio.sleep(0)
        self.assertFalse(self.button("Rejected").enabled)
        self.assertEqual(load_approved_matches(self.data_dir), {})
        self.assertIsNone(load_receipt_line_matches(self.data_dir)["one"]["best_receipt"])
        rail = next(e for e in self.client.elements.values() if "detail-side-drawer" in e.classes)
        self.assertTrue(rail.visible)
        self.assertTrue(any(isinstance(e, ui.label) and e.text == "First merchant"
                            and "text-lg" in e.classes for e in self.client.elements.values()))
        self.navigate.assert_not_called()

    async def test_removing_a_transaction_from_match_details_does_not_navigate(self):
        report = self.service.create_expense_report_group("Travel")
        self.service.assign_transactions_to_report(["one", "two"], report.id)
        self.build_page(f"report={report.id}&line=one".encode())
        remove = next(
            e for e in self.client.elements.values()
            if isinstance(e, ui.button) and e.text == "Remove from report" and "aria-label" not in e._props
        )
        self.click(remove)
        await asyncio.sleep(0)
        self.assertEqual(self.service.get_grouped_line_ids(), {"two": report.id})
        labels = {e.text for e in self.client.elements.values() if isinstance(e, ui.label)}
        self.assertNotIn("First merchant", labels)
        self.assertIn("Second merchant", labels)
        self.navigate.assert_not_called()

    async def test_bulk_approval_and_unapproval_preserve_preview(self):
        save_receipt_line_matches(self.data_dir, {
            "one": {"best_receipt": str(self.receipt_path), "confidence": 0.81},
        })
        self.build_page()
        preview = self.preview()
        self.click(self.button("Approve"))
        await asyncio.sleep(0)
        self.assertFalse(self.button("Accepted").enabled)
        self.assertIs(self.preview(), preview)
        self.click(self.button("Unapprove"))
        await asyncio.sleep(0)
        self.assertTrue(self.button("Accept").enabled)
        self.assertIs(self.preview(), preview)
        self.navigate.assert_not_called()

    async def test_missing_match_does_not_show_success(self):
        save_receipt_line_matches(self.data_dir, {})
        self.click(self.button("Accept"))
        await asyncio.sleep(0)
        self.assertFalse(any(isinstance(e, ui.button) and e.text in ("Accept", "Accepted")
                             for e in self.client.elements.values()))
        self.assertEqual(load_approved_matches(self.data_dir), {})
        self.assertEqual(self.notify.call_args.kwargs["type"], "negative")

    async def test_accept_all_high_updates_counts_without_navigation(self):
        preview = self.preview()
        button = self.button("Accept All High (1)")
        self.click(button)
        await asyncio.sleep(0)
        self.assertFalse(button.visible)
        self.assertIn("two", load_approved_matches(self.data_dir))
        self.assertEqual(self.button("Approved (1)").text, "Approved (1)")
        self.assertIs(self.preview(), preview)
        self.navigate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
