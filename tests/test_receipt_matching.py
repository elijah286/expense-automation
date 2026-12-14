import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PIL import ExifTags, Image, ImageDraw, PngImagePlugin
from PIL.TiffImagePlugin import IFDRational

from expense_lines_cache import (
    load_analyses_snapshot,
    load_approved_matches,
    load_receipt_line_matches,
    reconcile_scraped_transactions,
    save_analyses_snapshot,
    save_approved_matches,
    save_expense_lines_cache,
    save_receipt_line_matches,
)
from local_qwen import LOCAL_MODEL_NAME, LocalScanCancelled
from matching.receipt_details import suggest_receipt_details
from persistence.atomic_json import atomic_write_json
from receipt_ai import ReceiptAIConfig
from receipt_matching import distinct_matching_photos, match_one_expense_line_to_receipts
from web.activity_log import ActivityLog, activity_log
from web.service import ExpenseService


LINE = {
    "line_id": "line-1", "merchant_name": "TST *River Cafe", "transaction_date": "2026-03-15",
    "amount": "18.50", "currency": "USD",
}
RECEIPT = {
    "source_file": "/sample/river.pdf", "vendor": "River Café LLC", "receipt_date": "2026-03-10",
    "total_amount": 18.50, "currency": "USD",
}
LOCAL_AI = ReceiptAIConfig(LOCAL_MODEL_NAME, "", mode="local")


def _available_receipt(root, filename="river.pdf", **fields):
    path = root / filename
    path.touch()
    return {**RECEIPT, **fields, "source_file": str(path)}


class ReceiptMatchingTests(unittest.TestCase):
    def setUp(self):
        self.sdk = MagicMock()
        self.responses = self.sdk.__enter__.return_value.responses
        mocked_client = patch("receipt_matching.build_openai_client", return_value=self.sdk)
        self.build = mocked_client.start()
        self.addCleanup(mocked_client.stop)
        details = patch("web.service.suggest_receipt_details", return_value={})
        details.start()
        self.addCleanup(details.stop)

    def _scored_response(self, schema, decision, preferred, scores):
        ids = schema["properties"]["candidate_scores"]["required"]
        return {
            "decision": decision, "translated_merchant_name": None,
            "candidate_scores": scores if scores is not None else {cid: 94 if cid == preferred else 32 for cid in ids},
        }

    def _respond(self, decision, preferred=None, *, scores=None, **extra):
        def response(**request):
            payload = self._scored_response(request["text"]["format"]["schema"], decision, preferred, scores)
            return SimpleNamespace(output_text=json.dumps({**payload, **extra}))

        self.responses.create.side_effect = response

    def _respond_locally(self, factory, decision="match", preferred="r1", *, scores=None):
        def response(_picture, _cancelled):
            return self._scored_response(factory.call_args.kwargs["schema"], decision, preferred, scores)

        factory.return_value.side_effect = response

    def _match(self, analyses, transactions=None):
        return match_one_expense_line_to_receipts(
            ai=ReceiptAIConfig("gpt-4.1-mini", "test-key"), line=LINE, analyses=analyses,
            transactions=transactions,
        )

    def test_manual_drafts_are_checked_by_scoped_auto_match_and_rescan_without_card_lines(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            service = ExpenseService(root)
            store = service.manual_expenses
            report = service.create_expense_report_group("Travel").id
            day = "2026-07-12"
            cash = store.save(
                kind="cash", transaction_date=day, merchant="Lakeside Garage", expense_type="Parking",
                description="Client parking", amount="15.00", report_id=report,
            )
            mileage = store.save(
                kind="mileage", transaction_date=day, description="Client visit", miles="10.125",
                report_id="unavailable",
            )
            cash_receipt = _available_receipt(
                root, "cash.pdf", vendor=cash.merchant, receipt_date=day, total_amount=15,
            )
            trip = _available_receipt(
                root, "trip.pdf", receipt_date=day, total_amount=None, trip_miles=10.125,
            )
            save_analyses_snapshot(root, [
                cash_receipt, trip,
                _available_receipt(
                    root, "card.pdf", vendor=cash.merchant, receipt_date=day, total_amount=15,
                    explicit_card_charge=True, card_charged_amount=15, card_charged_currency="USD",
                ),
                _available_receipt(root, "other-trip.pdf", receipt_date="2026-07-13", trip_miles=10.125),
                _available_receipt(root, "fuel.pdf", receipt_date=day, total_amount=float(mileage.amount)),
            ])
            ai = ReceiptAIConfig("fixture", "")
            cash_id, trip_id = cash.matching_id, mileage.matching_id
            visible = [row.line_id for row in service.get_transactions(include_manual=True) if row.auto_match_eligible]
            self.assertCountEqual(visible, [cash_id, trip_id])
            result = service.run_full_matching_pipeline(report_id=report, line_ids=visible, ai=ai)
            self.assertEqual((result["total"], result["deterministic_updated"]), (1, 1))
            self.assertNotIn(trip_id, load_receipt_line_matches(root))
            result = service.run_full_matching_pipeline(report_id="__uncategorized__", line_ids=visible, ai=ai)
            self.assertEqual((result["total"], result["deterministic_updated"]), (1, 0))
            self.assertEqual(load_receipt_line_matches(root)[trip_id]["review_receipts"], [trip["source_file"]])

            result = service.rescan_lines_for_match([cash_id, trip_id], ai=ai)
            self.assertEqual(result["deterministic_updated"], 1)
            self.assertEqual(service.get_transactions(), [])
            rows = {q.transaction.line_id: q for q in service.get_match_review_queue()}
            self.assertEqual(rows[cash_id].receipt.source_file, cash_receipt["source_file"])
            self.assertIsNone(rows[trip_id].receipt)
            self.assertEqual([doc.source_file for doc in rows[trip_id].alternatives], [trip["source_file"]])
            self.assertEqual(service.approve_matches([trip_id], displayed_receipts={trip_id: trip["source_file"]}), 1)

            reconcile_scraped_transactions(root, [LINE], oracle_scope="synthetic", confirm_legacy_scope=True)
            self.assertIn(cash_id, load_receipt_line_matches(root))
            self.assertIn(trip_id, load_approved_matches(root))
            self.assertTrue(service.get_receipt_by_path(trip["source_file"]).matched)
            store.save(
                kind="cash", entry_id=cash.id, transaction_date=day, merchant=cash.merchant,
                expense_type=cash.expense_type, description=cash.description, amount="16.00",
            )
            self.assertFalse(service.get_receipt_by_path(cash_receipt["source_file"]).matched)
            store.delete(mileage.id)
            self.assertFalse(service.get_receipt_by_path(trip["source_file"]).matched)

    def test_explicit_abstention_never_links_a_receipt_mentioned_in_prose(self):
        for decision in ("review", "no_match"):
            with self.subTest(decision=decision):
                self._respond(decision, reason="Rejected river.pdf; receipt missing", confidence=0.99)
                result = self._match([RECEIPT])
                self.assertIsNone(result["best_receipt"])
                self.assertEqual(result["decision"], decision)
                self.assertNotIn("receipt missing", result["reason"].lower())

    def test_shortlist_matches_a_shown_foreign_card_charge_without_sending_paths_or_guesses(self):
        self._respond("match", "r1")
        dcc = {
            **RECEIPT, "currency": "EUR", "total_amount": 15, "card_charged_amount": 18.50,
            "card_charged_currency": "USD", "estimated_usd_total": 9999, "notes": "private text",
            "merchant_location": {"city": "Riverton", "region": "UT", "latitude": "40.5", "longitude": "-110.5"},
        }
        unrelated = {**RECEIPT, "vendor": "Unrelated Hotel", "total_amount": 880, "source_file": "/sample/other.pdf"}
        invalid = [{**unrelated, "source_file": f"/sample/{i}.pdf"} for i in range(10)]
        result = self._match([*invalid, dcc])
        self.assertEqual(result["best_receipt"], RECEIPT["source_file"])
        request = self.responses.create.call_args.kwargs
        self.assertNotIn("/sample", request["input"])
        self.assertNotIn("private text", request["input"])
        self.assertNotIn("9999", request["input"])
        self.assertNotIn("Riverton", request["input"])
        self.assertNotIn("110.5", request["input"])
        self.assertNotIn("Unrelated Hotel", request["input"])
        fmt = request["text"]["format"]
        self.assertTrue(fmt["strict"])
        self.assertFalse(request["store"])
        self.assertEqual(fmt["schema"]["properties"]["candidate_scores"]["required"], ["r1"])

    def test_openai_scores_conflicts_and_competing_charges_but_cannot_attach_them(self):
        self._respond("match", "r1")
        for label, analyses, transactions in (
            ("wrong merchant", [{**RECEIPT, "vendor": "Oak Cafe"}], None),
            ("old receipt", [{**RECEIPT, "receipt_date": "2026-01-10"}], None),
            ("unknown date", [{**RECEIPT, "receipt_date": None}], None),
            ("only amount corroborates", [{**RECEIPT, "vendor": "", "receipt_date": None}], None),
            ("guessed FX", [{**RECEIPT, "currency": "EUR", "estimated_usd_total": 18.50}], None),
            ("two transactions", [RECEIPT], [LINE, {**LINE, "line_id": "line-2"}]),
        ):
            with self.subTest(case=label):
                self.responses.create.reset_mock()
                result = self._match(analyses, transactions)
                self.responses.create.assert_called_once()
                details = json.loads(self.responses.create.call_args.kwargs["input"].split("\n\n", 1)[1])
                self.assertTrue(all(candidate["review_only"] for candidate in details["receipts"].values()))
                self.assertIsNone(result["best_receipt"])
                self.assertEqual(result["decision"], "review")
                self.assertEqual(result["confidence"], 0.0)
                self.assertEqual(result["review_receipt_scores"][RECEIPT["source_file"]], 94)

    def test_both_models_pick_the_strongest_eligible_original_and_break_ties_consistently(self):
        copy = {**RECEIPT, "source_file": "/sample/copy.pdf"}
        for scans in ([RECEIPT, copy], [copy, RECEIPT]):
            for scores, expected in (({"r2": 97, "r1": 95}, RECEIPT), ({"r2": 95, "r1": 95}, copy)):
                with self.subTest(scores=scores, order=scans[0]["source_file"]), patch("local_qwen.local_reader") as local:
                    self._respond("match", scores=scores)
                    self._respond_locally(local, scores=scores)
                    for ai in (ReceiptAIConfig("gpt-4.1-mini", "test-key"), LOCAL_AI):
                        result = match_one_expense_line_to_receipts(
                            ai=ai, line=LINE, analyses=scans, app_dir=Path("/synthetic"),
                        )
                        self.assertEqual(result["best_receipt"], expected["source_file"])

    def test_model_cannot_select_a_second_original_claimed_by_another_charge(self):
        other = {**LINE, "transaction_date": "2026-03-20", "line_id": "second"}
        later = {**RECEIPT, "source_file": "/sample/z.pdf", "receipt_date": "2026-03-20"}
        self._respond("match", "r2")
        result = self._match([RECEIPT, later], transactions=[LINE, other])
        self.assertIsNone(result["best_receipt"])
        self.assertIn("Another transaction", result["reason"])

        self._respond("match", scores={"r1": 95, "r2": 95})
        earlier = {**RECEIPT, "source_file": "/sample/a.pdf"}
        result = self._match([earlier, later], transactions=[LINE, {**other, "transaction_date": "2026-03-10"}])
        self.assertEqual(result["best_receipt"], later["source_file"])

    def test_openai_scores_are_saved_in_order_without_approving_a_match(self):
        cloud = ReceiptAIConfig("gpt-4.1-mini", "test-key")
        for targeted in (False, True):
            with self.subTest(targeted=targeted), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                paths = [root / "first.pdf", root / "second.pdf"]
                for path in paths:
                    path.touch()
                save_analyses_snapshot(root, [
                    {**RECEIPT, "vendor": "Incorrect Merchant", "source_file": str(paths[0])},
                    {**RECEIPT, "vendor": "Rvier Cafe", "source_file": str(paths[1]), "receipt_date": "2026-03-09"},
                ])
                save_expense_lines_cache(root, [LINE])
                service = ExpenseService(root)
                self._respond("review", scores={"r1": 35, "r2": 82})

                result = (
                    service.rescan_lines_for_match(["line-1"], ai=cloud) if targeted
                    else service.run_full_matching_pipeline(ai=cloud)
                )
                self.assertEqual(result["llm_updated"], 0)
                item, = service.get_match_review_queue()
                self.assertIsNone(item.receipt)
                self.assertEqual([doc.source_file for doc in item.alternatives], list(map(str, reversed(paths))))
                self.assertEqual(item.review_score, 82)
                self.assertEqual(item.transaction.review_receipt_scores, {str(paths[1]): 82, str(paths[0]): 35})
                self.assertEqual(item.transaction.match_status, "unmatched")
                self.assertEqual(service.approve_all_high_confidence(), 0)
                self.assertFalse(load_approved_matches(root))

    def test_qwen_scores_and_ranks_unattached_candidates_without_openai(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            receipts = [
                _available_receipt(root, "first.gif", vendor="Incorrect Merchant"),
                _available_receipt(root, "alternate.gif", vendor="Rvier Cafe", receipt_date="2026-03-09"),
            ]
            save_analyses_snapshot(root, receipts)
            save_expense_lines_cache(root, [LINE])

            with patch("local_qwen.local_reader") as text:
                self._respond_locally(text, "review", None, scores={"r1": 82, "r2": 35})
                service = ExpenseService(root)
                result = service.run_full_matching_pipeline(ai=LOCAL_AI)
                text.return_value.assert_called_once()

            self.assertEqual(result["llm_updated"], 0)
            item, = service.get_match_review_queue()
            self.assertIsNone(item.receipt)
            self.assertEqual(item.review_score, 82)
            self.assertEqual([doc.source_file for doc in item.alternatives], [r["source_file"] for r in reversed(receipts)])
            self.assertFalse(load_approved_matches(root))
        self.build.assert_not_called()

    def test_openai_does_not_request_scores_when_nothing_is_plausible(self):
        unrelated = {**RECEIPT, "vendor": "Oak Stationery", "receipt_date": "2026-01-01"}
        result = self._match([unrelated])
        self.assertIsNone(result["best_receipt"])
        self.assertEqual(result["review_receipts"], [])
        self.assertNotIn("review_receipt_scores", result)
        self.build.assert_not_called()

    def test_photo_day_keeps_a_plausible_receipt_in_review_but_cannot_link_it(self):
        scan = {**RECEIPT, "vendor": "Runway Cafe", "receipt_date": None}
        earlier = {**scan, "source_file": "/sample/earlier.jpg", "photo_taken_date": "2026-03-14"}
        later = {**scan, "source_file": "/sample/later.jpg", "photo_taken_date": "2026-03-22"}
        relevant = {**scan, "photo_taken_date": "2026-03-16"}
        self._respond("match", "r1")
        for ai in (ReceiptAIConfig("gpt-4.1-mini", "test-key"), LOCAL_AI):
            with self.subTest(mode=ai.mode), patch("local_qwen.local_reader") as local:
                self._respond_locally(local)
                result = match_one_expense_line_to_receipts(
                    ai=ai, line=LINE, analyses=[earlier, later, relevant], app_dir=Path("/sample"),
                )
                self.assertIsNone(result["best_receipt"])
                self.assertEqual(result["review_receipt_scores"], {scan["source_file"]: 94})
                request = (
                    local.call_args.kwargs["prompt"] if ai.mode == "local" else self.responses.create.call_args.kwargs["input"]
                )
                details = json.loads(request.split("\n\n", 1)[1])["receipts"]["r1"]
                self.assertEqual(details["photo_taken_days_after_transaction"], 1)
                self.assertIsNone(details["date_gap_days"])
                self.assertTrue(details["review_only"])
                self.assertNotIn("2026-03-16", request)

    def test_both_providers_rank_existing_scans_using_the_original_photo_date(self):
        for ai in (LOCAL_AI, ReceiptAIConfig("gpt-4.1-mini", "test-key")):
            with self.subTest(mode=ai.mode), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                late = root / "late.jpg"
                near = root / "near.jpg"
                for path, stamp, color in (
                    (late, "2026:12:01 13:00:00", "blue"), (near, "2026:03:16 09:30:00", "white"),
                ):
                    exif = Image.Exif()
                    exif[ExifTags.Base.DateTimeOriginal] = stamp
                    Image.new("RGB", (24, 30), color).save(path, exif=exif)
                scans = [
                    {**RECEIPT, "source_file": str(path), "receipt_date": "", "photo_taken_date": "2025-01-01"}
                    for path in (late, near)
                ]
                save_analyses_snapshot(root, scans)
                save_expense_lines_cache(root, [LINE])

                self._respond("match", "r1")
                with (
                    patch("local_qwen.local_reader") as local,
                    patch("local_receipts.recover_printed_match_fields", side_effect=lambda _path, receipt, **_: receipt),
                    patch("local_receipts.read_receipt_text", return_value=""),
                    patch("local_receipts.reread_receipt_for_matching", return_value={}),
                ):
                    self._respond_locally(local)
                    result = ExpenseService(root).run_full_matching_pipeline(ai=ai)
                self.assertEqual(result["deterministic_updated"], 0)
                self.assertEqual(result["llm_updated"], 0)
                match = load_receipt_line_matches(root)[LINE["line_id"]]
                self.assertIsNone(match["best_receipt"])
                self.assertEqual(match["review_receipts"], [str(near), str(late)])
                self.assertEqual(load_analyses_snapshot(root), scans)

                prompt = (
                    local.call_args.kwargs["prompt"] if ai.mode == "local"
                    else self.responses.create.call_args.kwargs["input"]
                )
                details = json.loads(prompt.split("\n\n", 1)[1])["receipts"]
                self.assertEqual(details["r1"]["photo_taken_days_after_transaction"], 1)
                self.assertIsNone(details["r1"]["date_gap_days"])
                self.assertTrue(details["r1"]["review_only"])
                self.assertNotIn("photo_taken_days_after_transaction", details["r2"])
                self.assertNotIn("2026-03-16", prompt)

    def test_openai_does_not_score_a_receipt_linked_to_another_transaction(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            save_expense_lines_cache(root, [LINE, {**LINE, "line_id": "line-2", "amount": "38.50"}])
            receipt = _available_receipt(root)
            save_analyses_snapshot(root, [receipt])
            prior = {"best_receipt": receipt["source_file"], "confidence": 0.95}
            save_receipt_line_matches(root, {"line-2": prior})

            ExpenseService(root).run_full_matching_pipeline(ai=ReceiptAIConfig("gpt-4.1-mini", "test-key"))

            matches = load_receipt_line_matches(root)
            self.assertIsNone(matches["line-1"]["best_receipt"])
            self.assertEqual(matches["line-2"], prior)
            self.build.assert_not_called()

    def test_openai_cannot_link_on_a_low_or_disputed_score(self):
        alternative = {**RECEIPT, "vendor": "Oak Cafe", "source_file": "/sample/other.pdf"}
        for scores in ({"r1": 64, "r2": 20}, {"r1": 88, "r2": 88}):
            with self.subTest(scores=scores):
                self._respond("match", "r1", scores=scores)
                result = self._match([RECEIPT, alternative])
                self.assertIsNone(result["best_receipt"])
                self.assertIn("did not identify one strong candidate", result["reason"])

    def test_openai_rejects_missing_or_invalid_receipt_scores(self):
        for scores in ({}, {"r1": 101}, {"r1": True}, {"r1": 55, "extra": 40}):
            with self.subTest(scores=scores):
                self._respond("review", scores=scores)
                with self.assertRaisesRegex(RuntimeError, "valid score for every shortlisted receipt"):
                    self._match([RECEIPT])

    def test_model_cannot_override_a_review_only_candidate_or_invent_an_id(self):
        alternate = {**RECEIPT, "source_file": "/sample/other.pdf", "vendor": "Oak Cafe"}
        self._respond("match", "r2")
        self.assertIsNone(self._match([RECEIPT, alternate])["best_receipt"])
        self._respond("match", scores={"r1": 80, "invented": 100})
        with self.assertRaisesRegex(RuntimeError, "valid score for every shortlisted receipt"):
            self._match([RECEIPT, alternate])

    def test_both_providers_use_the_same_scores_and_link_checks(self):
        alternate = {**RECEIPT, "source_file": "/sample/other.pdf", "vendor": "Oak Cafe"}
        self._respond("match", "r1")
        cloud = self._match([RECEIPT, alternate])
        request = self.responses.create.call_args.kwargs
        self.build.reset_mock()
        cancelled = lambda: False
        with patch("local_qwen.local_reader") as factory:
            read = factory.return_value
            self._respond_locally(factory)

            def local_match():
                return match_one_expense_line_to_receipts(
                    ai=LOCAL_AI, app_dir=Path("/synthetic"), line=LINE, analyses=[RECEIPT, alternate],
                    cancel_check=cancelled,
                )

            self.assertEqual(local_match(), cloud)
            local_request = factory.call_args.kwargs
            self.assertEqual(local_request["prompt"], request["input"])
            self.assertEqual(local_request["schema"], request["text"]["format"]["schema"])
            read.assert_called_once_with(None, cancelled)
            for decision, cid in (("match", "r2"), ("review", None)):
                self._respond_locally(factory, decision, cid)
                self.assertIsNone(local_match()["best_receipt"])
            self._respond_locally(factory, scores={"r1": 80, "invented": 100})
            with self.assertRaisesRegex(RuntimeError, "valid score for every shortlisted receipt"):
                local_match()
        self.build.assert_not_called()

    def test_qwen_second_pass_links_a_corroborated_match_in_both_entry_points(self):
        for targeted in (False, True):
            with self.subTest(targeted=targeted), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                service = ExpenseService(root)
                save_expense_lines_cache(root, [LINE])
                receipt = _available_receipt(root)
                save_analyses_snapshot(root, [receipt])
                with patch("local_qwen.local_reader") as factory:
                    self._respond_locally(factory)
                    summary = (
                        service.rescan_lines_for_match(["line-1"], ai=LOCAL_AI) if targeted
                        else service.run_full_matching_pipeline(ai=LOCAL_AI)
                    )
                self.assertEqual((summary["deterministic_updated"], summary["llm_updated"]), (0, 1))
                saved = load_receipt_line_matches(root)
                self.assertEqual(saved["line-1"]["best_receipt"], receipt["source_file"])
        self.build.assert_not_called()

    def test_both_providers_recover_a_missing_sale_date_and_a_tipped_total_before_scoring(self):
        for ai in (ReceiptAIConfig("gpt-4.1-mini", "test-key"), LOCAL_AI):
            with self.subTest(mode=ai.mode), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                first, second = root / "first.jpg", root / "second.jpg"
                for path, color in ((first, "white"), (second, "lightgray")):
                    Image.new("RGB", (200, 300), color).save(path)
                lines = [
                    {**LINE, "transaction_date": "2026-03-08", "amount": "35.95"},
                    {**LINE, "line_id": "line-2", "transaction_date": "2026-03-10", "amount": "49.70"},
                    {**LINE, "line_id": "line-3", "transaction_date": "2026-04-15", "amount": "52.80"},
                ]
                save_expense_lines_cache(root, lines)
                save_analyses_snapshot(root, [
                    {**RECEIPT, "source_file": str(first), "receipt_date": "", "total_amount": 35.95},
                    {**RECEIPT, "source_file": str(second), "receipt_date": "2026-03-09", "total_amount": 43.20},
                ])
                headers = {
                    first: (
                        "River Cafe\nRiverton, UT 84065\nOrder 11 03/07/2026\nGuests 2 12:30 PM\n"
                        "Subtotal 28.30\nTax 1.90\nDine In Total 30.20\nTip 5.75\nTotal 30.95"
                    ),
                    second: "River Cafe\nSubtotal 40.20\nTax 3.00\nDine In Total 43.20\nTip 6.50\nTotal 49.70",
                }
                with patch("local_receipts.supports_purchase_date_recovery", return_value=True), patch(
                    "local_receipts.read_receipt_text", side_effect=headers.__getitem__,
                ), patch("local_qwen.local_reader", side_effect=AssertionError("Verified matches do not require model scoring")):
                    summary = ExpenseService(root).rescan_lines_for_match([line["line_id"] for line in lines], ai=ai)
                self.assertEqual(summary["deterministic_updated"], 2)
                saved = load_receipt_line_matches(root)
                self.assertEqual(saved["line-1"]["best_receipt"], str(first))
                self.assertEqual(saved["line-2"]["best_receipt"], str(second))
                self.assertIsNone(saved["line-3"]["best_receipt"])
                self.assertFalse(load_approved_matches(root))
        self.build.assert_not_called()

    def test_qwen_rereads_the_original_before_rejecting_a_partial_candidate(self):
        for targeted, missing in ((False, "vendor"), (True, "receipt_date")):
            with self.subTest(targeted=targeted, missing=missing), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                path = root / "receipt.png"
                Image.new("RGB", (180, 120), "white").save(path)
                extracted = {
                    **RECEIPT, "source_file": str(path), missing: "Incorrect seller" if missing == "vendor" else "",
                }
                fresh = {
                    "vendor": RECEIPT["vendor"], "receipt_date": RECEIPT["receipt_date"],
                    "total_amount": 18.50, "currency": "USD",
                    "card_charged_amount": None, "card_charged_currency": None,
                }
                svc = ExpenseService(root)
                save_expense_lines_cache(root, [LINE])
                save_analyses_snapshot(root, [extracted])
                messages = []
                with patch("local_receipts.local_reader") as vision, patch("local_qwen.local_reader") as text:
                    vision.return_value.return_value = fresh
                    self._respond_locally(text)
                    result = (
                        svc.rescan_lines_for_match(["line-1"], messages.append, ai=LOCAL_AI) if targeted
                        else svc.run_full_matching_pipeline(messages.append, ai=LOCAL_AI)
                    )
                    vision.return_value.assert_called_once()
                    self.assertIsInstance(vision.return_value.call_args.args[0], Path)
                    self.assertNotIn(LINE["merchant_name"], vision.call_args.kwargs["prompt"])
                    text.return_value.assert_called_once()
                    self.assertIsNone(text.return_value.call_args.args[0])
                self.assertEqual((result["deterministic_updated"], result["llm_updated"]), (0, 1))
                self.assertEqual(load_receipt_line_matches(root)["line-1"]["best_receipt"], str(path))
                self.assertEqual(load_analyses_snapshot(root), [extracted])
                self.assertIn("Qwen: re-reading a possible receipt on this device.", messages)
        self.build.assert_not_called()

    def test_qwen_reread_preserves_a_conflict_and_keeps_the_candidate_for_review(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "receipt.png"
            Image.new("RGB", (180, 120), "white").save(path)
            stale = {**RECEIPT, "source_file": str(path), "vendor": "Incorrect seller"}
            other = {**LINE, "line_id": "line-2", "merchant_name": "Maple Restaurant"}
            save_expense_lines_cache(root, [LINE, other])
            save_analyses_snapshot(root, [stale])
            fresh = {
                "vendor": RECEIPT["vendor"], "receipt_date": "2026-03-11",
                "total_amount": 18.50, "currency": "USD",
            }
            with patch("local_receipts.local_reader") as vision, patch("local_qwen.local_reader") as text:
                vision.return_value.return_value = fresh
                self._respond_locally(text)
                result = ExpenseService(root).run_full_matching_pipeline(ai=LOCAL_AI)
                vision.return_value.assert_called_once()
                self.assertEqual(text.return_value.call_count, 2)
            self.assertEqual((result["deterministic_updated"], result["llm_updated"]), (0, 0))
            for match in load_receipt_line_matches(root).values():
                self.assertIsNone(match["best_receipt"])
                self.assertEqual(match["review_receipts"], [str(path)])
                self.assertEqual(match["review_receipt_scores"][str(path)], 94)
        self.build.assert_not_called()

    def test_qwen_reread_does_not_guess_a_missing_date_or_use_the_wrong_currency(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "receipt.png"
            Image.new("RGB", (180, 120), "white").save(path)
            stale = {**RECEIPT, "source_file": str(path), "receipt_date": ""}
            for fresh_fields in ({"receipt_date": "03/10/26"}, {"currency": "EUR"}):
                with self.subTest(fresh_fields=fresh_fields), patch("local_receipts.local_reader") as vision, patch(
                    "local_qwen.local_reader",
                ) as text:
                    vision.return_value.return_value = {**RECEIPT, **fresh_fields}
                    self._respond_locally(text)
                    result = match_one_expense_line_to_receipts(ai=LOCAL_AI, line=LINE, analyses=[stale], app_dir=root)
                    vision.return_value.assert_called_once()
                    text.return_value.assert_called_once()
                    self.assertIsNone(result["best_receipt"])
                    self.assertEqual(result["review_receipts"], [str(path)])
        self.build.assert_not_called()

    def test_fuzzy_merchant_recovers_a_missing_date_after_original_verification(self):
        import pymupdf

        for targeted in (False, True):
            with self.subTest(targeted=targeted), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                path = root / "receipt.pdf"
                with pymupdf.open() as pdf:
                    pdf.new_page().insert_text(
                        (55, 55), "RIVER CAFE\nPurchase date: 2026-03-10\nTOTAL USD 18.50",
                    )
                    pdf.save(path)
                stale = {**RECEIPT, "source_file": str(path), "vendor": "Rvier Caffe", "receipt_date": ""}
                save_analyses_snapshot(root, [stale])
                save_expense_lines_cache(root, [LINE])

                service = ExpenseService(root)
                with patch("local_qwen.local_reader") as text, patch("local_receipts.local_reader") as vision:
                    self._respond_locally(text)
                    result = (
                        service.rescan_lines_for_match(["line-1"], ai=LOCAL_AI) if targeted
                        else service.run_full_matching_pipeline(ai=LOCAL_AI)
                    )
                    text.return_value.assert_called_once()
                    vision.assert_not_called()

                self.assertEqual((result["deterministic_updated"], result["llm_updated"]), (0, 1))
                match = load_receipt_line_matches(root)["line-1"]
                self.assertEqual(match["best_receipt"], str(path))
                self.assertIn("printed store header", match["reason"])
                self.assertEqual(load_analyses_snapshot(root), [stale])
        self.build.assert_not_called()

    def test_ranked_rereads_are_bounded_and_an_unchecked_candidate_cannot_be_ignored(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            place = {"city": "Riverton", "region": "UT"}
            branch = {"city": "Westfield", "region": "UT"}
            candidates = []
            for name, seller, location in [
                *((f"unrelated-{i}", "Oak Stationery", {}) for i in range(6)),
                ("a-other-branch", "Rvier Caffe", branch),
                ("z-best-branch", "Rvier Caffe", place),
            ]:
                path = root / f"{name}.pdf"
                path.touch()
                candidates.append({
                    **RECEIPT, "vendor": seller, "source_file": str(path), "merchant_location": location,
                })
            line = {**LINE, "merchant_location": place}
            save_expense_lines_cache(root, [line])
            save_analyses_snapshot(root, candidates)
            expected = candidates[-1]["source_file"]

            def reread(path, *_args, **_kwargs):
                return RECEIPT if str(path) == expected else {}

            with patch("local_receipts.read_receipt_text", return_value=""), patch(
                "local_receipts.reread_receipt_for_matching", side_effect=reread,
            ) as check, patch("local_qwen.local_reader") as text:
                self._respond_locally(text)
                service = ExpenseService(root)
                service.run_full_matching_pipeline(ai=LOCAL_AI)
                self.assertEqual(check.call_count, 6)
                self.assertEqual(check.call_args_list[0].args[0], Path(expected))
                text.return_value.assert_called_once()

            match = load_receipt_line_matches(root)["line-1"]
            self.assertIsNone(match["best_receipt"])
            self.assertIn("More plausible receipts need review", match["reason"])
            self.assertEqual(match["review_receipts"][:2], [expected, candidates[-2]["source_file"]])
            alternatives = service.get_match_review_queue()[0].alternatives
            self.assertEqual([doc.source_file for doc in alternatives[:2]], [expected, candidates[-2]["source_file"]])
        self.build.assert_not_called()

    def test_similar_seller_in_buyer_address_does_not_verify_the_merchant(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "receipt.pdf"
            path.touch()
            stale = {**RECEIPT, "source_file": str(path), "vendor": "Rvier Caffe", "receipt_date": ""}
            with patch(
                "local_receipts.read_receipt_text",
                return_value="Rvier Caffe\nBill to:\nRiver Cafe\nPurchase date: 2026-03-10\nTOTAL USD 18.50",
            ), patch(
                "local_receipts.reread_receipt_for_matching",
                return_value={**stale, "receipt_date": "2026-03-10"},
            ), patch("local_qwen.local_reader") as text:
                self._respond_locally(text)
                result = match_one_expense_line_to_receipts(ai=LOCAL_AI, line=LINE, analyses=[stale], app_dir=root)
                self.assertIsNone(result["best_receipt"])
                self.assertEqual(result["review_receipts"], [str(path)])
                self.assertIn("verified merchant", result["reason"])
                text.return_value.assert_called_once()
        self.build.assert_not_called()

    def test_qwen_repairs_a_split_tender_without_linking_the_overall_total(self):
        import pymupdf

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "split-tender.pdf"
            with pymupdf.open() as pdf:
                pdf.new_page().insert_text(
                    (55, 55), "River Cafe\nPurchase date: 2026/03/10\nTOTAL USD 52.00\nPaid by card USD 18.50",
                )
                pdf.save(path)
            stale = {**RECEIPT, "source_file": str(path), "total_amount": 52.00}
            save_analyses_snapshot(root, [stale])
            line = {**LINE, "transaction_date": "2026-03-10"}
            save_expense_lines_cache(root, [line])
            service = ExpenseService(root)
            with patch("local_receipts.local_reader") as vision, patch("local_qwen.local_reader") as text:
                vision.return_value.return_value = stale
                self._respond_locally(text)
                outcome = service.run_full_matching_pipeline(ai=LOCAL_AI)
                self.assertEqual((outcome["deterministic_updated"], outcome["llm_updated"]), (0, 1))
                self.assertEqual(load_receipt_line_matches(root)["line-1"]["best_receipt"], str(path))
                self.assertEqual(load_analyses_snapshot(root), [stale])

                repaired = {
                    **stale, "card_charged_amount": 18.50, "card_charged_currency": "USD",
                    "explicit_card_charge": True,
                }
                wrong = match_one_expense_line_to_receipts(
                    ai=LOCAL_AI, line={**line, "amount": "52.00"}, analyses=[repaired], app_dir=root,
                )
                self.assertIsNone(wrong["best_receipt"])
        self.build.assert_not_called()

    def test_printed_seller_location_breaks_a_core_evidence_tie_only_on_device(self):
        import pymupdf

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            candidates = []
            for i, header in enumerate(("River Cafe\nWestfield, UT\nBill to\nRiverton, UT", "River Cafe\nRiverton, UT")):
                path = root / f"receipt-{i}.pdf"
                with pymupdf.open() as pdf:
                    pdf.new_page().insert_text((55, 55), header)
                    pdf.save(path)
                candidates.append({**RECEIPT, "source_file": str(path), "vendor": "River Cafe"})
            line = {**LINE, "merchant_location": {"city": "Riverton", "region": "UT"}}
            with patch("local_qwen.local_reader") as model:
                self._respond_locally(model)
                found = match_one_expense_line_to_receipts(ai=LOCAL_AI, line=line, analyses=candidates, app_dir=root)
                self.assertEqual(found["best_receipt"], candidates[1]["source_file"])
                self.assertLess(found["confidence"], 0.85)
                self.assertIn("location", found["reason"])
                self.assertNotIn("Riverton", model.call_args.kwargs["prompt"])
                self._respond_locally(model, preferred="r2")
                wrong_location = match_one_expense_line_to_receipts(
                    ai=LOCAL_AI, line=line, analyses=candidates, app_dir=root,
                )
                self.assertIsNone(wrong_location["best_receipt"])
                self.assertEqual(len(wrong_location["review_receipt_scores"]), 2)
                self._respond_locally(model)
                model.reset_mock()
                still_tied = match_one_expense_line_to_receipts(
                    ai=LOCAL_AI, line=line, analyses=candidates, app_dir=root,
                    transactions=[line, {**line, "line_id": "line-2"}],
                )
                self.assertIsNone(still_tied["best_receipt"])
                self.assertIn("Another transaction", still_tied["reason"])
                model.return_value.assert_called_once()
            self.build.assert_not_called()
            self._respond("match", "r1")
            cloud = match_one_expense_line_to_receipts(
                ai=ReceiptAIConfig("gpt-4.1-mini", "test-key"), line=line, analyses=candidates,
            )
            self.assertEqual(cloud["best_receipt"], candidates[0]["source_file"])
            self.responses.create.assert_called_once()
            self.assertNotIn("Riverton", self.responses.create.call_args.kwargs["input"])

    def test_printed_venue_distinguishes_two_same_city_receipts(self):
        place = {"city": "Riverton", "region": "UT", "venue": "Riverton International Airport"}
        line = {**LINE, "merchant_location": place}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            right, wrong = root / "airport.pdf", root / "station.pdf"
            for path in (right, wrong):
                path.touch()
            options = [{**RECEIPT, "source_file": str(path), "merchant_location": place} for path in (wrong, right)]

            def read_header(path):
                venue = place["venue"] if path == right else "Riverton Rail Terminal"
                return f"River Cafe LLC\n{venue}\nRiverton, UT"

            with patch("local_receipts.read_receipt_text", side_effect=read_header), patch("local_qwen.local_reader") as local:
                self._respond_locally(local)
                result = match_one_expense_line_to_receipts(ai=LOCAL_AI, line=line, analyses=options, app_dir=root)
        self.assertEqual(result["best_receipt"], str(right))
        self.assertIn("Merchant location", result["reason"])

    def test_photo_location_requires_same_day_capture_and_corroborating_charge(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            candidates = []
            for i, capture in enumerate(("2026:03:11 12:00:00", "2026:03:10 12:00:00")):
                exif = Image.Exif()
                exif[ExifTags.Base.DateTimeOriginal] = capture
                exif[ExifTags.IFD.GPSInfo] = {
                    1: "N", 2: (IFDRational(40), IFDRational(30), IFDRational(0)),
                    3: "W", 4: (IFDRational(110), IFDRational(30), IFDRational(0)),
                }
                path = root / f"photo-{i}.jpeg"
                Image.new("RGB", (180, 120), "white").save(path, exif=exif)
                candidates.append({**RECEIPT, "source_file": str(path)})
            line = {**LINE, "merchant_location": {"latitude": 40.5, "longitude": -110.5}}
            with patch("local_qwen.local_reader") as model, patch(
                "local_receipts.reread_receipt_for_matching", return_value={},
            ):
                self._respond_locally(model)
                found = match_one_expense_line_to_receipts(ai=LOCAL_AI, line=line, analyses=candidates, app_dir=root)
                self.assertEqual(found["best_receipt"], candidates[1]["source_file"])
                prompt = model.call_args.kwargs["prompt"]
                self.assertNotIn("110.5", prompt)
                self.assertNotIn("40.5", prompt)
                model.reset_mock()
                not_enough = match_one_expense_line_to_receipts(
                    ai=LOCAL_AI, line={**line, "amount": "42.00"}, analyses=candidates, app_dir=root,
                )
                self.assertIsNone(not_enough["best_receipt"])
                model.assert_not_called()
        self.build.assert_not_called()

    def test_local_matching_recovers_seller_and_date_from_printed_header(self):
        import pymupdf

        for targeted, merchant, vendor, printed, cached_date in (
            (False, "XYZ CONC LINDEN BOOKS", "Terminal Retail XYZ",
             "Terminal Retail XYZ\nLinden Books\nPurchase date: 10 MAR '26 4:32 PM", "2026-03-10"),
            (True, "TST RIVER CAFE HILL", "River Cafe Kitchen",
             "River Cafe Kitchen\nHill Shopping Center\nPurchase date: 10 MAR '26 4:32 PM", ""),
        ):
            with self.subTest(targeted=targeted), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                path = root / "receipt.pdf"
                with pymupdf.open() as pdf:
                    pdf.new_page().insert_text((55, 55), printed + "\nTOTAL USD 18.50")
                    pdf.save(path)
                stale = {**RECEIPT, "source_file": str(path), "vendor": vendor, "receipt_date": cached_date}
                save_analyses_snapshot(root, [stale])
                save_expense_lines_cache(root, [{**LINE, "merchant_name": merchant}])
                svc = ExpenseService(root)
                with patch("local_qwen.local_reader") as text, patch("local_receipts.local_reader") as vision:
                    self._respond_locally(text)
                    outcome = (
                        svc.rescan_lines_for_match(["line-1"], ai=LOCAL_AI) if targeted
                        else svc.run_full_matching_pipeline(ai=LOCAL_AI)
                    )
                    text.return_value.assert_called_once()
                    self.assertIsNone(text.return_value.call_args.args[0])
                    vision.assert_not_called()
                self.assertEqual((outcome["deterministic_updated"], outcome["llm_updated"]), (0, 1))
                linked = load_receipt_line_matches(root)["line-1"]
                self.assertEqual(linked["best_receipt"], str(path))
                self.assertIn("printed store header", linked["reason"])
                self.assertEqual(load_analyses_snapshot(root), [stale])
        self.build.assert_not_called()

    def test_printed_header_does_not_override_conflicting_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "receipt.pdf"
            path.touch()
            stale = {**RECEIPT, "source_file": str(path), "vendor": "Terminal Retail XYZ"}
            line = {**LINE, "merchant_name": "XYZ CONC LINDEN BOOKS"}
            for outlet, printed, total in (
                ("Different Books", "10 MAR '26", "18.50"),
                ("Linden Books", "11 MAR '26", "18.50"),
                ("Linden Books", "03/10/26", "18.50"),
                ("Linden Books", "10 MAR '26", "1,018.50"),
            ):
                with self.subTest(outlet=outlet, date=printed, total=total), patch(
                    "local_receipts.read_receipt_text",
                    return_value=f"Terminal Retail XYZ\n{outlet}\nPurchase date: {printed}\nTOTAL USD {total}",
                ), patch("local_receipts.reread_receipt_for_matching", return_value={}), patch(
                    "local_qwen.local_reader",
                ) as text:
                    self._respond_locally(text)
                    result = match_one_expense_line_to_receipts(ai=LOCAL_AI, line=line, analyses=[stale], app_dir=root)
                    self.assertIsNone(result["best_receipt"])
                    self.assertEqual(result["review_receipts"], [str(path)])
                    text.return_value.assert_called_once()

    def test_verified_header_does_not_break_ties_between_transactions(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "receipt.pdf"
            path.touch()
            stale = {**RECEIPT, "source_file": str(path), "vendor": "Terminal Retail XYZ"}
            line = {**LINE, "merchant_name": "XYZ CONC LINDEN BOOKS"}
            with patch(
                "local_receipts.read_receipt_text",
                return_value="Terminal Retail XYZ\nLinden Books\nPurchase date: 10 MAR '26\nTOTAL USD 18.50",
            ), patch("local_qwen.local_reader") as text:
                self._respond_locally(text)
                result = match_one_expense_line_to_receipts(
                    ai=LOCAL_AI, line=line, analyses=[stale], app_dir=root,
                    transactions=[line, {**line, "line_id": "line-2"}],
                )
                self.assertIsNone(result["best_receipt"])
                self.assertIn("Another transaction", result["reason"])
                text.return_value.assert_called_once()

    def test_matching_notice_distinguishes_existing_links_from_no_new_links(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            save_expense_lines_cache(root, [LINE, {**LINE, "line_id": "line-2", "amount": "30.00"}])
            receipt = _available_receipt(root)
            save_analyses_snapshot(root, [receipt])
            matched = {"best_receipt": receipt["source_file"], "confidence": 0.95}
            save_receipt_line_matches(root, {"line-1": matched})
            outcome = ExpenseService(root).run_full_matching_pipeline(ai=LOCAL_AI)
            self.assertIn("No new receipts were linked. Kept 1 existing receipt link.", outcome["notice"])
            self.assertEqual(load_receipt_line_matches(root)["line-1"], matched)

    def test_delete_receipt_files_clears_links_and_keeps_failed_deletions_for_retry(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            service = ExpenseService(root)
            deleted = {**RECEIPT, "source_file": service.import_uploaded_content("delete.pdf", b"receipt")}
            blocked = _available_receipt(root, "blocked.pdf")
            unregistered = _available_receipt(root, "elsewhere.pdf")
            save_analyses_snapshot(root, [deleted, blocked])
            save_receipt_line_matches(root, {
                "line-1": {"best_receipt": deleted["source_file"], "confidence": 1.0},
                "line-2": {"best_receipt": blocked["source_file"], "confidence": 1.0},
            })
            save_approved_matches(root, {"line-1": {"source_file": deleted["source_file"], "approved": True}})
            paths = [receipt["source_file"] for receipt in (deleted, blocked, unregistered)]
            unlink = Path.unlink

            def unlink_receipt(path, **kwargs):
                if path == Path(blocked["source_file"]):
                    raise PermissionError("Read-only receipt file")
                return unlink(path, **kwargs)

            with patch.object(Path, "unlink", unlink_receipt), self.assertRaisesRegex(OSError, "Could not delete blocked.pdf"):
                service.remove_receipts(paths, delete_files=True)

            self.assertFalse(Path(deleted["source_file"]).exists())
            self.assertTrue(Path(blocked["source_file"]).is_file())
            self.assertTrue(Path(unregistered["source_file"]).is_file())
            self.assertEqual([doc.source_file for doc in service.get_receipts()], [blocked["source_file"]])
            self.assertEqual(load_approved_matches(root), {})
            matches = load_receipt_line_matches(root)
            self.assertIsNone(matches["line-1"]["best_receipt"])
            self.assertEqual(matches["line-2"]["best_receipt"], blocked["source_file"])
            self.assertEqual(service.remove_receipts(paths, delete_files=True), 1)
            self.assertFalse(Path(blocked["source_file"]).exists())

    def test_missing_originals_are_reported_without_blocking_available_matches(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ready = _available_receipt(root)
            stale = str(root / "missing-scanned.pdf")
            missing = str(root / "missing-unscanned.pdf")
            atomic_write_json(root / "state.json", {"receipt_paths": [missing]})
            service = ExpenseService(root)
            save_expense_lines_cache(root, [{**LINE, "transaction_date": RECEIPT["receipt_date"]}])
            stale_scan = {**RECEIPT, "source_file": stale}
            save_analyses_snapshot(root, [stale_scan])
            save_receipt_line_matches(root, {"line-1": {"best_receipt": stale, "confidence": 1.0}})
            save_approved_matches(root, {"line-1": {"source_file": stale, "approved": True}})
            item, = service.get_match_review_queue()
            self.assertIsNone(item.receipt)
            self.assertFalse(item.transaction.approved)
            self.assertTrue(item.transaction.receipt_unavailable)
            with patch("local_receipts.local_reader") as scan:
                notice = service.analyze_receipts(ai=LOCAL_AI)
                scan.assert_not_called()
            self.assertEqual(notice["analyzed"], 0)
            self.assertEqual(notice["unavailable_receipt_count"], 2)

            blocked = service.run_full_matching_pipeline(ai=LOCAL_AI)
            self.assertIn("No available receipts", blocked["error"])
            self.assertEqual(blocked["unavailable_receipt_count"], 2)

            save_analyses_snapshot(root, [ready, stale_scan])
            outcome = service.run_full_matching_pipeline(ai=LOCAL_AI)

            self.assertEqual(outcome["deterministic_updated"], 1)
            self.assertIn("2 original receipt files are unavailable", outcome["notice"])
            item, = service.get_match_review_queue()
            self.assertEqual(item.receipt.source_file, ready["source_file"])
            self.assertEqual(item.transaction.match_status, "high")
            self.assertFalse(item.transaction.approved)
            self.assertEqual(service.remove_receipts([stale, missing]), 2)
            self.assertEqual(ExpenseService(root).get_unavailable_receipt_files(), [])
            self.assertEqual(load_approved_matches(root), {})

    def test_matching_reports_unique_archived_charge_overlap_without_restoring_receipts(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archived = root / "history-source.png"
            archived.write_bytes(b"synthetic archived receipt")
            original = {**LINE, "line_id": "old-id", "amount": "65.00"}
            repeated = {**LINE, "line_id": "old-duplicate", "amount": "44.25"}
            service = ExpenseService(root)
            service.history.create({
                "submitted_at": "2026-03-19",
                "receipts": [{"source_file": str(archived)}],
                "expenses": [
                    {"kind": "credit_card", "raw_line": line, "receipt_sources": [str(archived)]}
                    for line in (original, repeated)
                ],
            })
            archived.unlink()
            save_expense_lines_cache(root, [
                {**original, "line_id": "new-id"},
                {**repeated, "line_id": "duplicate-1"},
                {**repeated, "line_id": "duplicate-2"},
                {**LINE, "transaction_date": RECEIPT["receipt_date"]},
            ])
            save_analyses_snapshot(root, [_available_receipt(root)])

            outcome = service.run_full_matching_pipeline(ai=LOCAL_AI)

            self.assertIn("History lists receipt copies for 1 matching imported charge.", outcome["notice"])
            self.assertIn("Check their Oracle status", outcome["notice"])
            self.assertFalse(archived.exists())
            self.assertFalse(load_receipt_line_matches(root)["new-id"]["best_receipt"])

    def test_auto_match_and_rescan_replace_tied_pdf_suggestions_with_one_unapproved_link(self):
        for ai in (ReceiptAIConfig("gpt-4.1-mini", "test-key"), LOCAL_AI):
            with self.subTest(mode=ai.mode), tempfile.TemporaryDirectory() as temp, patch("local_qwen.local_reader") as local:
                root = Path(temp)
                service = ExpenseService(root)
                scans = [_available_receipt(root, name) for name in ("invoice.pdf", "rental.pdf")]
                paths = [doc["source_file"] for doc in scans]
                save_expense_lines_cache(root, [{**LINE, "transaction_date": RECEIPT["receipt_date"]}])
                for targeted in (False, True):
                    save_analyses_snapshot(root, scans[::-1] if targeted else scans)
                    save_receipt_line_matches(root, {"line-1": {
                        "decision": "review", "review_receipts": paths, "suggestion_scores": dict.fromkeys(paths, 100),
                    }})
                    result = (service.rescan_lines_for_match(["line-1"], ai=ai) if targeted
                              else service.run_full_matching_pipeline(ai=ai))
                    self.assertEqual(result["deterministic_updated"], 1)
                    item, = service.get_match_review_queue()
                    self.assertEqual(item.transaction.match_status, "high")
                    self.assertEqual(item.transaction.match_confidence, 1.0)
                    self.assertEqual(item.receipt.source_file, paths[0])
                    self.assertFalse(item.alternatives)
                    self.assertFalse(load_approved_matches(root))
                local.assert_not_called()
        self.build.assert_not_called()

    def test_matching_selects_one_photo_and_respects_reserved_identical_copies(self):
        for identical, reserved in ((True, False), (True, True), (False, False)):
            with self.subTest(identical=identical, reserved=reserved), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                first, second = root / "receipt.png", root / "second.png"
                image = Image.new("RGB", (180, 120), "white")
                ImageDraw.Draw(image).text((10, 10), "Receipt 123", fill="black")
                image.save(first)
                if not identical:
                    ImageDraw.Draw(image).text((10, 30), "Receipt 124", fill="black")
                metadata = PngImagePlugin.PngInfo()
                metadata.add_text("Comment", "Exported separately")
                image.save(second, pnginfo=metadata)
                self.assertNotEqual(first.read_bytes(), second.read_bytes())

                service = ExpenseService(root)
                save_expense_lines_cache(root, [{**LINE, "transaction_date": RECEIPT["receipt_date"]}])
                save_analyses_snapshot(root, [{**RECEIPT, "source_file": str(p)} for p in (first, second)])
                if reserved:
                    save_approved_matches(root, {"other-line": {"source_file": str(first), "approved": True}})

                with patch("local_qwen.local_reader") as text:
                    self._respond_locally(text)
                    if reserved:
                        result = service.rescan_lines_for_match(["line-1"], ai=LOCAL_AI)
                    else:
                        result = service.run_full_matching_pipeline(ai=LOCAL_AI)
                matched = not reserved
                self.assertEqual(result["deterministic_updated"], int(matched))
                match = load_receipt_line_matches(root)["line-1"]
                self.assertEqual(match.get("best_receipt"), str(first) if matched else None)
                if matched:
                    self.assertEqual(match["confidence"], 1.0)
                    self.assertNotIn("review_receipts", match)
                    self.assertFalse(load_approved_matches(root))
                self.assertTrue(first.is_file() and second.is_file())
        self.build.assert_not_called()

    def test_identical_photos_with_before_and_after_tip_amounts_link_once(self):
        for ai in (ReceiptAIConfig("gpt-4.1-mini", "test-key"), LOCAL_AI):
            with self.subTest(mode=ai.mode), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                authorization, settled = root / "auth.png", root / "settled.png"
                Image.new("RGB", (180, 120), "white").save(authorization)
                settled.write_bytes(authorization.read_bytes())
                line = {
                    **LINE, "merchant_name": "TST *Willow Cafe Midtown",
                    "transaction_date": "2026-03-11", "amount": "56.75",
                }
                scan = {
                    **RECEIPT, "vendor": "Willow Cafe", "total_amount": 56.75,
                    "matched_amount": 56.75, "subtotal": 48, "tax": 3,
                    "card_charged_currency": "USD",
                    "line_items": [{"description": "Gratuity", "amount": 5.75}],
                }
                scans = [
                    {**scan, "source_file": str(authorization), "card_charged_amount": 51},
                    {**scan, "source_file": str(settled), "card_charged_amount": 56.75},
                ]
                save_expense_lines_cache(root, [line])
                save_analyses_snapshot(root, scans)
                service = ExpenseService(root)
                with patch("local_qwen.local_reader") as local:
                    self._respond("review", scores={"r1": 60, "r2": 60})
                    self._respond_locally(local, "review", scores={"r1": 60, "r2": 60})
                    result = service.rescan_lines_for_match(["line-1"], ai=ai)
                    local.assert_not_called()

                self.assertEqual(result["deterministic_updated"], 1)
                self.assertEqual(load_receipt_line_matches(root)["line-1"]["best_receipt"], str(settled))
                self.assertEqual(load_analyses_snapshot(root), scans)
                self.assertTrue(authorization.is_file() and settled.is_file())
        self.build.assert_not_called()

    def test_copy_agreement_ignores_formatting_but_not_charge_or_date_conflicts(self):
        with tempfile.TemporaryDirectory() as temp:
            first, second = Path(temp) / "first.png", Path(temp) / "second.png"
            Image.new("RGB", (180, 120), "white").save(first)
            second.write_bytes(first.read_bytes())
            original = {
                **RECEIPT, "source_file": str(first),
                "line_items": [{"description": "Meal", "amount": 16}, {"description": "Tip", "amount": 2.5}],
            }
            equivalent = {
                **original, "source_file": str(second), "vendor": "RIVER CAFE",
                "line_items": [{"description": "Gratuity", "amount": 2.5, "currency": "USD"},
                               {"description": "Lunch", "amount": "16.00"}],
            }
            line = {**LINE, "transaction_date": "2026-03-11"}
            for change in (
                {},
                {"receipt_date": "2026-03-11"},
                {"card_charged_amount": 16, "card_charged_currency": "USD", "explicit_card_charge": True},
            ):
                with self.subTest(change=change):
                    scans = [original, {**equivalent, **change}]
                    result = distinct_matching_photos(
                        [line], scans, {}, set(), include_local_checks=True,
                        on_warning=self.fail, cancelled=lambda: False,
                    )
                    self.assertEqual(result, scans if change else [original])

    def test_selected_rescan_can_use_the_other_payment_but_not_a_reserved_photo_copy(self):
        for ai in (ReceiptAIConfig("gpt-4.1-mini", "test-key"), LOCAL_AI):
            with self.subTest(mode=ai.mode), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                original, copy = root / "ride.png", root / "copy.png"
                Image.new("RGB", (180, 120), "white").save(original)
                copy.write_bytes(original.read_bytes())
                line = {**LINE, "merchant_name": "Example Rides", "transaction_date": "2026-03-10", "amount": "18.50"}
                scan = {
                    **RECEIPT, "source_file": str(original), "vendor": line["merchant_name"], "total_amount": 22.50,
                    "card_payments": [
                        {"amount": 18.5, "currency": "USD", "label": "Fare charged"},
                        {"amount": 4, "currency": "USD", "label": "Tip charged"},
                    ],
                }
                svc = ExpenseService(root)
                save_expense_lines_cache(root, [line])
                save_analyses_snapshot(root, [scan])
                self.assertEqual(svc.run_full_matching_pipeline(ai=ai)["deterministic_updated"], 1)
                svc.approve_match(line["line_id"])
                tip = {**line, "line_id": "tip", "amount": "4.00"}
                duplicate = {**line, "line_id": "another-fare"}
                save_expense_lines_cache(root, [line, tip, duplicate])
                save_analyses_snapshot(root, [{**scan, "source_file": str(copy)}, scan])
                reopened = ExpenseService(root)
                self.assertEqual(reopened.rescan_lines_for_match(["tip", "another-fare"], ai=ai)["deterministic_updated"], 1)
                matches = load_receipt_line_matches(root)
                self.assertEqual(matches["tip"]["best_receipt"], str(original))
                self.assertEqual(matches["tip"]["receipt_payment"], "USD:4")
                self.assertFalse(matches["another-fare"]["best_receipt"])
                approval = load_approved_matches(root)[line["line_id"]]
                self.assertEqual(approval["receipt_payment"], "USD:18.5")
                with self.assertRaisesRegex(ValueError, "already linked"):
                    reopened.set_manual_match("another-fare", str(original))
        self.build.assert_not_called()

    def test_near_amount_and_similar_merchant_reach_both_scorers_without_a_date(self):
        place = {"city": "Riverton", "region": "UT"}
        line = {**LINE, "merchant_location": place}
        scan = {**RECEIPT, "vendor": "Rvier Caffe", "receipt_date": "", "total_amount": 18.70, "merchant_location": place}
        self._respond("match", "r1")
        for ai in (ReceiptAIConfig("gpt-4.1-mini", "test-key"), LOCAL_AI):
            with self.subTest(mode=ai.mode), patch("local_qwen.local_reader") as local:
                self._respond_locally(local)
                result = match_one_expense_line_to_receipts(ai=ai, line=line, analyses=[scan], app_dir=Path("/sample"))
                self.assertIsNone(result["best_receipt"])
                self.assertEqual(result["review_receipt_scores"], {scan["source_file"]: 94})
                request = (
                    local.call_args.kwargs["prompt"] if ai.mode == "local" else self.responses.create.call_args.kwargs["input"]
                )
                details = json.loads(request.split("\n\n", 1)[1])["receipts"]["r1"]
                self.assertTrue(details["merchant_place_agrees"])
                self.assertTrue(details["review_only"])
                self.assertNotIn("Riverton", request)

    def test_payment_reread_can_confirm_an_exact_final_charge_without_guessing_from_the_transaction(self):
        import pymupdf

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "receipt.pdf"
            with pymupdf.open() as pdf:
                pdf.new_page().insert_text((45, 50), "RIVER CAFE\nPurchase date: 2026-03-15\nFinal total: USD 18.50")
                pdf.save(path)
            stale = {**RECEIPT, "source_file": str(path), "receipt_date": LINE["transaction_date"], "total_amount": 15}
            with patch("local_receipts.local_reader") as vision, patch("local_qwen.local_reader") as scoring:
                vision.return_value.return_value = {"vendor": "", "receipt_date": "", "total_amount": None}
                self._respond_locally(scoring)
                linked = match_one_expense_line_to_receipts(ai=LOCAL_AI, line=LINE, analyses=[stale], app_dir=root)
                self.assertEqual(linked["best_receipt"], str(path))
                self.assertIn("focuses on the payment section", vision.call_args.kwargs["prompt"])
        self.build.assert_not_called()

    def test_payment_reread_does_not_promote_a_card_charge_when_the_original_total_conflicts(self):
        import pymupdf

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "receipt.pdf"
            with pymupdf.open() as pdf:
                pdf.new_page().insert_text((45, 50), "RIVER CAFE\nPurchase date: 2026-03-15\nFinal total: USD 12.50")
                pdf.save(path)
            stale = {**RECEIPT, "source_file": str(path), "receipt_date": LINE["transaction_date"], "total_amount": 15}
            with patch("local_receipts.local_reader") as vision, patch("local_qwen.local_reader") as scoring:
                vision.return_value.return_value = {
                    "total_amount": 18.50, "currency": "USD",
                    "card_charged_amount": 18.50, "card_charged_currency": "USD", "card_charge_label": "Paid by card",
                }
                self._respond_locally(scoring)
                result = match_one_expense_line_to_receipts(ai=LOCAL_AI, line=LINE, analyses=[stale], app_dir=root)
                self.assertIn("focuses on the payment section", vision.call_args.kwargs["prompt"])
                self.assertIsNone(result["best_receipt"])

    def test_rescan_counts_transactions_without_model_candidates_in_progress_and_summary(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            line = {**LINE, "transaction_date": RECEIPT["receipt_date"]}
            save_expense_lines_cache(root, [
                line, {**line, "line_id": "review", "amount": "25.00"},
                {**line, "line_id": "no-candidate", "merchant_name": "Another Merchant", "amount": "50.00"},
                {**line, "line_id": "protected"},
            ])
            save_analyses_snapshot(root, [
                _available_receipt(root), _available_receipt(root, "other.pdf", vendor="Oak Pharmacy", total_amount=25),
            ])
            service = ExpenseService(root)
            service.mark_receipt_missing("protected")
            self._respond("review", scores={"r1": 45})
            events = ActivityLog()
            messages = []
            with patch("web.activity_log.activity_log", events):
                service.rescan_lines_for_match(
                    ["line-1", "review", "no-candidate", "protected"], messages.append,
                    ai=ReceiptAIConfig("gpt-4.1-mini", "test-key"),
                )

            self.responses.create.assert_called_once()
            self.assertEqual(events.get_state()["progress_label"], "4/4 selected · 3 checked · 1 marked missing")
            self.assertIn(
                "Rescan complete: 4 selected. Checked 3. Kept 1 marked missing. 1 linked by rules; OpenAI scored 1 (0 linked); "
                "1 had no qualifying receipt candidates.",
                messages,
            )
            self.assertEqual(load_receipt_line_matches(root)["no-candidate"]["decision"], "no_match")

    def test_zero_matches_keeps_qwens_review_score_and_missing_input_notice(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            service = ExpenseService(root)
            scanned = root / "scanned.jpg"
            unscanned = root / "unscanned.jpg"
            scanned.touch()
            unscanned.touch()
            atomic_write_json(root / "state.json", {"receipt_paths": [str(scanned), str(unscanned)]})
            save_expense_lines_cache(root, [LINE])
            save_analyses_snapshot(root, [{
                **RECEIPT, "source_file": str(scanned), "receipt_date": None, "vendor": "Unrelated Vendor",
            }])
            messages = []
            with patch("local_qwen.local_reader") as factory:
                self._respond_locally(factory, "review", None, scores={"r1": 16})
                summary = service.run_full_matching_pipeline(messages.append, ai=LOCAL_AI)
                factory.return_value.assert_called_once()
            self.assertEqual((summary["deterministic_updated"], summary["llm_updated"]), (0, 0))
            self.assertIn("Choose a receipt manually", summary["notice"])
            self.assertIn("Scan the 1 unreviewed receipt", summary["notice"])
            self.assertIn("1 scanned receipt", summary["notice"])
            self.assertIn("REVIEW REQUIRED: " + summary["notice"], messages)
            match = load_receipt_line_matches(root)["line-1"]
            self.assertIsNone(match["best_receipt"])
            self.assertEqual(match["review_receipts"], [str(scanned)])
            self.assertEqual(match["review_receipt_scores"][str(scanned)], 16)
        self.build.assert_not_called()

    def test_cancelled_qwen_rescan_keeps_unfinished_lines_unchanged(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            service = ExpenseService(root)
            receipt = _available_receipt(root)
            other_receipt = _available_receipt(root, "old.pdf", vendor="Oak Cafe", total_amount=40.0)
            old = {"best_receipt": other_receipt["source_file"], "confidence": 0.75}
            save_expense_lines_cache(root, [
                LINE, {**LINE, "line_id": "line-2", "merchant_name": "Oak Cafe", "amount": "40.00"},
            ])
            save_analyses_snapshot(root, [receipt, other_receipt])
            save_receipt_line_matches(root, {"line-2": old})
            finished = {"decision": "match", "candidate_scores": {"r1": 94}, "translated_merchant_name": None}
            replies = iter([finished])

            def read(_picture, cancelled):
                if (reply := next(replies, None)) is not None:
                    return reply
                activity_log.request_cancel()
                self.assertTrue(cancelled())
                raise LocalScanCancelled()

            self.addCleanup(activity_log.clear_cancel)
            with patch("local_qwen.local_reader", return_value=read):
                self.assertEqual(service.rescan_lines_for_match(["line-1", "line-2"], ai=LOCAL_AI)["llm_updated"], 1)
            saved = load_receipt_line_matches(root)
            self.assertEqual(saved["line-1"]["best_receipt"], receipt["source_file"])
            self.assertEqual(saved["line-2"], old)
        self.build.assert_not_called()

    def test_web_rescan_removes_only_the_unapproved_old_link_and_persists_review_reason(self):
        self._respond("review", reason="Rejected river.pdf")
        with tempfile.TemporaryDirectory() as temp:
            app_dir = Path(temp)
            service = ExpenseService(app_dir)
            other_line = {**LINE, "line_id": "line-2", "merchant_name": "Oak Cafe"}
            receipt = _available_receipt(app_dir)
            other_receipt = _available_receipt(app_dir, "approved.pdf", vendor="Oak Cafe")
            save_expense_lines_cache(app_dir, [LINE, other_line])
            save_analyses_snapshot(app_dir, [receipt, other_receipt])
            initial = {
                "line-1": {"best_receipt": receipt["source_file"], "confidence": 0.9},
                "line-2": {"best_receipt": other_receipt["source_file"], "confidence": 0.9},
            }
            save_receipt_line_matches(app_dir, initial)
            save_approved_matches(app_dir, {"line-2": {"source_file": other_receipt["source_file"], "approved": True}})
            summary = service.rescan_lines_for_match(
                ["line-1", "line-2"], ai=ReceiptAIConfig("gpt-4.1-mini", "test-key"),
            )
            self.assertEqual(summary, {"deterministic_updated": 0, "llm_updated": 0})
            saved = load_receipt_line_matches(app_dir)
            self.assertIsNone(saved["line-1"]["best_receipt"])
            self.assertIn("Review needed", saved["line-1"]["reason"])
            self.assertEqual(saved["line-2"], initial["line-2"])

    def test_local_matching_learns_archived_alias_and_lists_weak_candidate_without_linking(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            service = ExpenseService(root)
            old_path = root / "historical.pdf"
            old_path.write_bytes(b"synthetic archived receipt")
            service.history.create({
                "submitted_at": "2026-03-10",
                "expenses": [{
                    "kind": "credit_card", "merchant": "Different Billing Alias",
                    "approval": {"approved": True, "source_file": str(old_path)},
                }],
                "receipts": [{"source_file": str(old_path), "analysis": RECEIPT}],
            })
            new = {**LINE, "merchant_name": "Different Billing Alias", "transaction_date": RECEIPT["receipt_date"]}
            weak = {**new, "line_id": "line-2", "merchant_name": "Unrelated Vendor", "amount": "40.00"}
            receipt = _available_receipt(root)
            uncertain = _available_receipt(root, "uncertain.gif", total_amount=40.0)
            reserved = _available_receipt(root, "reserved.pdf", total_amount=40.0)
            save_expense_lines_cache(root, [new, weak])
            save_analyses_snapshot(root, [receipt, uncertain, reserved])
            save_approved_matches(root, {"protected": {"source_file": reserved["source_file"], "approved": True}})
            with patch("local_qwen.local_reader") as text:
                self._respond_locally(text, "review", None)
                summary = service.run_full_matching_pipeline(ai=LOCAL_AI)
            self.assertEqual(summary, {"deterministic_updated": 1, "llm_updated": 0, "total": 2})
            saved = load_receipt_line_matches(root)
            self.assertEqual(saved["line-1"]["best_receipt"], receipt["source_file"])
            self.assertIsNone(saved["line-2"]["best_receipt"])
            self.assertEqual(saved["line-2"]["review_receipts"], [uncertain["source_file"]])
            self.build.assert_not_called()


class MatchedExpenseDetailsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.service = ExpenseService(self.root)
        self.client = MagicMock()
        self.responses = self.client.__enter__.return_value.responses
        factory = patch("browser_automation.build_openai_client", return_value=self.client)
        factory.start()
        self.addCleanup(factory.stop)
        self.options = ["Corporate lodging", "Employee meals"]

    def test_auto_match_and_rescan_generate_details_only_for_the_leading_suggestion(self):
        atomic_write_json(self.service._settings_path(), {"portal_expense_types": self.options})
        save_expense_lines_cache(self.root, [LINE])
        first = _available_receipt(self.root, "first.pdf", vendor="Cafe One",
                                   purchased_items=[{"description": "Two coffees"}], receipt_date=LINE["transaction_date"])
        second = _available_receipt(self.root, "second.pdf", vendor="Cafe Two", purchase_facts=["One sandwich"])
        save_analyses_snapshot(self.root, [second, first])
        reply = {"expense_type": "Employee meals", "description": "Two coffees at Cafe One"}
        self.responses.create.return_value.output_text = json.dumps(reply)
        scores = {first["source_file"]: 90, second["source_file"]: 40}
        decision = {"best_receipt": None, "decision": "review", "reason": "Check seller",
                    "review_receipts": list(scores), "review_receipt_scores": scores}
        cloud = ReceiptAIConfig("test-model", "test-key")
        local = LOCAL_AI
        with patch("receipt_matching.match_one_expense_line_to_receipts", return_value=decision), patch(
            "local_receipts.read_receipt_details_locally", return_value=[reply],
        ) as read:
            for ai in (cloud, local):
                for targeted in (False, True):
                    with self.subTest(mode=ai.mode, targeted=targeted):
                        if targeted:
                            self.service.rescan_lines_for_match(["line-1"], ai=ai)
                        else:
                            self.service.run_full_matching_pipeline(ai=ai)
                        item, = self.service.get_match_review_queue()
                        self.assertEqual(item.display_receipt.source_file, first["source_file"])
                        self.assertEqual(item.transaction.expense_type, "Employee meals")
                        self.assertEqual(item.transaction.rich_description, reply["description"])
                        # The leading scan has the exact charge and day. Matching and Submit
                        # resolve it without changing the saved review or approving on read.
                        self.assertEqual(item.receipt.source_file, first["source_file"])
                        self.assertEqual(item.transaction.match_status, "medium")
                        self.assertFalse(item.transaction.approved)
                        self.assertEqual(self.service.approve_all_high_confidence(), 0)
                        saved = load_receipt_line_matches(self.root)["line-1"]
                        self.assertNotIn("suggested_expense_type", saved)
                        self.assertNotIn("rich_description", saved)
                        self.assertFalse(load_approved_matches(self.root))
            self.assertEqual(read.call_count, 2)
            self.assertIsNone(read.call_args.args[0])
            self.assertIn("Two coffees", read.call_args.args[2])
            self.assertNotIn("One sandwich", read.call_args.args[2])
            self.assertEqual(self.responses.create.call_count, 2)
            request = self.responses.create.call_args.kwargs
            self.assertNotIn(str(self.root), request["input"])
            self.assertIn("Two coffees", request["input"])
            self.assertNotIn("One sandwich", request["input"])

    def test_sparse_preview_reopens_the_original_locally_to_generate_details(self):
        receipt = _available_receipt(self.root, "sparse.jpg", purchase_facts=["Coffee shop"])
        with patch("local_receipts.read_receipt_details_locally", return_value=[{
            "expense_type": "Employee meals", "description": "Two coffees",
        }]) as read:
            details = suggest_receipt_details(
                LINE, receipt, self.options, LOCAL_AI, self.root, provisional=True,
                cancel_check=lambda: False, on_warning=self.fail,
            )
        self.assertEqual(read.call_args.args[0], Path(receipt["source_file"]))
        self.assertIn("description", read.call_args.args[3]["properties"])
        self.assertEqual(details, {"suggested_expense_type": "Employee meals", "rich_description": "Two coffees"})

    def test_manual_descriptions_use_linked_receipts_without_replacing_the_business_purpose(self):
        store = self.service.manual_expenses
        cash = store.save(
            kind="cash", transaction_date="2026-07-12", description="Conference errand",
            merchant="Sample Garage", expense_type="Parking", amount="12.00",
        )
        mileage = store.save(
            kind="mileage", transaction_date=cash.date, description="Appointment", miles="10.5",
        )
        entries = {"cash": cash, "mileage": mileage}
        descriptions = {"cash": "Parking at Sample Garage", "mileage": "10.5-mile trip to Riverside"}
        scans = [
            _available_receipt(
                self.root, "parking.pdf", vendor=cash.merchant, receipt_date=cash.date,
                total_amount=12, purchase_facts=["Covered parking"],
            ),
            _available_receipt(
                self.root, "trip.pdf", receipt_date=mileage.date, trip_miles=10.5,
                purchase_facts=["Destination: Riverside"],
            ),
        ]
        save_analyses_snapshot(self.root, scans)
        self.service.set_manual_match(mileage.matching_id, scans[1]["source_file"])

        def describe(**request):
            inputs = json.loads(request["input"])
            transaction = inputs["transaction"]
            kind = transaction["manual_kind"]
            self.assertNotIn(entries[kind].description, request["input"])
            self.assertNotIn(str(self.root), request["input"])
            if kind == "mileage":
                self.assertEqual(transaction["miles"], "10.5")
                self.assertEqual(inputs["printed_trip_miles"], 10.5)
                self.assertNotIn("amount", transaction)
            else:
                self.assertEqual(transaction["expense_type"], "Parking")
            return SimpleNamespace(output_text=json.dumps({
                "expense_type": None, "description": descriptions[kind],
            }))

        self.responses.create.side_effect = describe
        ai = ReceiptAIConfig("fixture", "test-key")
        self.service.run_full_matching_pipeline(ai=ai)
        reopened = ExpenseService(self.root)
        for row in reopened.get_transactions(include_manual=True):
            draft = row.manual_draft
            self.assertEqual(draft, entries[draft.kind])
            self.assertEqual(row.rich_description, descriptions[draft.kind])
        self.assertEqual(self.responses.create.call_count, 2)
        generated = reopened.generate_match_description(
            mileage.matching_id, scans[1]["source_file"], ai, cancel_check=lambda: False, on_warning=self.fail,
        )
        self.assertEqual(generated, descriptions["mileage"])
        self.assertEqual(store.list(), [cash, mileage])
        reopened.update_transaction_details(cash.matching_id, description=descriptions["cash"])
        self.assertEqual(store.list()[0].description, descriptions["cash"])
        self.assertTrue(reopened.get_receipt_by_path(scans[0]["source_file"]).matched)

    def test_preview_details_follow_the_receipt_and_respect_settings_and_manual_choice(self):
        save_expense_lines_cache(self.root, [LINE])
        docs = [_available_receipt(self.root, name) for name in ("a.pdf", "b.pdf")]
        save_analyses_snapshot(self.root, docs)
        first, second = [s["source_file"] for s in docs]
        preview = {"source_file": first, "suggested_expense_type": "Employee meals", "rich_description": "Two coffees"}
        row = {"decision": "review", "reason": "Check seller", "review_receipts": [first, second],
               "suggestion_scores": {first: 100, second: 72}, "suggestion_details": preview}
        save_receipt_line_matches(self.root, {"line-1": row})
        atomic_write_json(self.service._settings_path(), {"portal_expense_types": ["Different category"]})
        item, = self.service.get_match_review_queue()
        self.assertEqual((item.transaction.expense_type, item.transaction.rich_description), ("", "Two coffees"))
        self.assertEqual(item.display_status, "high")
        self.assertEqual(self.service.approve_all_high_confidence(), 0)
        atomic_write_json(self.service._settings_path(), {
            "portal_expense_types": self.options, "generate_rich_descriptions": False,
        })
        save_receipt_line_matches(self.root, {"line-1": {**row, "review_receipts": [second, first]}})
        item, = self.service.get_match_review_queue()
        self.assertEqual((item.transaction.expense_type, item.transaction.rich_description), ("", ""))
        self.assertEqual(item.suggestion_score, 72)
        self.service.set_manual_match("line-1", second)
        chosen = load_receipt_line_matches(self.root)["line-1"]
        self.assertNotIn("rich_description", chosen)
        self.assertNotIn("suggested_expense_type", chosen)
        save_receipt_line_matches(self.root, {"line-1": row})
        self.service.set_manual_match("line-1", first)
        chosen = load_receipt_line_matches(self.root)["line-1"]
        self.assertEqual(chosen["rich_description"], "Two coffees")
        self.assertEqual(chosen["suggested_expense_type"], "Employee meals")

    def test_description_uses_printed_venue_without_camera_metadata(self):
        receipt = {
            **RECEIPT,
            "photo_taken_date": "2026-03-16",
            "merchant_location": {"city": "Riverton", "venue": "Riverton International Airport", "latitude": "40.1234"},
        }
        reply = "Food purchase at Riverton International Airport"
        self.responses.create.return_value.output_text = json.dumps({
            "expense_type": None, "description": reply,
        })
        result = suggest_receipt_details(
            LINE, receipt, self.options, ReceiptAIConfig("test-model", "test-key"),
            self.root, cancel_check=lambda: False, on_warning=self.fail,
        )
        sent = self.responses.create.call_args.kwargs["input"]
        self.assertEqual(json.loads(sent)["printed_merchant_place"], {
            "city": "Riverton", "venue": "Riverton International Airport",
        })
        self.assertNotIn("40.1234", sent)
        self.assertNotIn("2026-03-16", sent)
        self.assertEqual(result["rich_description"], reply)

    def test_matching_categorizes_two_charges_at_the_same_merchant_from_the_receipt(self):
        atomic_write_json(self.service._settings_path(), {
            "portal_expense_types": self.options, "generate_rich_descriptions": False,
        })
        atomic_write_json(self.root / "vendor_expense_types.json", {"marriott": "Corporate lodging"})
        room = {**LINE, "line_id": "room", "merchant_name": "Marriott", "amount": "250.00"}
        dinner = {**room, "line_id": "dinner", "amount": "46.00"}
        save_expense_lines_cache(self.root, [room, dinner])
        save_analyses_snapshot(self.root, [
            _available_receipt(
                self.root, "room.pdf", vendor="Marriott", total_amount=250,
                receipt_date=LINE["transaction_date"], purchase_facts=["2 room nights", "Munich"],
            ),
            _available_receipt(
                self.root, "dinner.pdf", vendor="Marriott", total_amount=46,
                receipt_date=LINE["transaction_date"], notes="private text",
                purchase_facts=["3 entrees", "19:15 local", "Munich"],
            ),
        ])

        def model(**request):
            payload = json.loads(request["input"])
            self.assertEqual(payload["transaction"]["merchant_name"], "Marriott")
            self.assertNotIn(str(self.root), request["input"])
            self.assertNotIn("private text", request["input"])
            self.assertIn("city or county", request["instructions"])
            result = (
                {"expense_type": "Employee meals", "description": "Dinner with 3 entrees in Munich"}
                if "3 entrees" in payload["purchase_facts"] else
                {"expense_type": "Corporate lodging", "description": "2-night stay at Marriott in Munich"}
            )
            response = MagicMock()
            response.output_text = json.dumps(result)
            return response

        self.responses.create.side_effect = model
        with patch.object(self.service, "_get_openai_key", return_value="test-key"):
            result = self.service.run_full_matching_pipeline()
        self.assertEqual(result["deterministic_updated"], 2)
        saved = load_receipt_line_matches(self.root)
        self.assertEqual(saved["room"]["suggested_expense_type"], "Corporate lodging")
        self.assertEqual(saved["dinner"]["suggested_expense_type"], "Employee meals")
        self.assertEqual(saved["dinner"]["rich_description"], "Dinner with 3 entrees in Munich")
        self.assertEqual(self.responses.create.call_count, 2)

    def test_description_does_not_require_oracle_expense_types(self):
        save_expense_lines_cache(self.root, [LINE])
        save_analyses_snapshot(self.root, [_available_receipt(
            self.root, receipt_date=LINE["transaction_date"], purchase_facts=["3 entrees"],
        )])
        self.responses.create.return_value.output_text = json.dumps({
            "expense_type": None, "description": "Dinner with 3 entrees",
        })
        ai = ReceiptAIConfig("test-model", "test-key")
        self.service.run_full_matching_pipeline(ai=ai)
        match = load_receipt_line_matches(self.root)[LINE["line_id"]]
        self.assertEqual(match["rich_description"], "Dinner with 3 entrees")
        self.assertNotIn("suggested_expense_type", match)

        self.service.run_full_matching_pipeline(ai=ai)
        self.responses.create.assert_called_once()

    def test_description_limit_and_exact_oracle_category_are_validated_independently(self):
        receipt = {**RECEIPT, "purchase_facts": ["Restaurant purchase at 19:00"]}
        ai = ReceiptAIConfig("test-model", "test-key")
        warnings = []
        for size in (299, 300):
            with self.subTest(size=size):
                self.responses.create.return_value.output_text = json.dumps({
                    "expense_type": "Invented category", "description": "X" * size,
                })
                details = suggest_receipt_details(
                    LINE, receipt, self.options, ai, self.root,
                    cancel_check=lambda: False, on_warning=warnings.append,
                )
                self.assertNotIn("suggested_expense_type", details)
                self.assertEqual(len(details.get("rich_description", "")), 299 if size == 299 else 0)
        self.assertTrue(any("unavailable expense type" in warning for warning in warnings))
        self.assertTrue(any("under 300 characters" in warning for warning in warnings))

    def test_category_only_when_receipt_has_no_purchase_details(self):
        self.responses.create.return_value.output_text = '{"expense_type":"Employee meals"}'
        warnings = []
        details = suggest_receipt_details(
            LINE, RECEIPT, self.options,
            ReceiptAIConfig("test-model", "test-key"), self.root,
            cancel_check=lambda: False, on_warning=warnings.append,
        )
        self.assertEqual(details, {"suggested_expense_type": "Employee meals"})
        self.assertTrue(any("Rescan this receipt" in warning for warning in warnings))
        request = self.responses.create.call_args.kwargs
        self.assertNotIn("description", request["text"]["format"]["schema"]["properties"])

    def test_receipt_rejected_during_inference_does_not_get_its_suggestion_back(self):
        atomic_write_json(self.service._settings_path(), {"portal_expense_types": self.options})
        save_expense_lines_cache(self.root, [LINE])
        save_analyses_snapshot(self.root, [_available_receipt(
            self.root, receipt_date=LINE["transaction_date"], purchase_facts=["3 entrees"],
        )])

        def model(**_):
            self.service.reject_match(LINE["line_id"])
            response = MagicMock()
            response.output_text = '{"expense_type":"Employee meals","description":"Dinner with 3 entrees"}'
            return response

        self.responses.create.side_effect = model
        self.service.run_full_matching_pipeline(ai=ReceiptAIConfig("test-model", "test-key"))
        match = load_receipt_line_matches(self.root)[LINE["line_id"]]
        self.assertIsNone(match["best_receipt"])
        self.assertNotIn("suggested_expense_type", match)
        self.assertNotIn("rich_description", match)
