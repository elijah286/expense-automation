import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pymupdf
from PIL import ExifTags, Image

from browser_automation import analyze_receipts_with_llm
from expense_lines_cache import (
    load_analyses_snapshot,
    load_receipt_line_matches,
    load_receipt_state,
    save_analyses_snapshot,
    save_expense_lines_cache,
    save_submitted_receipts,
)
from matching.pipeline import receipt_match_evidence
from persistence.atomic_json import atomic_write_json
from receipt_ai import ReceiptAIConfig
from web.activity_log import ActivityLog
from web.service import ExpenseService


class ReceiptScanLibraryTests(unittest.TestCase):
    def test_clearing_scans_never_queues_stale_removed_or_submitted_receipts(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            service = ExpenseService(root)
            current = service.import_uploaded_content("current.jpg", b"current")
            original = service.import_uploaded_content("forgotten.jpg", b"removed before upgrade")
            retired = service.import_uploaded_content("removed.jpg", b"removed")
            submitted = service.import_uploaded_content("submitted.jpg", b"submitted")
            atomic_write_json(root / "state.json", {
                "receipt_paths": [current, retired, submitted],
                "removed_receipt_paths": [Path(retired).as_uri()],
            })
            save_submitted_receipts(root, {submitted: {"line_id": "no-longer-in-the-cache"}})
            fields = {"vendor": "River Cafe", "receipt_date": "2026-03-19", "total_amount": 18.5, "currency": "USD"}
            save_analyses_snapshot(root, [
                {**fields, "source_file": path} for path in (current, original, retired, submitted)
            ])
            save_expense_lines_cache(root, [{
                "line_id": "current", "merchant_name": "River Cafe", "transaction_date": "2026-03-19",
                "amount": "18.50", "currency": "USD",
            }])

            result = service.run_full_matching_pipeline(ai=ReceiptAIConfig("fixture", ""))
            self.assertEqual(result["deterministic_updated"], 1)
            self.assertEqual(load_receipt_line_matches(root)["current"]["best_receipt"], current)

            self.assertTrue(service.clear_receipt_analyses())
            reopened = ExpenseService(root)
            docs = {doc.source_file: doc for doc in reopened.get_receipts()}
            self.assertEqual(set(docs), {current, submitted})
            self.assertTrue(docs[submitted].used)
            self.assertFalse(docs[current].analyzed)
            ai = ReceiptAIConfig("fixture", "", mode="local")
            with patch.object(reopened, "_scan_receipt_files") as scan:
                reopened.analyze_receipts(ai=ai)
                self.assertEqual(scan.call_args.args[0], [current])
                scan.reset_mock()
                self.assertIn("error", reopened.rescan_receipts([original, retired, submitted], ai=ai))
                scan.assert_not_called()
            self.assertEqual(Path(original).read_bytes(), b"removed before upgrade")
            self.assertEqual(Path(retired).read_bytes(), b"removed")

    def test_in_flight_scan_result_is_not_saved_after_submission(self):
        for rescan in (False, True):
            with self.subTest(rescan=rescan), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                service = ExpenseService(root)
                original = service.import_uploaded_content("receipt.jpg", b"original")
                if rescan:
                    save_analyses_snapshot(root, [{"source_file": original, "vendor": "Original"}])

                def finish(paths, _model, _key, *, on_each, **_kwargs):
                    self.assertEqual(paths, [original])
                    save_submitted_receipts(root, {original: {"line_id": "submitted"}})
                    parsed = {"source_file": original, "vendor": "Late result"}
                    on_each(parsed)
                    return [parsed]

                with patch("browser_automation.analyze_receipts_with_llm", side_effect=finish):
                    ai = ReceiptAIConfig("fixture", "test-key")
                    result = service.rescan_receipts([original], ai=ai) if rescan else service.analyze_receipts(ai=ai)
                self.assertEqual(result, {"rescanned" if rescan else "analyzed": 0})
                docs = ExpenseService(root).get_receipts()
                self.assertEqual([(doc.used, doc.vendor) for doc in docs], [(True, "Original" if rescan else "")])


class OpenAIReceiptTests(unittest.TestCase):
    def test_both_scan_paths_recover_the_same_fields_from_originals_and_keep_conflicts_out_of_matching(self):
        cases = (
            (
                "Seller: Example Rail\nCountry: Canada\nTransactionDate: 14/MAY/2025 18:30 (EDT)\n"
                "Amount paid:\n$18.50",
                {}, "Example Rail", "2025-05-14", 18.50, "CAD", 18.50, "CAD", False,
            ),
            (
                "Merchant: Example Hotel\nDate de paiement: 19.05.2025\nTotal EUR 18.50\nPaid by card USD 20.35",
                {}, "Example Hotel", "2025-05-19", 18.50, "EUR", 20.35, "USD", False,
            ),
            (
                "Merchant: Example Shop\nPurchase date: 2025-05-19\nTotal USD 18.50",
                {"total_amount": 98.50, "currency": "USD", "card_charged_amount": 98.50,
                 "card_charged_currency": "USD", "card_charge_label": "Paid by card"}, "Example Shop", "2025-05-19",
                None, "USD", 98.50, "USD", True,
            ),
            (
                "Merchant: Example Shop\nPurchase date: 2025-05-19\nTotal CAD 18.50",
                {"total_amount": 18.50, "currency": "USD"}, "Example Shop", "2025-05-19",
                18.50, "", 18.50, "USD", False,
            ),
            (
                "Purchase date: 2025-05-19\nTotal $18.50\nBill to:\nMerchant: Sample Buyer\nCountry: US",
                {}, "", "2025-05-19", 18.50, "", 18.50, "USD", False,
            ),
        )
        key = "synthetic"
        for mode in ("openai", "local"):
            for text, model_fields, vendor, day, total, currency, amount, txn_currency, conflict in cases:
                with self.subTest(mode=mode, text=text), tempfile.TemporaryDirectory() as temp:
                    service = ExpenseService(Path(temp))
                    sample = Path(temp) / "sample.pdf"
                    with pymupdf.open() as pdf:
                        pdf.new_page().insert_text((55, 55), text)
                        pdf.save(sample)
                    path = service.import_uploaded_content("receipt.pdf", sample.read_bytes())
                    fields = {"purchase_facts": ["Two seats"], **model_fields}
                    ai = ReceiptAIConfig("test-model", key if mode == "openai" else "", mode=mode)
                    messages = []
                    with patch("browser_automation.build_openai_client") as cloud, patch("local_receipts.local_reader") as local:
                        cloud.return_value.files.create.return_value.id = "synthetic-pdf-id"
                        cloud.return_value.responses.create.return_value.output_text = json.dumps(fields)
                        local.return_value.return_value = fields
                        self.assertEqual(service.analyze_receipts(messages.append, ai=ai), {"analyzed": 1})
                    receipt, = load_analyses_snapshot(Path(temp))
                    self.assertEqual((receipt.get("vendor") or "", receipt["receipt_date"]), (vendor, day))
                    self.assertEqual((receipt["total_amount"], receipt["currency"]), (total, currency))
                    self.assertEqual(receipt["purchase_facts"], ["Two seats"])
                    self.assertEqual(bool(receipt.get("total_amount_conflict")), conflict)
                    txn = {"amount": amount, "currency": txn_currency}
                    self.assertEqual(receipt_match_evidence(txn, receipt).exact_amount, bool(currency and not conflict))
                    if conflict:
                        self.assertTrue(any("Conflicting evidence: total" in message for message in messages))
                    if not currency and "$" in text:
                        self.assertEqual(service.get_receipt_by_path(path).display_total, "$18.5")
                    if not currency and model_fields.get("currency"):
                        self.assertTrue(any("Conflicting evidence: currency" in message for message in messages))

    def test_searchable_pdf_transaction_date_takes_precedence_over_generation_date(self):
        generated = "22/MAY/2025 07:47:39 IST"
        purchase = "TransactionDate :\n06/APR/2025 09:43:33 (IST)"
        cases = (
            (purchase, "2025-04-06"),
            ("", None),
            ("TransactionDate : unreadable", None),
        )
        client = Mock()
        client.files.create.return_value.id = "synthetic-pdf-id"
        client.responses.create.return_value.output_text = json.dumps({
            "vendor": "Sample Shop", "printed_date": generated, "currency": "USD", "total_amount": 18.50,
        })
        with tempfile.TemporaryDirectory() as temp, patch(
            "browser_automation.build_openai_client", return_value=client,
        ):
            for i, (field, expected) in enumerate(cases):
                with self.subTest(field=field):
                    pdf = Path(temp) / f"receipt-{i}.pdf"
                    with pymupdf.open() as document:
                        document.new_page().insert_text(
                            (50, 60), f"Sample Shop\nReceipt Generated On : {generated}\n{field}\nTotal: USD 18.50",
                        )
                        document.save(pdf)
                    receipt, = analyze_receipts_with_llm([str(pdf)], "gpt-4.1-mini", "test-key")
                    self.assertEqual((receipt["receipt_date"], receipt["transaction_date"]), (expected, expected))

    def test_scan_saves_english_text_alongside_original_matching_evidence(self):
        client = Mock()
        client.responses.create.return_value.output_text = json.dumps({
            "vendor": "東京茶館",
            "vendor_english": "Tokyo Tea House",
            "printed_date": "2026-03-19",
            "total_amount": 1250,
            "currency": "JPY",
            "line_items": [
                {"amount": 250, "description": "チップ", "description_english": "Tip"},
                {"amount": 1000, "description": "Tea", "description_english": "Tea"},
            ],
            "purchase_facts": [
                {"original": "", "english": "Without evidence"},
                {"original": "  緑茶 2杯 ", "english": "2 cups of green tea"},
                {"original": "Tokyo", "english": None},
            ],
        })
        with tempfile.TemporaryDirectory() as temp, patch(
            "browser_automation.build_openai_client", return_value=client,
        ):
            service = ExpenseService(Path(temp))
            source = service.import_uploaded_content("tea.jpg", b"synthetic-image")
            ai = ReceiptAIConfig("fixture", "synthetic-api-key")
            self.assertEqual(service.analyze_receipts(ai=ai), {"analyzed": 1})

            reopened = ExpenseService(Path(temp))
            receipt, = load_analyses_snapshot(reopened.app_dir)
            self.assertEqual(receipt["vendor"], "東京茶館")
            self.assertEqual(receipt["line_items"], [
                {"amount": 250, "currency": "JPY", "description": "チップ", "description_english": "Tip"},
                {"amount": 1000, "currency": "JPY", "description": "Tea"},
            ])
            self.assertEqual(receipt["purchase_facts"], ["緑茶 2杯", "Tokyo"])
            self.assertEqual(receipt["purchase_fact_translations"], {"緑茶 2杯": "2 cups of green tea"})
            self.assertEqual(reopened.get_receipt_by_path(source).display_vendor, "Tokyo Tea House")

            self.assertTrue(reopened.update_receipt_fields(source, {"vendor": "Corrected merchant"}))
            doc = reopened.get_receipt_by_path(source)
            self.assertEqual(doc.display_vendor, "Corrected merchant")
            self.assertFalse(doc.vendor_english)

    def test_scan_reads_photo_date_locally_and_keeps_printed_seller_place(self):
        client = Mock()
        client.responses.create.return_value.output_text = json.dumps({
            "vendor": "Sample Shop", "printed_date": None, "total_amount": 3.99, "currency": "USD",
            "merchant_city": "Riverton", "merchant_venue": "Riverton Airport Terminal 2",
            "photo_taken_date": "2020-01-01", "merchant_location": {"latitude": "40.1234"},
        })
        with tempfile.TemporaryDirectory() as temp, patch(
            "browser_automation.build_openai_client", return_value=client,
        ):
            photo = Path(temp) / "receipt.jpg"
            exif = Image.Exif()
            exif[ExifTags.Base.DateTimeOriginal] = "2026:04:21 17:05:12"
            Image.new("RGB", (100, 150), "white").save(photo, exif=exif)
            receipt, = analyze_receipts_with_llm([str(photo)], "gpt-4.1-mini", "test-key")
        self.assertIsNone(receipt["receipt_date"])
        self.assertIsNone(receipt["transaction_date"])
        self.assertEqual(receipt["photo_taken_date"], "2026-04-21")
        self.assertEqual(receipt["merchant_location"], {"city": "Riverton", "venue": "Riverton Airport Terminal 2"})

    def test_scan_uses_printed_date_and_seller_locale_instead_of_model_date(self):
        cases = (
            ("Riverton, UT 84065\nTrans Time: 09/10/26 16:02:13", "09/10/26", "2009-10-26", "2026-09-10"),
            ("RIVERTON UT 84065\n10/06/26 09:50:49", "10/06/26", "2010-06-26", "2026-10-06"),
            ("Country: GB\nPurchase date: 09/10/26", "09/10/26", "2009-10-26", "2026-10-09"),
            # Without a locale, only the exact capture-day interpretation can
            # be suggested, and it must stay below bulk acceptance confidence.
            ("Trans Time: 09/10/26 16:02:13", "09/10/26", "2009-10-26", "2026-09-10"),
            ("Trans Time: 09/11/26 16:02:13", "09/11/26", "2009-11-26", None),
            ("", "19.03.26", "2019-03-26", "2026-03-19"),
            ("", None, "2009-10-26", None),
        )
        client = Mock()
        with tempfile.TemporaryDirectory() as temp, patch(
            "browser_automation.build_openai_client", return_value=client,
        ), patch("local_receipts.supports_purchase_date_recovery", return_value=True):
            image = Path(temp) / "receipt.jpg"
            exif = Image.Exif()
            exif[ExifTags.Base.DateTimeOriginal] = "2026:09:10 17:15:00"
            Image.new("RGB", (100, 150), "white").save(image, exif=exif)
            for text, literal, model_date, expected in cases:
                with self.subTest(text=text, literal=literal), patch("local_receipts.read_receipt_text", return_value=text):
                    client.responses.create.return_value.output_text = json.dumps({
                        "vendor": "Sample Shop", "printed_date": literal, "receipt_date": model_date,
                        "total_amount": 12, "currency": "USD",
                    })
                    receipt, = analyze_receipts_with_llm([str(image)], "gpt-4.1-mini", "test-key")
                    self.assertEqual(receipt["printed_date"], literal)
                    self.assertEqual((receipt["receipt_date"], receipt["transaction_date"]), (expected, expected))
                    if text.startswith("Trans Time:") and expected:
                        self.assertEqual(receipt["date_source"], "transcription_unverified")
                        self.assertEqual(receipt["date_basis"], "photo_order")
                        self.assertTrue(receipt_match_evidence({}, receipt).needs_confirmation)
                    if expected is None:
                        self.assertEqual(receipt["photo_taken_date"], "2026-09-10")

    def test_scans_images_and_pdfs_with_openai_and_cleans_up_upload(self):
        client = Mock()
        client.files.create.return_value.id = "synthetic-pdf-id"
        log = ActivityLog()
        log.set_active_task("Receipt Analysis")
        progress_at_read = []
        processing_at_read = []
        messages = []
        receipts = iter((
            {"vendor": "River Cafe", "printed_date": "2026-03-19", "total_amount": 18.5, "currency": "EUR"},
            {"vendor": None, "total_amount": 0},
        ))

        def read_receipt(**_):
            state = log.get_state()
            progress_at_read.append(state["progress"])
            processing_at_read.append(log.get_receipt_scans())
            return Mock(output_text=json.dumps(next(receipts)))

        client.responses.create.side_effect = read_receipt
        with tempfile.TemporaryDirectory() as temp, patch(
            "browser_automation.build_openai_client", return_value=client,
        ) as build, patch("web.activity_log.activity_log", log):
            app_dir = Path(temp)
            image = app_dir / "receipt.jpg"
            pdf = app_dir / "receipt.pdf"
            image.write_bytes(b"synthetic-image")
            pdf.write_bytes(b"%PDF-synthetic")
            (app_dir / "state.json").write_text(json.dumps({
                "receipt_paths": [str(image), str(app_dir / "missing.pdf"), str(pdf)],
            }))
            (app_dir / "settings.json").write_text('{"receipt_ai_provider": "claude"}')
            service = ExpenseService(app_dir)
            with patch.object(service, "_get_openai_key", return_value="openai-key"):
                result = service.analyze_receipts(on_status=messages.append)

            self.assertEqual(result["analyzed"], 2)
            self.assertEqual(result["unavailable_receipt_count"], 1)
            self.assertEqual(progress_at_read, [0.0, 0.5])
            self.assertEqual(processing_at_read, [
                {str(image): "scanning", str(pdf): "queued"}, {str(pdf): "scanning"},
            ])
            self.assertEqual(log.get_receipt_scans(), {})
            self.assertEqual(log.get_state()["progress"], 1.0)
            self.assertIn(
                "Scanned receipt.jpg: Merchant: River Cafe; Purchase date: 2026-03-19; Total: 18.50 EUR",
                messages,
            )
            self.assertIn(
                "REVIEW REQUIRED: Scanned receipt.pdf: Total: 0.00; Not found: merchant, purchase date, currency",
                messages,
            )
            self.assertEqual(
                messages[-1], "Receipt scan results: 2/2 scanned; 1 with all key fields; 1 requiring review.",
            )
            build.assert_called_once_with("openai-key", http_verify_preferred=None)
            client.files.create.assert_called_once_with(
                file=("receipt.pdf", b"%PDF-synthetic", "application/pdf"), purpose="user_data",
            )
            image_request, pdf_request = client.responses.create.call_args_list
            image_content = image_request.kwargs["input"][0]["content"][1]
            self.assertEqual(image_content["type"], "input_image")
            self.assertEqual(base64.b64decode(image_content["image_url"].split(",", 1)[1]), b"synthetic-image")
            self.assertIn(
                {"type": "input_file", "file_id": "synthetic-pdf-id"}, pdf_request.kwargs["input"][0]["content"],
            )
            client.files.delete.assert_called_once_with("synthetic-pdf-id")

    def test_rescan_saves_a_completed_receipt_before_a_later_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            paths = [root / name for name in ("completed.jpg", "failed.jpg")]
            for path in paths:
                path.touch()
            sources = [str(path) for path in paths]
            save_analyses_snapshot(root, [{"source_file": source, "vendor": "Old Vendor"} for source in sources])
            service = ExpenseService(root)

            def interrupted_scan(paths, _model, _key, *, on_start, on_each, **_kwargs):
                on_start(paths[0])
                on_each({"source_file": paths[0], "vendor": "New Vendor"})
                on_start(paths[1])
                raise RuntimeError("Synthetic provider error")

            with patch("browser_automation.analyze_receipts_with_llm", side_effect=interrupted_scan):
                result = service.rescan_receipts(sources, ai=ReceiptAIConfig("synthetic", "test-key"))
            self.assertEqual(result, {"error": "Synthetic provider error"})
            receipts = {receipt.filename: receipt for receipt in ExpenseService(root).get_receipts()}
            self.assertEqual(receipts["completed.jpg"].vendor, "New Vendor")
            self.assertFalse(receipts["completed.jpg"].rescan_pending)
            self.assertEqual(receipts["failed.jpg"].vendor, "Old Vendor")
            self.assertTrue(receipts["failed.jpg"].rescan_pending)

    def test_removal_discards_saved_and_in_flight_scan_data_before_reimport(self):
        for rescan in (False, True):
            with self.subTest(rescan=rescan), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                service = ExpenseService(root)
                old = service.import_uploaded_content("same-name.jpg", b"receipt")
                analysis = {"source_file": old, "vendor": "Stale Vendor"}
                state = load_receipt_state(root)
                state["analyses"] = [analysis]
                atomic_write_json(root / "state.json", state)
                if rescan:
                    save_analyses_snapshot(root, [analysis])

                def finish(paths, _model, _key, *, on_each, **_kwargs):
                    self.assertEqual(paths, [old])
                    self.assertEqual(service.remove_receipts(paths), 1)
                    self.assertTrue(Path(old).is_file())
                    Path(old).unlink()
                    fresh = service.import_uploaded_content("same-name.jpg", b"receipt")
                    self.assertNotEqual(fresh, old)
                    on_each(analysis)
                    return [analysis]

                with patch("browser_automation.analyze_receipts_with_llm", side_effect=finish):
                    ai = ReceiptAIConfig("synthetic", "test-key")
                    result = service.rescan_receipts([old], ai=ai) if rescan else service.analyze_receipts(ai=ai)
                self.assertEqual(result, {"rescanned" if rescan else "analyzed": 0})
                self.assertEqual(load_analyses_snapshot(root), [])
                self.assertEqual(load_receipt_state(root)["analyses"], [])
                document, = ExpenseService(root).get_receipts()
                self.assertFalse(document.analyzed)
                self.assertFalse(document.raw_analysis)

    def test_html_scan_sends_a_static_pdf_and_keeps_the_original_in_documents(self):
        html = b"""<html><head><title>Mail archive metadata</title><body>
            <h1>Sample Air &amp; Rail</h1>
            <table>
              <tr><td>Purchase date:</td><td>2026-09-10</td></tr>
              <tr><td>Paid by card</td><td><strong>USD</strong>&nbsp;42.00</td></tr>
            </table>
            <div hidden><div>Hidden preheader</div></div>
            <span style="display: none">Hidden amount</span>
            <script>Script text</script><style>CSS text</style>
            <a href="https://receipt.example.test">Booking receipt</a>
            </body></html>"""
        client = Mock()
        client.files.create.return_value.id = "static-pdf"
        client.responses.create.return_value.output_text = json.dumps({
            "vendor": "Sample Air & Rail", "printed_date": None, "total_amount": 42, "currency": "USD",
        })
        with tempfile.TemporaryDirectory() as temp, patch(
            "browser_automation.build_openai_client", return_value=client,
        ):
            service = ExpenseService(Path(temp))
            source = service.import_uploaded_content("seat-receipt.HTML", html)
            self.assertEqual(service.analyze_receipts(ai=ReceiptAIConfig("fixture", "fixture-key")), {"analyzed": 1})
            doc = ExpenseService(Path(temp)).get_receipt_by_path(source)
            self.assertEqual((doc.filename, doc.vendor, doc.date), ("seat-receipt.HTML", "Sample Air & Rail", "2026-09-10"))
            self.assertEqual(Path(source).read_bytes(), html)
            name, data, mime = client.files.create.call_args.kwargs["file"]
            self.assertEqual((name, mime), ("seat-receipt.pdf", "application/pdf"))
            with pymupdf.open(stream=data, filetype="pdf") as pdf:
                self.assertEqual(
                    pdf[0].get_text().splitlines(),
                    ["Sample Air & Rail", "Purchase date: 2026-09-10", "Paid by card USD 42.00", "Booking receipt"],
                )
                self.assertEqual(pdf[0].get_links(), [])
            client.files.delete.assert_called_once_with("static-pdf")

    def test_html_without_receipt_text_requires_a_pdf_or_image_without_sending_anything(self):
        client = Mock()
        with tempfile.TemporaryDirectory() as temp, patch(
            "browser_automation.build_openai_client", return_value=client,
        ):
            root = Path(temp)
            service = ExpenseService(root)
            source = service.import_uploaded_content("empty.htm", b"<script>Dynamic receipt</script><img src='logo.png'>")
            result = service.analyze_receipts(ai=ReceiptAIConfig("fixture", "fixture-key"))
            self.assertIn("No readable receipt text in empty.htm. Save the receipt as a PDF or image.", result["error"])
            self.assertFalse(service.get_receipt_by_path(source).analyzed)
            client.files.create.assert_not_called()
            client.responses.create.assert_not_called()

    def test_scan_records_printed_evidence_without_guessed_exchange_rates(self):
        client = Mock()
        client.responses.create.return_value.output_text = json.dumps({
            "vendor": "Travel Example",
            "receipt_date": None,
            "printed_date": "03/04/26",
            "currency": "EUR",
            "total_amount": 31.25,
            "payable_total_label": "Paid",
            "card_charged_amount": 35.30,
            "card_charged_currency": "USD",
            "card_charge_label": "Actual card charge",
            "purchase_facts": ["  Munich ", "2 room nights", "Munich"],
            "estimated_usd_total": 60,
            "line_items": [{"amount": 31.25, "description": "Fare", "estimated_usd": 60}],
        })
        with tempfile.TemporaryDirectory() as temp, patch(
            "browser_automation.build_openai_client", return_value=client,
        ):
            image = Path(temp) / "receipt.jpg"
            image.write_bytes(b"synthetic-image")
            receipt, = analyze_receipts_with_llm([str(image)], "gpt-4.1-mini", "test-key")

            self.assertEqual(receipt["printed_date"], "03/04/26")
            self.assertIsNone(receipt["receipt_date"])
            self.assertEqual(receipt["matched_amount"], 31.25)
            self.assertEqual(receipt["payable_total_label"], "Paid")
            self.assertEqual(receipt["card_charged_amount"], 35.30)
            self.assertEqual(receipt["purchase_facts"], ["Munich", "2 room nights"])
            self.assertNotIn("estimated_usd_total", receipt)
            self.assertNotIn("estimated_usd", receipt["line_items"][0])
            self.assertTrue(client.responses.create.call_args.kwargs["text"]["format"]["strict"])

            client.responses.create.return_value.output_text = "not valid JSON"
            with self.assertRaisesRegex(RuntimeError, "valid receipt JSON"):
                analyze_receipts_with_llm([str(image)], "gpt-4.1-mini", "test-key")
