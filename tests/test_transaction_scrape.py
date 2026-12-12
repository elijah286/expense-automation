"""Verify Oracle scrape completeness and reconciliation without live credentials."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from playwright.sync_api import sync_playwright

from browser.reliability import OracleOperationCancelled
from browser.scraper import TransactionScraper
from expense_lines_cache import (
    load_analyses_snapshot,
    load_approved_matches,
    load_expense_lines_cache,
    load_receipt_line_matches,
    save_analyses_snapshot,
    save_approved_matches,
    save_expense_lines_cache,
    save_receipt_line_matches,
)
from web.activity_log import activity_log
from web.manual_expenses import ManualExpenseStore
from web.service import ExpenseService


PORTAL = "https://oracle.example.test/login"
SCOPE = "synthetic-scope"


def charge(merchant, row_index, *, page_index=0):
    return {
        "merchant_name": merchant, "transaction_date": "2026-10-12", "amount": "9.50",
        "currency": "USD", "page_index": page_index, "row_index": row_index,
    }


class TransactionReconciliationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.service = ExpenseService(self.root)
        (self.root / "settings.json").write_text(json.dumps({"legacy_url": PORTAL, "approver": "Manager"}))
        self.report = self.service.create_expense_report_group("October")
        self.before = [
            dict(charge("Old charge", 0), line_id="p0:r0"),
            dict(charge("Kept charge", 1), line_id="p0:r1"),
        ]
        save_expense_lines_cache(self.root, self.before, oracle_scope=SCOPE)
        self.service.assign_transactions_to_report(["p0:r0", "p0:r1"], self.report.id)
        self.receipt = self.root / "receipt.png"
        self.receipt.write_bytes(b"synthetic receipt")
        self.matches = {
            lid: {"best_receipt": str(self.receipt), "confidence": 0.95} for lid in ("p0:r0", "p0:r1")
        }
        self.approved = {lid: {"source_file": str(self.receipt)} for lid in self.matches}
        save_receipt_line_matches(self.root, self.matches)
        save_approved_matches(self.root, self.approved)

    def refresh(self, rows, *, scope=SCOPE, confirm_legacy_scope=False):
        with patch.object(TransactionScraper, "scrape", return_value=(rows, scope)):
            return self.service.run_scrape(confirm_legacy_scope=confirm_legacy_scope)

    def assert_import_unchanged(self):
        self.assertEqual(load_expense_lines_cache(self.root)[0], self.before)
        self.assertEqual(load_receipt_line_matches(self.root), self.matches)
        self.assertEqual(load_approved_matches(self.root), self.approved)
        self.assertEqual(self.service.get_expense_report_groups()[0].line_ids, ["p0:r0", "p0:r1"])

    def test_equal_size_refresh_preserves_moved_charge_without_reusing_ids(self):
        fresh = [charge("Kept charge", 0), charge("New charge", 1)]
        result = self.refresh(fresh)
        self.assertEqual((result["new"], result["removed"], result["after"]), (1, 1, 2))
        kept, new = load_expense_lines_cache(self.root)[0]
        self.assertEqual((kept["line_id"], kept["row_index"]), ("p0:r1", 0))
        self.assertNotIn(new["line_id"], {"p0:r0", "p0:r1"})
        self.assertEqual(load_receipt_line_matches(self.root), {"p0:r1": self.matches["p0:r1"]})
        self.assertEqual(load_approved_matches(self.root), {"p0:r1": self.approved["p0:r1"]})
        self.assertEqual(self.service.get_expense_report_groups()[0].line_ids, ["p0:r1"])

        result = self.refresh([charge("New charge", 0), charge("Kept charge", 2, page_index=1)])
        self.assertEqual((result["new"], result["removed"]), (0, 0))
        self.assertEqual([line["line_id"] for line in load_expense_lines_cache(self.root)[0]], [
            new["line_id"], "p0:r1",
        ])

    def test_refresh_drops_stale_merchant_location_without_changing_the_transaction_id(self):
        self.before[1]["merchant_location"] = {"city": "Riverton", "region": "UT"}
        save_expense_lines_cache(self.root, self.before, oracle_scope=SCOPE)

        self.refresh([charge("Kept charge", 6)])

        refreshed, = load_expense_lines_cache(self.root)[0]
        self.assertEqual(refreshed["line_id"], "p0:r1")
        self.assertNotIn("merchant_location", refreshed)

    def test_confirmed_empty_clears_only_the_active_transaction_data(self):
        save_analyses_snapshot(self.root, [{"source_file": str(self.receipt), "vendor": "Example"}])
        self.service.assign_receipts_to_report([str(self.receipt)], self.report.id)
        store = ManualExpenseStore(self.root)
        draft = store.save(
            kind="cash", transaction_date="2026-10-12", amount="5", merchant="Parking",
            description="Airport parking", expense_type="Parking", report_id=self.report.id,
        )
        snapshot_id = self.service.history.create({
            "submitted_at": "2026-09-12", "expenses": [{"line_id": "p0:r0"}], "receipts": [],
        })
        archived = self.service.history.get(snapshot_id)
        analyses = load_analyses_snapshot(self.root)

        result = self.refresh([])
        self.assertEqual((result["new"], result["removed"], result["after"]), (0, 2, 0))
        self.assertEqual(load_expense_lines_cache(self.root)[0], [])
        self.assertEqual(load_receipt_line_matches(self.root), {})
        self.assertEqual(load_approved_matches(self.root), {})
        self.assertEqual(self.service.get_expense_report_groups()[0].line_ids, [])
        self.assertEqual(self.service.get_receipt_report_assignments(), {str(self.receipt): self.report.id})
        self.assertEqual(self.receipt.read_bytes(), b"synthetic receipt")
        self.assertEqual(load_analyses_snapshot(self.root), analyses)
        self.assertEqual(store.list(), [draft])
        self.assertEqual(self.service.history.get(snapshot_id), archived)

    def test_failed_cancelled_and_wrong_scope_scrapes_leave_the_import_intact(self):
        with patch.object(TransactionScraper, "scrape", side_effect=RuntimeError("Missing page 2")):
            with self.assertRaisesRegex(RuntimeError, "Missing page 2"):
                self.service.run_scrape()
        self.assert_import_unchanged()

        with patch.object(activity_log, "is_cancel_requested", return_value=True):
            with self.assertRaises(OracleOperationCancelled):
                self.refresh([])
        self.assert_import_unchanged()

        with self.assertRaisesRegex(RuntimeError, "different Oracle account"):
            self.refresh([], scope="different-scope", confirm_legacy_scope=True)
        self.assert_import_unchanged()

    def test_legacy_import_requires_confirmation_then_remembers_the_scope(self):
        save_expense_lines_cache(self.root, self.before)
        self.assertTrue(self.service.scrape_needs_scope_confirmation())
        with self.assertRaisesRegex(RuntimeError, "Confirm"):
            self.refresh([charge("Kept charge", 0)])
        self.assert_import_unchanged()
        self.assertEqual(self.refresh([charge("Kept charge", 0)], confirm_legacy_scope=True)["removed"], 1)
        self.assertFalse(self.service.scrape_needs_scope_confirmation())
        self.assertEqual(load_expense_lines_cache(self.root)[1]["oracle_scope"], SCOPE)

    def test_identical_charges_are_not_trusted_with_old_approvals(self):
        save_expense_lines_cache(self.root, [
            dict(charge("Same charge", 0), line_id="p0:r0"),
            dict(charge("Same charge", 1), line_id="p0:r1"),
        ], oracle_scope=SCOPE)
        result = self.refresh([charge("Same charge", 0)])
        self.assertEqual((result["new"], result["removed"], result["ambiguous"]), (0, 1, 1))
        self.assertEqual(load_approved_matches(self.root), {})
        self.assertEqual(self.service.get_expense_report_groups()[0].line_ids, [])


class OracleTransactionTableTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page()
        self.addCleanup(self.page.close)
        self.scraper = TransactionScraper()
        self.scraper.browser_page = self.page
        self.scraper.expense_table_go_to_first_page_in_any_frame = Mock()
        self.scraper._wait_for_oracle_page_stable = Mock()

    def show_table(self, rows="", pager="", notice=""):
        self.page.set_content(f"""
            <div><span>Logged In As:</span><span>Synthetic Employee</span></div>
            <h1>Step 2 of 6</h1><h2>Credit Card Transactions</h2>
            <section>{pager}
              <table><thead><tr><th>Select</th><th>Merchant</th><th>Date</th>
                <th>Currency</th><th>Amount</th></tr></thead><tbody>{rows}</tbody></table>
              {notice}
            </section>
            <button>Save</button><button>Next</button>
        """)

    def show_charge(self, pager, *, amount="9.50"):
        self.show_table(
            f"<tr><td><input type=checkbox></td><td>Cafe</td><td>2026-10-12</td><td>USD</td><td>{amount}</td></tr>",
            pager=pager,
        )

    def test_actual_empty_state_is_distinct_from_an_unloaded_table(self):
        for rows, pager in (("<tr><td colspan=5>No results found.</td></tr>", ""), ("", "<span>0 - 0 of 0</span>")):
            with self.subTest(rows=rows, pager=pager), patch.object(self.scraper, "click_text_in_any_frame") as click:
                self.show_table(rows, pager)
                self.scraper._scrape_credit_card_transactions()
                self.assertEqual(self.scraper._scraped_expense_lines, [])
                click.assert_not_called()

        self.show_table(notice="<div hidden>No credit card transactions available.</div>")
        with self.assertRaisesRegex(RuntimeError, "Could not find the credit card transactions table"):
            self.scraper._scrape_credit_card_transactions()

    def test_missing_next_page_and_malformed_rows_do_not_complete(self):
        with patch.object(self.scraper, "click_expense_table_pagination_next_in_any_frame", return_value=False):
            self.show_charge("<span>1 - 1 of 2</span>")
            with self.assertRaisesRegex(RuntimeError, "did not advance"):
                self.scraper._scrape_credit_card_transactions()

        self.show_charge("<span>1 - 2 of 2</span>")
        with self.assertRaisesRegex(RuntimeError, "page range or row count"):
            self.scraper._scrape_credit_card_transactions()

        self.show_charge("", amount="")
        with self.assertRaisesRegex(RuntimeError, "read every credit-card transaction"):
            self.scraper._scrape_credit_card_transactions()

    def test_pager_without_a_verifiable_range_is_not_a_single_page(self):
        self.show_charge("<a href='#' aria-label='Next 1'>&rsaquo;</a>")
        with self.assertRaisesRegex(RuntimeError, "verify Oracle's pagination"):
            self.scraper._scrape_credit_card_transactions()

        self.show_charge("")
        self.scraper._scrape_credit_card_transactions()
        self.assertEqual([row["merchant_name"] for row in self.scraper._scraped_expense_lines], ["Cafe"])

    def test_import_reads_only_explicit_merchant_location_columns(self):
        self.page.set_content("""
            <div><span>Logged In As:</span><span>Synthetic Employee</span></div>
            <h1>Step 2 of 6</h1><h2>Credit Card Transactions</h2>
            <table><thead><tr>
                <th>Select</th><th>Merchant City</th><th>Merchant</th><th>Date</th>
                <th>Currency</th><th>Amount</th><th>Merchant State/Province</th>
                <th>Merchant Latitude</th><th>Merchant Longitude</th><th>Cardholder Country</th>
            </tr></thead><tbody><tr>
                <td><input type="checkbox"></td><td>Riverton</td><td>Market Cafe</td>
                <td>2026-10-12</td><td>USD</td><td>9.50</td><td>UT</td>
                <td>40.5</td><td>-110.5</td><td>CA</td>
            </tr></tbody></table>
            <button>Save</button><button>Next</button>
        """)

        self.scraper._scrape_credit_card_transactions()

        row, = self.scraper._scraped_expense_lines
        self.assertEqual(row["merchant_name"], "Market Cafe")
        self.assertEqual(row["merchant_location"], {
            "city": "Riverton", "region": "UT", "latitude": "40.5", "longitude": "-110.5",
        })

    def test_scope_uses_visible_signed_in_account_and_configured_responsibility(self):
        self.show_table()
        first = self.scraper._oracle_scrape_scope(PORTAL)
        self.assertEqual(first, self.scraper._oracle_scrape_scope(PORTAL))
        other_responsibility = TransactionScraper(nav_menu_label="Proxy iExpenses")
        other_responsibility.browser_page = self.page
        self.assertNotEqual(first, other_responsibility._oracle_scrape_scope(PORTAL))
        self.page.get_by_text("Synthetic Employee", exact=True).evaluate("el => { el.textContent = 'Another Employee'; }")
        self.assertNotEqual(first, self.scraper._oracle_scrape_scope(PORTAL))
        self.page.set_content("<div hidden>Logged In As: Another Employee</div>")
        with self.assertRaisesRegex(RuntimeError, "Could not verify the signed-in Oracle account"):
            self.scraper._oracle_scrape_scope(PORTAL)
