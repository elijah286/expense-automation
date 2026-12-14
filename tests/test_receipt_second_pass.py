"""Receipt evidence regression tests. No private fixtures or live provider calls."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import local_qwen
from browser_automation import _normalize_receipt_currency_root
from local_receipts import _merge_pages, _with_printed_facts
from matching.pipeline import approved_merchant_aliases, match_transactions_to_receipts, receipt_match_evidence
from matching.receipt_dates import printed_purchase_date, read_printed_date
from matching.receipt_place import seller_context
from receipt_matching import _Candidate, _linked_result, distinct_matching_photos, _reread_candidate
from web.service import _receipt_scan_outcome


LINE = {"line_id": "a", "merchant_name": "River Books", "currency": "USD",
        "amount": "23.50", "transaction_date": "2025-03-19"}


def scan(text, **fields):
    r = {"source_file": "receipt.jpg", "vendor": "River Books", "currency": "$",
         "total_amount": 23.5, "printed_date": "March 19, 2025", **fields}
    r["receipt_date"] = read_printed_date(r["printed_date"])
    _normalize_receipt_currency_root(r)
    return _with_printed_facts(Path(r["source_file"]), r, text, lambda _: None)


class SellerEvidenceTests(unittest.TestCase):
    def test_both_providers_keep_explicit_codes_and_unambiguous_symbols(self):
        for unit, code in (("€", "EUR"), ("₹", "INR"), ("MX$", "MXN"), ("US$", "USD"), ("RMB", "CNY")):
            with self.subTest(unit=unit):
                self.assertEqual(scan("", currency=unit)["currency"], code)
                self.assertEqual(_merge_pages([dict(total_amount=23.5, currency=unit)])["currency"], code)

    def test_dollar_without_seller_evidence_is_not_usd(self):
        for text in ("", "Bill to:\nSample Bay, FL", "Country: Panama", "Locale: en-US",
                     "Country: Canada\nCountry: USA", "Country: US\nExchange rate EUR 0.8"):
            with self.subTest(text=text):
                r = scan(text, merchant_location={"city": "Sample Bay", "region": "FL"})
                self.assertFalse(r["currency"])
                self.assertFalse(r.get("currency_inferred"))

    def test_confirm_region_on_original_and_avoid_ambiguous_abbreviations(self):
        for city, region, expected in (("Sample Bay", "FL", "USD"), ("Northport", "ON", "CAD"),
                                       ("Villa Azul", "JAL", "MXN"), ("Southport", "QLD", "AUD"),
                                       ("Northport", "WA", ""), ("Villa Azul", "BC", "")):
            with self.subTest(region=region):
                loc = {"city": city, "region": region}
                self.assertEqual(scan(f"{city} • {region}", merchant_location=loc)["currency"], expected)
                self.assertFalse(scan(f"Unrelated {region}", merchant_location=loc)["currency"])

    def test_airport_requires_named_seller_location_not_route_or_code_alone(self):
        for header, expected in [
            (["YVR International Airport"], "CA"), (["SFO Airport"], "US"),
            (["SFO"], ""), (["Flight itinerary", "SFO Airport"], ""),
            (["SFO Airport", "YVR Airport"], ""), (["Bill to"], ""),
        ]:
            with self.subTest(header=header):
                self.assertEqual(seller_context(header, {}), expected)
        self.assertFalse(scan("Bill to:\nSFO Airport")["currency"])

    def test_airport_can_repair_split_timestamp_and_currency(self):
        r = scan("YVR Airport\nTotal $23.50", printed_date="March 19, 2025")
        self.assertEqual(r["currency"], "CAD")
        self.assertTrue(r["currency_inferred"])
        us = scan("SFO Airport\n03/04/2025 9:02\nTotal $23.50", printed_date="03/04/2025 9:02")
        self.assertEqual(us["receipt_date"], "2025-03-04")

    def test_explicit_unit_beats_location_and_foreign_conflict_abstains(self):
        self.assertEqual(scan("Country: US\nTotal CAD 23.50")["currency"], "CAD")
        self.assertEqual(scan("Country: US\nTotal €23,50", currency=None)["currency"], "EUR")
        self.assertEqual(scan("Country: US", currency="CAD")["currency"], "CAD")
        self.assertFalse(scan("Country: US\nUSD 20.00\nCAD 30.00")["currency"])

    def test_conflicting_or_unrecognized_units_do_not_default_to_seller_currency(self):
        for unit in ("kr", "USD / CAD", "₩"):
            self.assertFalse(scan("Country: US", currency=unit)["currency"])
            r = _merge_pages([dict(total_amount=23.5, currency=unit, vendor="River Books")])
            self.assertFalse(_with_printed_facts(Path("r.jpg"), r, "Country: US", lambda _: None)["currency"])
        self.assertFalse(scan("Country: US\nTotal $23.50", currency="¥")["currency"])
        self.assertFalse(seller_context(["SFO Airport"], {"country": "Canada"}))

    def test_yen_sign_needs_seller_territory(self):
        for country, expected in [("JP", "JPY"), ("CN", "CNY"), ("US", "")]:
            self.assertEqual(scan(f"Country: {country}", currency="¥")["currency"], expected)
        self.assertFalse(scan("", currency="¥")["currency"])

    def test_location_inference_stays_out_of_high_confidence_in_both_matchers(self):
        r = scan("River Books\nCountry: US\nTotal $23.50")
        row, = match_transactions_to_receipts([LINE], [r])
        self.assertEqual(row["receipt_id"], "receipt.jpg")
        self.assertLess(row["confidence"], .85)
        self.assertIn("currency", row["reasoning"])
        candidate = _Candidate("receipt.jpg", r, receipt_match_evidence(LINE, r))
        ai = _linked_result(candidate, 100, None, location_tiebreak=False)
        self.assertLess(ai["confidence"], .85)
        self.assertTrue(_receipt_scan_outcome(r)[1])

    def test_explicit_agreement_still_reaches_high_confidence(self):
        row, = match_transactions_to_receipts([LINE], [scan("Total USD 23.50", currency="USD")])
        self.assertEqual(row["confidence"], 1.0)

    def test_payment_beats_earlier_parking_entry(self):
        text = "Entry:\n03/15/2025 11:08 AM\nTrans: 03/19/2025 9:04 PM\nEXIT"
        self.assertEqual(printed_purchase_date(text, allow_timestamp=True), "2025-03-19")
        self.assertEqual(printed_purchase_date(text.replace("Trans:", "rans:"), allow_timestamp=True), "2025-03-19")
        self.assertEqual(printed_purchase_date(text + "\nPaid: 03/20/2025 9:04 PM", allow_timestamp=True), "")
        self.assertEqual(printed_purchase_date(text + "\nPayment date: 2025-03-21", allow_timestamp=True), "2025-03-21")

    def test_model_date_is_not_replaced_by_an_unrelated_camera_day(self):
        with patch("local_receipts.photo_taken_date", return_value="2025-03-19"):
            a = scan("River Books\nTotal USD 23.50", printed_date="March 19, 2025")
            self.assertEqual(a["date_source"], "transcription_unverified")
            self.assertTrue(receipt_match_evidence(LINE, a).needs_confirmation)
            b = scan("River Books\nTotal USD 23.50", printed_date="03/04/25")
            self.assertFalse(b["receipt_date"])
            self.assertEqual(b["photo_taken_date"], "2025-03-19")

    def test_spanish_register_timestamp_and_sideways_text(self):
        self.assertEqual(read_printed_date("19NOV25 Hora: 14:23"), "2025-11-19")
        with patch("local_receipts.photo_taken_date", return_value="2025-03-22"):
            r = scan("Outlet 19 Mar'25 8:40 PM Ticket 44", printed_date="March 19, 2025 8:40 PM")
            self.assertEqual(r["receipt_date"], "2025-03-19")

    def test_skewed_tip_column_needs_independent_arithmetic(self):
        text = "Subtotal $18.00\nTax\nTip $1.50\nTotal $4.00\n$23.50"
        fields = dict(currency="USD", subtotal=18, tax=1.5, tip_amount=4)
        r = scan(text, **fields)
        self.assertEqual(r["total_amount"], 23.5)
        self.assertTrue(r["total_reconciled"])
        self.assertLess(match_transactions_to_receipts([LINE], [r])[0]["confidence"], .85)
        for bad in (dict(tax=2), dict(card_charged_amount=19.5), dict(pre_tip_amount=18), dict(tip_amount=None)):
            unverified = scan(text, **{**fields, **bad})
            self.assertTrue(unverified["total_amount_conflict"])
            self.assertIsNone(unverified["total_amount"])
        self.assertFalse(scan(text.replace("23.50", "29.50"), **fields).get("total_reconciled"))

    def test_two_equal_folio_payments_surface_for_review_only(self):
        text = "Total Charges (USD)\n03-19-25 Visa 4321 23.50\n03-19-25 Visa 4321 23.50"
        r = scan(text, currency=None, total_amount=47)
        self.assertEqual(r["equal_payment_hint"], {"amount": 23.5, "currency": "USD"})
        second = dict(LINE, line_id="b")
        for row in match_transactions_to_receipts([LINE, second], [r]):
            self.assertFalse(row["receipt_id"])
            self.assertTrue(row["possible_split"])
            self.assertIn("receipt.jpg", row["review_receipts"])
        self.assertFalse(match_transactions_to_receipts([LINE], [r])[0].get("possible_split"))
        self.assertNotIn("equal_payment_hint", scan(text, total_amount=48))
        self.assertNotIn("equal_payment_hint", scan(text.replace("Visa", "Room"), total_amount=47))

    def test_split_date_cell_in_a_folio_still_requires_two_printed_credits(self):
        text = ("11-11-25\n04_MasterCard 1234 3,066.00\n11-11-25. 04_MasterCard 1234 3,066.00\n"
                "Total Cargos(MXN) Total Abonos(MXN)")
        self.assertEqual(scan(text, currency="MXN", total_amount=6132)["equal_payment_hint"],
                         {"amount": 3066, "currency": "MXN"})
        for broken in (text.replace("11-11-25\n", "11-11-25\nRoom charge\n"),
                       text.replace("3,066.00", "3,065.00", 1), text.replace("04_MasterCard", "Room", 1)):
            self.assertNotIn("equal_payment_hint", scan(broken, currency="MXN", total_amount=6132))

    def test_recovered_report_cannot_teach_stale_aliases(self):
        report = {"recovered": True, "expenses": [{"kind": "credit_card", "merchant": "Airport Group",
                  "approval": {"source_file": "receipt.jpg", "approved": True}}],
                  "receipts": [{"source_file": "receipt.jpg", "analysis": scan("Total USD 23.50")}]}
        self.assertEqual(approved_merchant_aliases([], [], {}, history=[report]), {})


class RankingTests(unittest.TestCase):
    def test_near_billed_amount_requires_independent_evidence_and_stays_review_only(self):
        from matching.recommendations import rank_suggestions, review_payment

        original = dict(LINE, currency="", amount="3,066.00 MXN")
        line = dict(original, billed_amount="154.50", billed_currency="USD")
        doc = dict(source_file="bill", vendor="River Books", receipt_date="2025-03-19",
                   total_amount=154.45, currency="USD")
        result = {"decision": "no_match"}
        rank_suggestions([line], [doc], {"a": result}, {}, {})
        self.assertIn("billed amount", result["suggestion_reasons"]["bill"])
        self.assertLess(result["suggestion_scores"]["bill"], 85)
        self.assertTrue(review_payment(line, doc, result)[1])
        self.assertFalse(receipt_match_evidence(line, doc).exact_amount)
        for txn, receipt in (
            (original, doc), (dict(line, billed_currency="CAD"), doc), (dict(line, billed_amount="-154.45"), doc),
            (dict(line, billed_amount="174.45"), doc), (line, dict(doc, vendor="Other shop")),
            (line, dict(doc, receipt_date="2025-03-01")), (line, dict(doc, currency_conflict=True)),
        ):
            result = {"decision": "no_match"}
            rank_suggestions([txn], [receipt], {"a": result}, {}, {})
            self.assertFalse(result["review_receipts"])

    def test_matching_recovers_two_card_rows_from_an_older_scan_with_a_different_billing_name(self):
        from expense_lines_cache import save_analyses_snapshot, save_expense_lines_cache, load_analyses_snapshot
        from receipt_ai import ReceiptAIConfig
        from web.service import ExpenseService

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            folio, other = root / "folio.jpg", root / "booking.pdf"
            Image.new("RGB", (24, 24), "white").save(folio)
            other.touch()
            lines = [dict(line_id=k, transaction_date="11-Nov-2025", merchant_name="Hotel Operator",
                          currency="", amount="3,066.00 MXN") for k in ("a", "b")]
            lines.append(dict(line_id="c", merchant_name="Booking", transaction_date="13-Nov-2025", amount="154.45 USD"))
            save_expense_lines_cache(root, lines)
            save_analyses_snapshot(root, [
                dict(source_file=str(folio), vendor="Lakeside Inn", total_amount=6132, currency="MXN",
                     receipt_date="2025-11-13", date_basis="hotel_bill", date_source="transcription_unverified"),
                dict(source_file=str(other), vendor="Booking", receipt_date="2025-11-13",
                     total_amount=154.45, currency="USD"),
            ])
            svc = ExpenseService(root)
            printed = "11-11-25\nVisa 1234 3,066.00\n11-11-25. Visa 1234 3,066.00\nTotal Abonos(MXN)"
            with (patch("local_receipts.supports_purchase_date_recovery", return_value=True),
                  patch("local_receipts.read_receipt_text", return_value=printed) as ocr):
                svc.run_full_matching_pipeline(ai=ReceiptAIConfig("fixture", ""))
                ocr.assert_called_once_with(folio)
            self.assertEqual(load_analyses_snapshot(root)[0]["equal_payment_hint"]["amount"], 3066)
            rows = {q.transaction.line_id: q for q in svc.get_match_review_queue()}
            self.assertEqual(rows["c"].receipt.source_file, str(other))
            for key in ("a", "b"):
                self.assertIsNone(rows[key].receipt)
                self.assertEqual(rows[key].alternatives[0].source_file, str(folio))
                self.assertIn("split", rows[key].transaction.suggestion_reasons[str(folio)])
            svc.rescan_lines_for_match(["a"], ai=ReceiptAIConfig("fixture", ""))
            single = next(q for q in svc.get_match_review_queue() if q.transaction.line_id == "a")
            self.assertIsNone(single.receipt)
            self.assertIn("two printed payments", single.transaction.suggestion_reasons[str(folio)])

    def test_confirmed_payment_beats_inferred_currency_regardless_of_order(self):
        confirmed = scan("Total USD 23.50", currency="USD")
        inferred = dict(confirmed, source_file="inferred.jpg", currency_inferred=True)
        for receipts in ([inferred, confirmed], [confirmed, inferred]):
            row, = match_transactions_to_receipts([LINE], receipts)
            self.assertEqual(row["receipt_id"], "receipt.jpg")
            self.assertEqual(row["confidence"], 1.0)

    def test_scored_suggestion_survives_missing_currency_and_weak_ocr_in_both_orders(self):
        from matching.recommendations import rank_suggestions

        blurry = dict(source_file="blurry.jpg", currency_symbol="$", vendor="River Books Store",
                      total_amount=23.48, photo_taken_date="2025-03-19")
        weak = dict(source_file="other.jpg", vendor="River Books", currency="USD",
                    total_amount=40, receipt_date="2025-03-22")
        for rows in ([blurry, weak], [weak, blurry]):
            result = {"decision": "review", "review_receipts": ["other.jpg"],
                      "review_receipt_scores": {"other.jpg": 4}}
            rank_suggestions([LINE], rows, {"a": result}, {}, {})
            self.assertEqual(result["review_receipts"][0], "blurry.jpg")
            self.assertIn("photo timing", result["suggestion_reasons"]["blurry.jpg"])
            self.assertLess(result["suggestion_scores"]["blurry.jpg"], 85)
            self.assertFalse(result.get("best_receipt"))

    def test_photo_day_retrieves_misread_year_without_overriding_manual_edits(self):
        from matching.recommendations import rank_suggestions

        doc = dict(source_file="sample.jpg", currency_symbol="$", total_amount=23.50,
                   receipt_date="2022-03-19", date_source="transcription")
        for override, expected in (({}, True), ({"date_edited": True}, False), ({"date_source": "original"}, False),
                                   ({"receipt_date": "2022-04-19"}, False), ({"currency_symbol": "¥"}, False)):
            with self.subTest(override=override), patch("local_receipts.photo_taken_date", return_value="2025-03-19"):
                result = {"decision": "no_match"}
                rank_suggestions([LINE], [{**doc, **override}], {"a": result}, {}, {})
                self.assertEqual(bool(result["review_receipts"]), expected)
                self.assertFalse(result.get("best_receipt"))
                self.assertEqual(doc["receipt_date"], "2022-03-19")

    def test_suggestions_respect_declined_reserved_and_conflicting_payments(self):
        from matching.recommendations import rank_suggestions

        doc = dict(vendor="River Books", receipt_date="2025-03-19", total_amount=23.50)
        rows = [dict(doc, source_file="used"), dict(doc, source_file="declined", _rejected_lines={"a"}),
                dict(doc, source_file="conflict", currency_conflict=True),
                dict(doc, source_file="credit", total_amount=-23.50), dict(doc, source_file="fx", currency="CAD")]
        result = {"decision": "no_match"}
        rank_suggestions([LINE], rows, {"a": result}, {"b": {"source_file": "used"}}, {})
        self.assertEqual(result["review_receipts"], [])
        self.assertEqual(result["suggestion_scores"], {})

    def test_split_credit_only_applies_to_the_reconciled_document(self):
        from matching.recommendations import rank_suggestions

        lines = [LINE, dict(LINE, line_id="b")]
        folio = dict(source_file="folio", vendor="Hotel", photo_taken_date="2025-03-19", total_amount=47,
                     equal_payment_hint={"amount": 23.5, "currency": "USD"})
        meal = dict(source_file="meal", vendor="River Books", receipt_date="2025-03-19",
                    currency="USD", tip_amount=3, pre_tip_amount=15, total_amount=18)
        matches = {lid: {"possible_split": True, "decision": "review", "review_receipts": ["meal", "folio"],
                         "review_receipt_scores": {"meal": 95}} for lid in ("a", "b")}
        rank_suggestions(lines, [folio, meal], matches, {}, {})
        for result in matches.values():
            hints = result["suggestion_reasons"]
            self.assertIn("possible split", hints["folio"])
            self.assertNotIn("possible split", hints["meal"])
            self.assertIn("different total", hints["meal"])
            self.assertEqual(result["review_receipts"][0], "folio")

    def test_model_cannot_recommend_a_sale_against_a_refund(self):
        from matching.recommendations import rank_suggestions

        doc = scan("Total USD 23.50", currency="USD")
        result = {"decision": "review", "review_receipts": ["receipt.jpg"],
                  "review_receipt_scores": {"receipt.jpg": 99}}
        rank_suggestions([dict(LINE, amount="(23.50) USD")], [doc], {"a": result}, {}, {})
        self.assertEqual(result["review_receipts"], [])
        self.assertEqual(result["decision"], "no_match")

    def test_best_eligible_model_score_wins_and_tied_scores_do_not_link(self):
        from receipt_matching import _scored_match_result

        strong = scan("Total USD 23.50", currency="USD")
        weak = dict(strong, vendor="Other Shop")
        pool = {k: _Candidate(k, r, receipt_match_evidence(LINE, r)) for k, r in (("a", strong), ("b", weak))}
        for values, expected in (((96, 45), "a"), ((90, 90), None), ((45, 96), None)):
            result = _scored_match_result({"decision": "match", "candidate_scores": dict(zip(pool, values))},
                                          pool, "OpenAI", link_blocker="")
            self.assertEqual(result["best_receipt"], expected)

    def test_two_joined_folio_rows_are_scored_for_review_not_attached(self):
        text = "Total Credits (USD)\n03/19/25 Visa 1234 23.50   23.50 03/19/25 Visa 1234"
        r = scan(text, currency=None, total_amount=47)
        self.assertEqual(r["equal_payment_hint"]["amount"], 23.50)
        self.assertNotIn("equal_payment_hint", scan(text.replace("Visa", "Charge"), total_amount=47))
        self.assertNotIn("equal_payment_hint", scan(text, total_amount=50))

    def test_full_and_targeted_rescan_surface_the_leading_receipt_without_approval(self):
        from expense_lines_cache import save_analyses_snapshot, save_expense_lines_cache, load_approved_matches
        from receipt_ai import ReceiptAIConfig
        from web.service import ExpenseService

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            doc = root / "candidate.png"
            Image.new("RGB", (24, 24), "white").save(doc)
            save_expense_lines_cache(root, [LINE])
            save_analyses_snapshot(root, [dict(source_file=str(doc), currency_symbol="$", total_amount=23.5,
                                                vendor="Unrelated operator", receipt_date="2025-03-19")])
            svc = ExpenseService(root)
            ai = ReceiptAIConfig("gpt-4.1-mini", "")
            with patch("socket.socket.connect", side_effect=AssertionError("unexpected network")):
                for run in (svc.run_full_matching_pipeline, lambda **kw: svc.rescan_lines_for_match(["a"], **kw)):
                    run(ai=ai)
                    item, = svc.get_match_review_queue()
                    self.assertIsNone(item.receipt)
                    self.assertEqual(item.alternatives[0].source_file, str(doc))
                    self.assertGreater(item.transaction.suggestion_scores[str(doc)], 0)
                    self.assertEqual(svc.approve_all_high_confidence(), 0)
                    self.assertFalse(load_approved_matches(root))


class OnDeviceTests(unittest.TestCase):
    def test_identical_pixels_share_visual_read_but_preserve_saved_disagreements(self):
        with tempfile.TemporaryDirectory() as folder:
            receipts = []
            for i, name in enumerate(("Paper Kiosk", "Cedar Lodge")):
                path = Path(folder) / f"doc{i}.png"
                Image.new("RGB", (90, 90), "white").save(path)
                receipts.append(dict(scan("Total USD 23.50"), source_file=str(path), vendor=name))
            keys = {}
            actual = distinct_matching_photos([LINE], receipts, {}, set(), on_warning=self.fail,
                                               cancelled=lambda: False, include_local_checks=True, reread_keys=keys)
            self.assertEqual(actual, receipts)
            self.assertEqual(len(keys), 2)
            self.assertEqual(len(set(keys.values())), 1)
            cache, headers = {}, {}
            with (patch("local_receipts.read_receipt_text", return_value="") as ocr,
                  patch("local_receipts.reread_receipt_for_matching", return_value={}) as vision):
                for receipt in actual:
                    path = receipt["source_file"]
                    c = _Candidate(path, dict(receipt, _visual_cache_key=keys[path]), receipt_match_evidence(LINE, receipt))
                    _reread_candidate(c, LINE, Path(folder), None, cache, headers, lambda: False, lambda _: None)
                ocr.assert_called_once()
                vision.assert_called_once()

    def test_short_retry_preserves_payment_fields_and_warns_about_missing_items(self):
        with patch("local_qwen.local_qwen_installed", return_value=True), patch(
            "local_qwen._read_image", side_effect=[local_qwen._IncompleteAnswer(), {"total_amount": 23.5}]
        ) as run:
            result = local_qwen.local_reader(Path("."))(Path("photo.jpg"), lambda: False)
            self.assertTrue(result["items_incomplete"])
            fields = run.call_args.kwargs["schema"]["properties"]
            self.assertIn("card_payments", fields)
            self.assertNotIn("purchased_items", fields)
            self.assertTrue(_merge_pages([result])["items_incomplete"])

    def test_matching_rereads_bound_facts_and_keep_saved_items_even_after_retry(self):
        scan_fields = local_qwen.RECEIPT_SCAN_SCHEMA["properties"]
        self.assertEqual(scan_fields["purchased_items"]["maxItems"], 16)
        self.assertEqual(scan_fields["purchase_facts"]["maxItems"], 4)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "receipt.png"
            Image.new("RGB", (90, 180), "white").save(path)
            for region, missing in (("header", {"receipt_date": ""}), ("payment", {"total_amount": 20})):
                fresh = {"vendor": "River Books", "receipt_date": "2025-03-19",
                         "total_amount": 23.50, "currency": "USD"}
                items = [{"description": "Field guide"}]
                saved = {**fresh, **missing, "purchased_items": items}
                candidate = _Candidate(str(path), saved, receipt_match_evidence(LINE, saved))
                messages, cache = [], {}
                with (self.subTest(region=region),
                      patch("local_qwen.local_qwen_installed", return_value=True),
                      patch("local_qwen._read_image", side_effect=[local_qwen._IncompleteAnswer(), fresh]) as run):
                    checked = _reread_candidate(
                        candidate, LINE, Path(folder), None, cache, {str(path): "Total USD 23.50"},
                        lambda: False, messages.append,
                    )
                    self.assertIn((str(path), region), cache)
                    self.assertTrue(checked.can_link)
                    self.assertEqual(checked.analysis["purchased_items"], items)
                    self.assertFalse(any(m.startswith(local_qwen.LOCAL_WARNING_PREFIX) for m in messages))
                    self.assertEqual(run.call_count, 2)
                    for call in run.call_args_list:
                        schema = call.kwargs["schema"]
                        self.assertEqual(set(schema["required"]), set(scan_fields) - {"purchased_items", "trip_miles"})
                        self.assertEqual(schema["properties"]["purchase_facts"]["maxItems"], 1)
                        self.assertNotIn("purchased_items", call.kwargs["prompt"])

    def test_canceled_payment_reread_cannot_repair_a_match(self):
        line = {**LINE, "merchant_name": "Cedar Lodge"}
        saved = {"vendor": "Cedar Lodge", "receipt_date": "2025-03-19", "total_amount": 20, "currency": "USD"}
        with tempfile.TemporaryDirectory() as folder, patch("local_receipts.local_reader") as reader:
            path = Path(folder) / "folio.png"
            Image.new("RGB", (90, 180), "white").save(path)
            candidate = _Candidate(str(path), saved, receipt_match_evidence(line, saved))
            reader.return_value.return_value = {**saved, "total_amount": 23.5, "purchase_facts": ["Canceled"]}
            checked = _reread_candidate(candidate, line, Path(folder), None, {}, {str(path): "Total USD 23.50"},
                                        lambda: False, lambda _: None)
        self.assertTrue(checked.analysis["transaction_canceled"])
        self.assertFalse(checked.can_link)

    def test_no_retry_on_cancellation_or_unrelated_requests(self):
        with patch("local_qwen.local_qwen_installed", return_value=True), patch(
            "local_qwen._read_image", side_effect=local_qwen._IncompleteAnswer()
        ) as run:
            reader = local_qwen.local_reader(Path("."))
            with self.assertRaises(local_qwen.LocalScanCancelled):
                reader(Path("receipt.jpg"), lambda: True)
            with self.assertRaises(local_qwen._IncompleteAnswer):
                reader(None, lambda: False)
            self.assertEqual(run.call_count, 2)

    def test_runtime_diagnostics_are_actionable_without_echoing_private_input(self):
        for status, stderr, expected in (
            (1, "ggml_metal: out of memory", "Close other"),
            (1, "GPU out of memory", "graphics memory"),
            (1, "decode: failed to find a memory slot for batch", "context window"),
            (1, "No space left on device", "disk"),
            (0xC0000017, "", "memory"),
            (-1073741523, "", "memory"),
            (-9, "", "possible"),
            (1, "unknown", "did not identify"),
        ):
            with self.subTest(status=status, stderr=stderr):
                error = local_qwen._runtime_failure(status, "PRIVATE_PAYLOAD " + stderr)
                self.assertIn(expected, str(error))
                self.assertNotIn("PRIVATE_PAYLOAD", str(error))

    def test_resource_errors_survive_windows_and_posix_boundaries(self):
        import errno
        for number, winerror, expected in (
            (errno.ENOMEM, None, "memory"), (errno.ENOSPC, None, "disk"),
            (None, 1455, "memory"), (None, 112, "disk"), (None, 8, "memory"),
        ):
            error = OSError(number, "sensitive")
            if winerror is not None:
                error.winerror = winerror
            self.assertIn(expected, local_qwen.local_resource_message(error))
        self.assertEqual(local_qwen.local_resource_message(ValueError()), "")

    def test_mid_batch_memory_failure_reports_partial_progress_and_stops(self):
        from local_receipts import analyze_receipts_locally

        with tempfile.TemporaryDirectory() as temp, patch("local_receipts.local_reader") as reader, patch(
            "local_receipts.read_receipt_text", return_value="Total USD 23.50",
        ), patch("socket.socket.connect", side_effect=AssertionError("Unexpected network")):
            paths = [str(Path(temp) / f"fixture-{i}.jpg") for i in range(3)]
            for path in paths:
                Image.new("RGB", (120, 200), "white").save(path)
            reader.return_value.side_effect = [{"total_amount": 23.5, "currency": "USD"}, MemoryError()]
            saved = []
            with self.assertRaises(local_qwen.LocalResourceError) as ctx:
                analyze_receipts_locally(paths, Path(temp), on_status=lambda _: None, on_each=saved.append,
                                         cancel_check=lambda: False)
            self.assertIn("fixture-1.jpg", str(ctx.exception))
            self.assertIn("memory", str(ctx.exception))
            self.assertIn("Previously saved", str(ctx.exception))
            self.assertEqual([s["source_file"] for s in saved], paths[:1])
            self.assertEqual(reader.return_value.call_count, 2)

    def test_resource_failure_in_expense_details_reports_saved_matches_and_stops(self):
        from receipt_ai import ReceiptAIConfig
        from web.service import ExpenseService

        with tempfile.TemporaryDirectory() as folder:
            service = ExpenseService(Path(folder))
            source = Path(folder) / "receipt.jpg"
            source.touch()
            lines = [LINE, dict(LINE, line_id="b")]
            matches = {line["line_id"]: {"best_receipt": str(source)} for line in lines}
            with (patch.object(service, "_save_matching_results") as save,
                  patch.object(service, "get_portal_expense_types", return_value=["Meals"]),
                  patch("web.service.suggest_receipt_details", side_effect=MemoryError()) as suggest,
                  self.assertRaises(local_qwen.LocalResourceError) as ctx):
                service._save_matches_with_details(lines, [], matches, ReceiptAIConfig("qwen", "", mode="local"))
            save.assert_called_once()
            suggest.assert_called_once()
            self.assertIn("Matches were saved", str(ctx.exception))
            self.assertIn("memory", str(ctx.exception))

    def test_context_retry_distinguishes_model_limit_from_device_memory(self):
        with patch("local_qwen.local_qwen_installed", return_value=True), patch(
            "local_qwen._read_image", side_effect=[local_qwen._ContextLimit(), {"total_amount": 10}]
        ):
            result = local_qwen.local_reader(Path("."))(Path("image.jpg"), lambda: False)
            notice = local_qwen.retry_notice(result["local_retry"])
            self.assertIn("amount of information", notice)
            self.assertIn("skipped the item list", notice)
            self.assertNotIn("memory", notice)

    def test_memory_failure_never_starts_a_second_model_call(self):
        with patch("local_qwen.local_qwen_installed", return_value=True), patch(
            "local_qwen._read_image", side_effect=local_qwen.LocalResourceError("Out of memory")
        ) as run:
            with self.assertRaises(local_qwen.LocalResourceError):
                local_qwen.local_reader(Path("."))(Path("image.jpg"), lambda: False)
            run.assert_called_once()
