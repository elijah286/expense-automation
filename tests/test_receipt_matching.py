import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import ExifTags, Image, ImageDraw, PngImagePlugin
from PIL.TiffImagePlugin import IFDRational

from expense_lines_cache import (
    load_analyses_snapshot,
    load_receipt_line_matches,
    save_analyses_snapshot,
    save_approved_matches,
    save_expense_lines_cache,
    save_receipt_line_matches,
)
from local_qwen import LOCAL_MODEL_NAME, LocalScanCancelled
from matching.receipt_details import suggest_receipt_details
from persistence.atomic_json import atomic_write_json
from receipt_ai import ReceiptAIConfig
from receipt_matching import match_one_expense_line_to_receipts
from web.activity_log import activity_log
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


class ReceiptMatchingTests(unittest.TestCase):
    def setUp(self):
        self.sdk = MagicMock()
        self.responses = self.sdk.__enter__.return_value.responses
        mocked_client = patch("receipt_matching.build_openai_client", return_value=self.sdk)
        self.build = mocked_client.start()
        self.addCleanup(mocked_client.stop)

    def _respond(self, decision, candidate_id=None, **extra):
        self.responses.create.return_value.output_text = json.dumps({
            "decision": decision, "candidate_id": candidate_id, **extra,
        })

    def _match(self, analyses, transactions=None):
        return match_one_expense_line_to_receipts(
            ai=ReceiptAIConfig("gpt-4.1-mini", "test-key"), line=LINE, analyses=analyses,
            transactions=transactions,
        )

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
        self.assertEqual(fmt["schema"]["properties"]["candidate_id"]["enum"], ["r1", None])

    def test_conflicts_guessed_fx_and_ties_can_never_create_a_link(self):
        for label, analyses, transactions in (
            ("wrong merchant", [{**RECEIPT, "vendor": "Oak Cafe"}], None),
            ("old receipt", [{**RECEIPT, "receipt_date": "2026-01-10"}], None),
            ("unknown date", [{**RECEIPT, "receipt_date": None}], None),
            ("guessed FX", [{**RECEIPT, "currency": "EUR", "estimated_usd_total": 18.50}], None),
            ("two receipts", [RECEIPT, {**RECEIPT, "source_file": "/sample/copy.pdf"}], None),
            ("two transactions", [RECEIPT], [LINE, {**LINE, "line_id": "line-2"}]),
        ):
            with self.subTest(case=label):
                result = self._match(analyses, transactions)
                self.assertIsNone(result["best_receipt"])
                self.assertEqual(result["decision"], "review")
        self.build.assert_not_called()

    def test_model_cannot_override_a_review_only_candidate_or_invent_an_id(self):
        alternate = {**RECEIPT, "source_file": "/sample/other.pdf", "vendor": "Oak Cafe"}
        self._respond("match", "r2")
        self.assertIsNone(self._match([RECEIPT, alternate])["best_receipt"])
        self._respond("match", "invented")
        with self.assertRaisesRegex(RuntimeError, "outside the shortlist"):
            self._match([RECEIPT, alternate])

    def test_qwen_uses_the_same_text_shortlist_and_link_checks_as_openai(self):
        alternate = {**RECEIPT, "source_file": "/sample/other.pdf", "vendor": "Oak Cafe"}
        self._respond("match", "r1")
        cloud = self._match([RECEIPT, alternate])
        request = self.responses.create.call_args.kwargs
        self.build.reset_mock()
        cancelled = lambda: False
        with patch("local_qwen.local_reader") as factory:
            read = factory.return_value
            read.return_value = {"decision": "match", "candidate_id": "r1", "translated_merchant_name": None}

            def local_match():
                return match_one_expense_line_to_receipts(
                    ai=LOCAL_AI, app_dir=Path("/synthetic"), line=LINE, analyses=[RECEIPT, alternate],
                    cancel_check=cancelled,
                )

            self.assertEqual(local_match(), cloud)
            self.assertEqual(factory.call_args.kwargs, {
                "prompt": request["input"], "schema": request["text"]["format"]["schema"],
            })
            read.assert_called_once_with(None, cancelled)
            for decision in (
                {"decision": "match", "candidate_id": "r2"},
                {"decision": "review", "candidate_id": None},
            ):
                read.return_value = {**decision, "translated_merchant_name": None}
                self.assertIsNone(local_match()["best_receipt"])
            read.return_value["candidate_id"] = "invented"
            read.return_value["decision"] = "match"
            with self.assertRaisesRegex(RuntimeError, "outside the shortlist"):
                local_match()
        self.build.assert_not_called()

    def test_qwen_second_pass_links_a_corroborated_match_in_both_entry_points(self):
        for targeted in (False, True):
            with self.subTest(targeted=targeted), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                service = ExpenseService(root)
                save_expense_lines_cache(root, [LINE])
                save_analyses_snapshot(root, [RECEIPT])
                with patch("local_qwen.local_reader") as factory:
                    factory.return_value.return_value = {
                        "decision": "match", "candidate_id": "r1", "translated_merchant_name": None,
                    }
                    summary = (
                        service.rescan_lines_for_match(["line-1"], ai=LOCAL_AI) if targeted
                        else service.run_full_matching_pipeline(ai=LOCAL_AI)
                    )
                self.assertEqual((summary["deterministic_updated"], summary["llm_updated"]), (0, 1))
                saved = load_receipt_line_matches(root)
                self.assertEqual(saved["line-1"]["best_receipt"], RECEIPT["source_file"])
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
                    text.return_value.return_value = {
                        "decision": "match", "candidate_id": "r1", "translated_merchant_name": None,
                    }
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
                result = ExpenseService(root).run_full_matching_pipeline(ai=LOCAL_AI)
                vision.return_value.assert_called_once()
                text.assert_not_called()
            self.assertEqual((result["deterministic_updated"], result["llm_updated"]), (0, 0))
            for match in load_receipt_line_matches(root).values():
                self.assertIsNone(match["best_receipt"])
                self.assertEqual(match["review_receipts"], [str(path)])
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
                    result = match_one_expense_line_to_receipts(ai=LOCAL_AI, line=LINE, analyses=[stale], app_dir=root)
                    vision.return_value.assert_called_once()
                    text.assert_not_called()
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
                    text.return_value.return_value = {
                        "decision": "match", "candidate_id": "r1", "translated_merchant_name": None,
                    }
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
                service = ExpenseService(root)
                service.run_full_matching_pipeline(ai=LOCAL_AI)
                self.assertEqual(check.call_count, 6)
                self.assertEqual(check.call_args_list[0].args[0], Path(expected))
                text.assert_not_called()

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
                result = match_one_expense_line_to_receipts(ai=LOCAL_AI, line=LINE, analyses=[stale], app_dir=root)
                self.assertIsNone(result["best_receipt"])
                self.assertEqual(result["review_receipts"], [str(path)])
                self.assertIn("verified merchant", result["reason"])
                text.assert_not_called()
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
                text.return_value.return_value = {
                    "decision": "match", "candidate_id": "r1", "translated_merchant_name": None,
                }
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
                model.return_value.return_value = {
                    "decision": "match", "candidate_id": "r1", "translated_merchant_name": None,
                }
                found = match_one_expense_line_to_receipts(ai=LOCAL_AI, line=line, analyses=candidates, app_dir=root)
                self.assertEqual(found["best_receipt"], candidates[1]["source_file"])
                self.assertLess(found["confidence"], 0.85)
                self.assertIn("location", found["reason"])
                self.assertNotIn("Riverton", model.call_args.kwargs["prompt"])
                model.reset_mock()
                still_tied = match_one_expense_line_to_receipts(
                    ai=LOCAL_AI, line=line, analyses=candidates, app_dir=root,
                    transactions=[line, {**line, "line_id": "line-2"}],
                )
                self.assertIsNone(still_tied["best_receipt"])
                self.assertIn("Another transaction", still_tied["reason"])
                model.assert_not_called()
            cloud = match_one_expense_line_to_receipts(
                ai=ReceiptAIConfig("gpt-4.1-mini", "test-key"), line=line, analyses=candidates,
            )
            self.assertIsNone(cloud["best_receipt"])
        self.build.assert_not_called()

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
                model.return_value.return_value = {
                    "decision": "match", "candidate_id": "r1", "translated_merchant_name": None,
                }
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
                    text.return_value.return_value = {
                        "decision": "match", "candidate_id": "r1", "translated_merchant_name": None,
                    }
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
                    result = match_one_expense_line_to_receipts(ai=LOCAL_AI, line=line, analyses=[stale], app_dir=root)
                    self.assertIsNone(result["best_receipt"])
                    self.assertEqual(result["review_receipts"], [str(path)])
                    text.assert_not_called()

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
                result = match_one_expense_line_to_receipts(
                    ai=LOCAL_AI, line=line, analyses=[stale], app_dir=root,
                    transactions=[line, {**line, "line_id": "line-2"}],
                )
                self.assertIsNone(result["best_receipt"])
                self.assertIn("Another transaction", result["reason"])
                text.assert_not_called()

    def test_matching_notice_distinguishes_existing_links_from_no_new_links(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            save_expense_lines_cache(root, [LINE, {**LINE, "line_id": "line-2", "amount": "30.00"}])
            save_analyses_snapshot(root, [RECEIPT])
            matched = {"best_receipt": RECEIPT["source_file"], "confidence": 0.95}
            save_receipt_line_matches(root, {"line-1": matched})
            outcome = ExpenseService(root).run_full_matching_pipeline(ai=LOCAL_AI)
            self.assertIn("No new receipts were linked. Kept 1 existing receipt link.", outcome["notice"])
            self.assertEqual(load_receipt_line_matches(root)["line-1"], matched)

    def test_missing_originals_are_reported_without_blocking_available_matches(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ready = root / "receipt.pdf"
            ready.touch()
            atomic_write_json(root / "state.json", {"receipt_paths": [str(ready), str(root / "missing.pdf")]})
            service = ExpenseService(root)
            save_expense_lines_cache(root, [{**LINE, "transaction_date": RECEIPT["receipt_date"]}])
            save_analyses_snapshot(root, [{**RECEIPT, "source_file": str(ready)}])
            with patch("local_receipts.local_reader") as scan:
                notice = service.analyze_receipts(ai=LOCAL_AI)
                scan.assert_not_called()
            self.assertEqual(notice["analyzed"], 0)
            self.assertIn("1 original receipt file is unavailable", notice["message"])

            outcome = service.run_full_matching_pipeline(ai=LOCAL_AI)

            self.assertEqual(outcome["deterministic_updated"], 1)
            self.assertIn("Re-import it from Documents > Add Files", outcome["notice"])
            self.assertEqual(load_receipt_line_matches(root)["line-1"]["best_receipt"], str(ready))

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
            save_analyses_snapshot(root, [RECEIPT])

            outcome = service.run_full_matching_pipeline(ai=LOCAL_AI)

            self.assertIn("History lists receipt copies for 1 matching imported charge.", outcome["notice"])
            self.assertIn("Check their Oracle status", outcome["notice"])
            self.assertFalse(archived.exists())
            self.assertFalse(load_receipt_line_matches(root)["new-id"]["best_receipt"])

    def test_matching_counts_only_pixel_identical_copies_once(self):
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

                if reserved:
                    result = service.rescan_lines_for_match(["line-1"], ai=LOCAL_AI)
                else:
                    result = service.run_full_matching_pipeline(ai=LOCAL_AI)
                matched = identical and not reserved
                self.assertEqual(result["deterministic_updated"], int(matched))
                match = load_receipt_line_matches(root)["line-1"]
                self.assertEqual(match.get("best_receipt"), str(first) if matched else None)
                if not identical:
                    self.assertCountEqual(match["review_receipts"], [str(first), str(second)])
                self.assertTrue(first.is_file() and second.is_file())
        self.build.assert_not_called()

    def test_zero_matches_explains_why_qwen_did_not_run_and_keeps_review_candidates(self):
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
                summary = service.run_full_matching_pipeline(messages.append, ai=LOCAL_AI)
                factory.assert_not_called()
            self.assertEqual((summary["deterministic_updated"], summary["llm_updated"]), (0, 0))
            self.assertIn("No candidates met the evidence requirements for Qwen", summary["notice"])
            self.assertIn("Scan the 1 unreviewed receipt", summary["notice"])
            self.assertIn("1 scanned receipt", summary["notice"])
            self.assertIn("REVIEW REQUIRED: " + summary["notice"], messages)
            match = load_receipt_line_matches(root)["line-1"]
            self.assertIsNone(match["best_receipt"])
            self.assertEqual(match["review_receipts"], [str(scanned)])
        self.build.assert_not_called()

    def test_cancelled_qwen_rescan_keeps_unfinished_lines_unchanged(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            service = ExpenseService(root)
            other_receipt = {**RECEIPT, "source_file": "/sample/old.pdf", "vendor": "Oak Cafe", "total_amount": 40.0}
            old = {"best_receipt": other_receipt["source_file"], "confidence": 0.75}
            save_expense_lines_cache(root, [
                LINE, {**LINE, "line_id": "line-2", "merchant_name": "Oak Cafe", "amount": "40.00"},
            ])
            save_analyses_snapshot(root, [RECEIPT, other_receipt])
            save_receipt_line_matches(root, {"line-2": old})
            finished = {"decision": "match", "candidate_id": "r1", "translated_merchant_name": None}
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
            self.assertEqual(saved["line-1"]["best_receipt"], RECEIPT["source_file"])
            self.assertEqual(saved["line-2"], old)
        self.build.assert_not_called()

    def test_web_rescan_removes_only_the_unapproved_old_link_and_persists_review_reason(self):
        self._respond("review", reason="Rejected river.pdf")
        with tempfile.TemporaryDirectory() as temp:
            app_dir = Path(temp)
            service = ExpenseService(app_dir)
            other_line = {**LINE, "line_id": "line-2", "merchant_name": "Oak Cafe"}
            other_receipt = {**RECEIPT, "source_file": "/sample/approved.pdf", "vendor": "Oak Cafe"}
            save_expense_lines_cache(app_dir, [LINE, other_line])
            save_analyses_snapshot(app_dir, [RECEIPT, other_receipt])
            initial = {
                "line-1": {"best_receipt": RECEIPT["source_file"], "confidence": 0.9},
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
            uncertain = {**RECEIPT, "source_file": "/sample/uncertain.pdf", "total_amount": 40.0}
            reserved = {**uncertain, "source_file": "/sample/reserved.pdf"}
            save_expense_lines_cache(root, [new, weak])
            save_analyses_snapshot(root, [RECEIPT, uncertain, reserved])
            save_approved_matches(root, {"protected": {"source_file": reserved["source_file"], "approved": True}})
            summary = service.run_full_matching_pipeline(ai=ReceiptAIConfig("local", "", mode="local"))
            self.assertEqual(summary, {"deterministic_updated": 1, "llm_updated": 0, "total": 2})
            saved = load_receipt_line_matches(root)
            self.assertEqual(saved["line-1"]["best_receipt"], RECEIPT["source_file"])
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

    def test_matching_categorizes_two_charges_at_the_same_merchant_from_the_receipt(self):
        atomic_write_json(self.service._settings_path(), {"portal_expense_types": self.options})
        atomic_write_json(self.root / "vendor_expense_types.json", {"marriott": "Corporate lodging"})
        room = {**LINE, "line_id": "room", "merchant_name": "Marriott", "amount": "250.00"}
        dinner = {**room, "line_id": "dinner", "amount": "46.00"}
        save_expense_lines_cache(self.root, [room, dinner])
        save_analyses_snapshot(self.root, [
            {
                **RECEIPT, "source_file": "/sample/room.pdf", "vendor": "Marriott", "total_amount": 250,
                "receipt_date": LINE["transaction_date"], "purchase_facts": ["2 room nights", "Munich"],
            },
            {
                **RECEIPT, "source_file": "/sample/dinner.pdf", "vendor": "Marriott", "total_amount": 46,
                "receipt_date": LINE["transaction_date"], "notes": "private text",
                "purchase_facts": ["3 entrees", "19:15 local", "Munich"],
            },
        ])

        def model(**request):
            payload = json.loads(request["input"])
            self.assertEqual(payload["transaction"]["merchant_name"], "Marriott")
            self.assertNotIn("/sample", request["input"])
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
        ai = ReceiptAIConfig("test-model", "test-key", generate_rich_descriptions=True)
        result = self.service.run_full_matching_pipeline(ai=ai)
        self.assertEqual(result["deterministic_updated"], 2)
        saved = load_receipt_line_matches(self.root)
        self.assertEqual(saved["room"]["suggested_expense_type"], "Corporate lodging")
        self.assertEqual(saved["dinner"]["suggested_expense_type"], "Employee meals")
        self.assertEqual(saved["dinner"]["rich_description"], "Dinner with 3 entrees in Munich")
        self.assertEqual(self.responses.create.call_count, 2)

    def test_description_limit_and_exact_oracle_category_are_validated_independently(self):
        receipt = {**RECEIPT, "purchase_facts": ["Restaurant purchase at 19:00"]}
        ai = ReceiptAIConfig("test-model", "test-key", generate_rich_descriptions=True)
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

    def test_category_only_when_rich_descriptions_are_off(self):
        self.responses.create.return_value.output_text = '{"expense_type":"Employee meals"}'
        details = suggest_receipt_details(
            LINE, {**RECEIPT, "purchase_facts": ["Dinner at 19:00"]}, self.options,
            ReceiptAIConfig("test-model", "test-key"), self.root,
            cancel_check=lambda: False, on_warning=self.fail,
        )
        self.assertEqual(details, {"suggested_expense_type": "Employee meals"})
        request = self.responses.create.call_args.kwargs
        self.assertNotIn("description", request["text"]["format"]["schema"]["properties"])

    def test_receipt_rejected_during_inference_does_not_get_its_suggestion_back(self):
        atomic_write_json(self.service._settings_path(), {"portal_expense_types": self.options})
        save_expense_lines_cache(self.root, [LINE])
        save_analyses_snapshot(self.root, [{
            **RECEIPT, "receipt_date": LINE["transaction_date"], "purchase_facts": ["3 entrees"],
        }])

        def model(**_):
            self.service.reject_match(LINE["line_id"])
            response = MagicMock()
            response.output_text = '{"expense_type":"Employee meals"}'
            return response

        self.responses.create.side_effect = model
        self.service.run_full_matching_pipeline(ai=ReceiptAIConfig("test-model", "test-key"))
        match = load_receipt_line_matches(self.root)[LINE["line_id"]]
        self.assertIsNone(match["best_receipt"])
        self.assertNotIn("suggested_expense_type", match)
