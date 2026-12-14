"""Offline tests for both providers, the desktop bundle and payment assignment."""
import itertools
import json
import random
import sys
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont

import local_receipts
from browser_automation import analyze_receipts_with_llm
from expense_lines_cache import (
    load_approved_matches, load_receipt_line_matches, save_analyses_snapshot, save_expense_lines_cache,
    save_receipt_line_matches,
)
from matching.assignment import _solve
from matching.payments import separate_card_payments
from matching.pipeline import approved_merchant_aliases, match_transactions_to_receipts, receipt_match_evidence
from receipt_ai import ReceiptAIConfig, purchased_items
from receipt_email import email_documents
from receipt_matching import match_one_expense_line_to_receipts
from receipt_ocr_check import check_ocr
from web.service import ExpenseService

LINE = dict(line_id="a", transaction_date="2026-03-19", merchant_name="River Market", amount="18.50", currency="USD")
SCAN = dict(source_file="one", vendor="River Market", receipt_date="2026-03-19", total_amount=18.5, currency="USD")
CLOUD = ReceiptAIConfig("gpt-4.1-mini", "synthetic")
OFFLINE = ReceiptAIConfig("offline", "")


class Receipts(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.service = ExpenseService(self.root)
        self.photo = self.root / "test image.png"
        image = Image.new("RGB", (1050, 450), "white")
        ImageDraw.Draw(image).multiline_text(
            (35, 40), "RIVER MARKET\n03/19/2026 08:42AM\nTOTAL USD 18.50",
            font=ImageFont.load_default(size=52), fill="black", spacing=22,
        )
        image.save(self.photo)
        self.scan = {**SCAN, "source_file": str(self.photo)}

    def test_windows_verification_uses_offline_ocr_for_both_providers(self):
        if sys.platform != "win32" and not (local_receipts._ocr_data() / "Latin.traineddata").is_file():
            self.skipTest("Run packaging/prepare_receipt_ocr.py to test the Windows OCR engine")
        with (
            patch("local_receipts._use_tesseract", return_value=True),
            patch("local_receipts._photo_text_on_macos", side_effect=AssertionError("Unexpected Vision call")),
            patch("socket.socket.connect", side_effect=AssertionError("Unexpected network call")),
            patch("local_receipts.local_reader") as reader, patch("browser_automation.build_openai_client") as cloud,
        ):
            check_ocr()
            rotated = self.root / "rotated.jpg"
            with Image.open(self.photo) as photo:
                exif = Image.Exif()
                exif[274] = 6
                photo.transpose(Image.Transpose.ROTATE_90).save(rotated, exif=exif, quality=95)
            reader.return_value.return_value = {"vendor": "River Market"}
            local, = local_receipts.analyze_receipts_locally(
                [str(rotated)], self.root, on_status=lambda _: None, cancel_check=lambda: False,
            )
            cloud.assert_not_called()
            cloud.return_value.responses.create.return_value.output_text = '{"vendor":"River Market"}'
            remote, = analyze_receipts_with_llm([str(self.photo)], CLOUD.model, CLOUD.api_key)
            for scan in (local, remote):
                self.assertEqual((scan["receipt_date"], scan["total_amount"], scan["currency"]), ("2026-03-19", 18.5, "USD"))
            self.assertEqual(local_receipts.recover_purchase_date(self.photo), "2026-03-19")

    def test_printed_locale_can_support_a_transcribed_literal_without_a_label(self):
        from matching.receipt_dates import date_from_literal, read_printed_date

        self.assertEqual(read_printed_date("miércoles, 19 de marzo de 2025"), "2025-03-19")
        self.assertEqual(read_printed_date("mercredi 19 mars 2025"), "2025-03-19")
        self.assertEqual(read_printed_date("jeudi 19 mars 2025"), "")
        literal = "04/03/2025"
        for text, expected in (("Country: GB", "2025-03-04"), ("Locale: en-US", "2025-04-03"),
                               ("Currency: USD", ""), ("Country: US\nPrint date:", "")):
            self.assertEqual(date_from_literal(literal, text + "\n" + literal), expected)
        self.assertEqual(date_from_literal(literal, "Country: US\nNo dates"), "")

    def test_heic_and_tiff_are_read_locally_and_converted_for_cloud_scans(self):
        import base64
        import io
        from receipt_previews import image_thumbnail
        for extension in ("heic", "tiff"):
            path = self.root / f"converted.{extension}"
            with Image.open(self.photo) as original:
                original.save(path)
            self.assertTrue(image_thumbnail(path).startswith(b"\x89PNG"))
            self.assertEqual(next(local_receipts._images(path)).size, (1050, 450))
            with patch("browser_automation.build_openai_client") as client, patch(
                "local_receipts.read_receipt_text", return_value="",
            ):
                create = client.return_value.responses.create
                create.return_value.output_text = '{"vendor":"River Market","printed_date":"2026-03-19"}'
                analyze_receipts_with_llm([str(path)], CLOUD.model, CLOUD.api_key)
                uri = create.call_args.kwargs["input"][0]["content"][1]["image_url"]
                self.assertTrue(uri.startswith("data:image/jpeg;base64,"))
                with Image.open(io.BytesIO(base64.b64decode(uri.split(",")[1]))) as jpeg:
                    self.assertEqual(jpeg.format, "JPEG")
                    self.assertEqual(jpeg.size, (1050, 450))

    def test_missing_windows_data_warns_and_keeps_model_fields(self):
        warnings = []
        with patch("local_receipts._use_tesseract", return_value=True), patch("local_receipts._ocr_data", return_value=self.root):
            result = local_receipts.verify_scanned_receipt(self.photo, self.scan.copy(), warnings.append)
        self.assertEqual(result["receipt_date"], SCAN["receipt_date"])
        self.assertTrue(any("Could not verify" in message for message in warnings))

    def test_incomplete_ocr_keeps_searchable_page_and_requires_review(self):
        from receipt_ocr_check import _mixed_pdf
        path = self.photo.with_suffix(".pdf")
        local_receipts.PDF_RENDERER.submit(_mixed_pdf, path, self.photo).result()
        warnings = []
        with patch("local_receipts._use_tesseract", return_value=True), patch(
            "local_receipts._tesseract_text", side_effect=RuntimeError("OCR unavailable"),
        ):
            receipt = local_receipts.verify_scanned_receipt(path, {**self.scan, "vendor": ""}, warnings.append)
        self.assertEqual(receipt.get("vendor"), "River Cafe")
        self.assertTrue(receipt.get("incomplete_pages"))
        self.assertFalse(receipt_match_evidence(LINE, receipt).exact_amount)
        self.assertTrue(warnings)

    def test_explicit_foreign_settlement_overrides_native_purchase_total(self):
        receipt = {**SCAN, "explicit_card_charge": True, "card_charged_amount": 17.52, "card_charged_currency": "EUR"}
        self.assertFalse(receipt_match_evidence(LINE, receipt).exact_amount)
        self.assertTrue(receipt_match_evidence({**LINE, "currency": "EUR", "amount": "17,52"}, receipt).exact_amount)

    def test_mixed_batch_continues_after_file_error(self):
        bad = self.root / "invalid.jpg"
        bad.write_bytes(b"corrupt")
        logs = []
        paths = [str(bad), str(self.photo)]
        with patch("local_receipts.local_reader") as reader, patch("local_receipts.read_receipt_text", return_value=""):
            reader.return_value.return_value = self.scan
            result = local_receipts.analyze_receipts_locally(paths, self.root, on_status=logs.append, cancel_check=lambda: False)
        self.assertEqual([r["source_file"] for r in result], paths[1:])
        with patch("browser_automation.build_openai_client") as client, patch("local_receipts.read_receipt_text", return_value=""):
            client.return_value.responses.create.side_effect = [ValueError("invalid"), client.return_value.responses.create.return_value]
            client.return_value.responses.create.return_value.output_text = '{"vendor":"River Market"}'
            result = analyze_receipts_with_llm(paths, CLOUD.model, CLOUD.api_key, on_status=logs.append)
        self.assertEqual([r["source_file"] for r in result], paths[1:])
        self.assertEqual(sum("Could not scan invalid.jpg" in log for log in logs), 2)

    def test_receipt_and_card_use_the_same_currency_precision_and_separators(self):
        for total, code, charge, expected in (
            ("Total KWD 1.234", "KWD", "1.234", 1.234),
            ("Montant payé 1\u202f234,50 EUR", "EUR", "1.234,50", 1234.5),
            ("الإجمالي AED ١٢٣٫٤٥", "AED", "١٢٣٫٤٥", 123.45),
            ("Total INR 123456.25", "INR", "₹1,23,456.25", 123456.25),
        ):
            receipt = local_receipts._with_printed_facts(self.photo, {"receipt_date": ""}, total, self.fail)
            self.assertEqual(receipt.get("total_amount"), expected)
            self.assertTrue(receipt_match_evidence(dict(currency=code, amount=charge), receipt).exact_amount)
        self.assertFalse(receipt_match_evidence({**LINE, "amount": "€18.50"}, SCAN).exact_amount)

    def test_items_keep_prices_but_never_become_payments(self):
        row = dict(description="Café", quantity=2, unit_price=9.25, line_total=18.5, currency="USD")
        goods = purchased_items([row, row, {}, None])
        self.assertEqual(goods, [row, row])
        receipt = local_receipts._merge_pages([{**self.scan, "total_amount": 37, "purchased_items": goods}])
        self.assertEqual(receipt["purchased_items"], goods)
        self.assertFalse(receipt_match_evidence(LINE, receipt).exact_amount)

    def test_email_body_has_no_remote_resources_headers_or_quotes(self):
        message = EmailMessage()
        message["To"] = "person@example.invalid"
        message.set_content('<script>trap</script><img src="https://example.invalid/tracker">'
                            '<p>Purchase date: 2026-03-19</p><table><tr><td>TOTAL USD</td><td>18.50</td></tr></table>'
                            '<blockquote>Prior purchase</blockquote>', subtype="html")
        with patch("socket.socket.connect", side_effect=AssertionError):
            path, = self.service.import_email_content(message.as_bytes())
            text = local_receipts.read_receipt_text(Path(path))
        self.assertIn("TOTAL USD 18.50", text)
        self.assertEqual(local_receipts.purchase_date_from_receipt_text(Path(path), text), "2026-03-19")
        for private in ("trap", "tracker", "example.invalid", "Prior purchase"):
            self.assertNotIn(private, text)

    def test_email_deduplicates_attachments_and_ignores_unsafe_filenames(self):
        message = EmailMessage()
        message.set_content("message with attached receipt")
        data = self.photo.read_bytes()
        for filename in ("../../wrong.png", "CON.png"):
            message.add_attachment(data, maintype="image", subtype="png", filename=filename)
        self.assertEqual(email_documents(message.as_bytes()), [("email-attachment-1.png", data)])
        exported = self.root / "msg.eml"
        exported.write_bytes(message.as_bytes())
        self.assertEqual(self.service.import_receipt_files([str(exported)]), 1)
        self.assertEqual(self.service.get_receipts()[0].filename, "email-attachment-1.png")

    def test_missing_seller_can_use_a_title_only_at_review_confidence(self):
        for header, expected in (("River Market", True), ("Customer Receipt", False), ("Bill to: Alice", False)):
            text = f"{header}\nPurchase date: March 19, 2026\nTotal USD 18.50"
            detail = local_receipts._with_printed_facts(self.photo, {"receipt_date": ""}, text, self.fail)
            self.assertEqual(bool(detail.get("vendor")), expected)
            if expected:
                row, = match_transactions_to_receipts([LINE], [{**detail, "source_file": "test"}])
                self.assertEqual(row["confidence_level"], "medium")

    def test_explicit_reconciled_fare_and_tip_recovered_from_original(self):
        for fare, tip, expected in (("Fare charged", "Tip charged", 2), ("Fare", "Tip", 0)):
            text = f"Purchase date: 2026-03-19\n{fare}: USD 15.00\n{tip}: USD 3.50\nTotal USD 18.50"
            receipt = local_receipts._with_printed_facts(self.photo, self.scan.copy(), text, self.fail)
            self.assertEqual(len(separate_card_payments(receipt)), expected)
        conflict = "Purchase date: 2026-03-19\nFare charged: USD 15.00\nTip charged: USD 8.00\nTotal USD 18.50"
        receipt = local_receipts._with_printed_facts(self.photo, self.scan.copy(), conflict, self.fail)
        self.assertTrue(receipt.get("card_charge_conflict"))
        self.assertFalse(receipt_match_evidence(LINE, receipt).exact_amount)

    def test_equal_distinct_settlements_need_manual_selection(self):
        receipt = {**self.scan, "total_amount": 37, "card_payments": [
            dict(amount=18.5, currency="USD", label=label) for label in ("First charge", "Second charge")
        ]}
        lines = [{**LINE, "line_id": lid} for lid in "abc"]
        save_expense_lines_cache(self.root, lines)
        save_analyses_snapshot(self.root, [receipt])
        self.assertFalse(any(r["receipt_id"] for r in match_transactions_to_receipts(lines, [receipt])))
        for lid in "ab":
            self.service.set_manual_match(lid, str(self.photo))
        self.assertEqual(len({r["receipt_payment"] for r in load_approved_matches(self.root).values()}), 2)
        with self.assertRaises(ValueError):
            self.service.set_manual_match("c", str(self.photo))

    def test_rejections_persist_across_matching_and_can_be_undone(self):
        save_expense_lines_cache(self.root, [LINE])
        save_analyses_snapshot(self.root, [self.scan])
        self.service.run_full_matching_pipeline(ai=OFFLINE)
        self.service.reject_match("a")
        service = ExpenseService(self.root)
        service.run_full_matching_pipeline(ai=CLOUD)
        self.assertIsNone(load_receipt_line_matches(self.root)["a"]["best_receipt"])
        self.assertTrue(service.get_transactions()[0].has_rejections)
        service.reconsider_receipts("a")
        service.run_full_matching_pipeline(ai=OFFLINE)
        self.assertEqual(load_receipt_line_matches(self.root)["a"]["best_receipt"], str(self.photo))
        service.reject_match("a")
        service.update_receipt_fields(str(self.photo), {"receipt_date": "2026-03-18"})
        service.run_full_matching_pipeline(ai=OFFLINE)
        self.assertEqual(load_receipt_line_matches(self.root)["a"]["best_receipt"], str(self.photo))

    def test_report_auto_match_limits_both_passes_progress_and_writes_to_two_of_49(self):
        from web.activity_log import activity_log
        save_expense_lines_cache(self.root, [dict(LINE, line_id=str(i)) for i in range(49)])
        report = self.service.create_expense_report_group("Two meals")
        self.service.assign_transactions_to_report(["5", "7", "8", "9"], report.id)
        save_analyses_snapshot(self.root, [self.scan])
        later = self.root / "linked-while-confirming.pdf"
        later.touch()
        save_receipt_line_matches(self.root, {
            "0": {"best_receipt": str(self.photo), "confidence": .45, "reason": "Another report"},
            "7": {"best_receipt": str(later), "confidence": .74},
        })
        self.service.mark_receipt_missing("8")

        def check(**kwargs):
            self.assertEqual({line["line_id"] for line in kwargs["transactions"]}, {"5", "9"})
            self.assertEqual(kwargs["analyses"], [])  # the other report reserves the only receipt
            # Simulate a manual edit outside this report during the worker.
            latest = load_receipt_line_matches(self.root)
            latest["0"]["reason"] = "Edited while matching"
            save_receipt_line_matches(self.root, latest)
            return {"best_receipt": None, "decision": "no_match", "reason": "No eligible receipts"}

        with (
            patch("receipt_matching.match_one_expense_line_to_receipts", side_effect=check) as model,
            patch("matching.pipeline.match_transactions_to_receipts", return_value=[]) as rules,
            patch.object(activity_log, "set_progress") as progress,
            patch.object(self.service, "get_portal_expense_types", return_value=[]),
        ):
            result = self.service.run_full_matching_pipeline(
                report_id=report.id, line_ids=["0", "5", "7", "8", "9"], ai=CLOUD,
            )
        self.assertEqual(result["total"], 2)
        self.assertEqual([line["line_id"] for line in rules.call_args.args[0]], ["5", "9"])
        self.assertEqual([call.kwargs["line"]["line_id"] for call in model.call_args_list], ["5", "9"])
        progress.assert_any_call(1.0, "2/2 checked")
        saved = load_receipt_line_matches(self.root)
        self.assertEqual(set(saved), {"0", "5", "7", "8", "9"})
        self.assertEqual(saved["0"]["reason"], "Edited while matching")
        self.assertEqual(saved["0"]["best_receipt"], str(self.photo))
        self.assertEqual(saved["7"]["best_receipt"], str(later))
        self.assertTrue(next(row.receipt_missing for row in self.service.get_transactions() if row.line_id == "8"))

    def test_empty_stale_and_uncategorized_filters_never_expand_to_all_reports(self):
        save_expense_lines_cache(self.root, [LINE, dict(LINE, line_id="b")])
        report = self.service.create_expense_report_group("Trip")
        self.service.assign_transactions_to_report(["a"], report.id)
        for ids in ([], ["b"], ["deleted"]):
            self.assertIn("error", self.service.run_full_matching_pipeline(
                report_id=report.id, line_ids=ids, ai=OFFLINE,
            ))
        self.assertIn("error", self.service.run_full_matching_pipeline(report_id="deleted", ai=OFFLINE))
        with patch.object(self.service, "_classify_without_receipts", return_value=True) as classify:
            self.service.run_full_matching_pipeline(report_id="__uncategorized__", ai=OFFLINE)
        self.assertEqual([line["line_id"] for line in classify.call_args.args[0]], ["b"])

    def test_edit_during_matching_cannot_restore_an_obsolete_link(self):
        save_expense_lines_cache(self.root, [LINE])
        save_analyses_snapshot(self.root, [self.scan])
        self.service.update_receipt_fields(str(self.photo), {"receipt_date": "2026-01-01"})
        stale = {"a": {"best_receipt": str(self.photo), "auto_matched": True, "confidence": 1}}
        self.service._save_matching_results(stale, [self.scan], target_ids={"a"})
        self.assertEqual(load_receipt_line_matches(self.root), {})


class Assignment(unittest.TestCase):
    def test_compare_solver_with_exhaustive_small_matrices(self):
        rand = random.Random(2026)
        for rows, cols in itertools.product(range(1, 5), repeat=2):
            matrix = [[rand.randint(0, 4) for _ in range(cols)] for _ in range(rows)]
            for blocked in (None, (0, 0), (rows - 1, cols - 1)):
                best = max(
                    sum(matrix[i][j] for i, j in enumerate(choice) if j < cols and (i, j) != blocked)
                    for choice in itertools.permutations(range(cols + rows), rows)
                )
                self.assertEqual(_solve(matrix, blocked)[0], best)

    def test_unlabeled_split_requires_a_reconciled_pair_and_remains_unlinked(self):
        scan = {**SCAN, "pre_tip_amount": 15, "tip_amount": 3.5}
        lines = [{**LINE, "amount": "15.00"}, {**LINE, "line_id": "b", "amount": "3.50"}]
        for batch in (lines, lines[:1], [*lines, {**LINE, "line_id": "total"}]):
            results = match_transactions_to_receipts(batch, [scan])
            for row in results[:2]:
                self.assertIsNone(row["receipt_id"])
                self.assertEqual(bool(row.get("possible_split")), len(batch) == 2)
                if len(batch) == 2:
                    self.assertIn("one", row["review_receipts"])

    def test_joint_assignment_resolves_a_tie_without_high_confidence(self):
        lines = [LINE, {**LINE, "line_id": "b", "transaction_date": "2026-03-18"}]
        docs = [{**SCAN, "receipt_date": "2026-03-18"}, {**SCAN, "source_file": "two", "receipt_date": "2026-03-20"}]
        for order in (lines, lines[::-1]):
            for options in (docs, docs[::-1]):
                results = {row["transaction_id"]: row for row in match_transactions_to_receipts(order, options)}
                self.assertEqual(results["a"]["receipt_id"], "two")
                self.assertEqual(results["a"]["confidence_level"], "medium")
                self.assertEqual(results["b"]["receipt_id"], "one")

    def test_alias_is_scoped_to_the_approved_branch(self):
        line = {**LINE, "merchant_name": "Terminal Operator #123"}
        aliases = approved_merchant_aliases([line], [SCAN], {"a": {"source_file": "one", "approved": True}})
        self.assertTrue(receipt_match_evidence(line, SCAN, aliases).merchant_matches)
        other = {**line, "merchant_name": "Terminal Operator #456"}
        self.assertFalse(receipt_match_evidence(other, SCAN, aliases).merchant_matches)

    def test_names_only_comparison_requires_support_and_stays_out_of_bulk_approval(self):
        line = {**LINE, "merchant_name": "RIVER TERMINAL 1"}
        scan = {**SCAN, "merchant_location": {"latitude": 1, "venue": "Terminal One"}}
        with patch("receipt_matching.build_openai_client") as factory:
            api = factory.return_value.__enter__.return_value.responses.create
            for support, competitor, expected in (("River", False, "one"), ("Terminal", False, None),
                                                   ("Invented", False, None), ("River", True, None)):
                api.return_value.output_text = json.dumps({
                    "candidate_scores": {"r1": 95}, "decision": "match", "shared_brand": support,
                })
                result = match_one_expense_line_to_receipts(
                    ai=CLOUD, line=line, analyses=[scan], transactions=[{**line, "line_id": "b"}] if competitor else [],
                )
                self.assertEqual(result["best_receipt"], expected)
                self.assertLess(result["confidence"], 0.85)
                for hidden in ("2026-03-19", "18.50", "latitude", "source_file"):
                    self.assertNotIn(hidden, api.call_args.kwargs["input"])
            api.return_value.output_text = json.dumps({
                "candidate_scores": {"r1": 95}, "decision": "match", "shared_brand": "River",
            })
            canceled = match_one_expense_line_to_receipts(
                ai=CLOUD, line=line, analyses=[{**scan, "transaction_canceled": True}],
            )
            self.assertIsNone(canceled["best_receipt"])
