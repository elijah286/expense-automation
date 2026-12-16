"""Local vendor evidence and classification preferences in Settings."""
from decimal import Decimal

from babel.numbers import get_currency_precision
from nicegui import ui


def _amount(row):
    if not row["amount"]:
        return ""
    value = Decimal(row["amount"])
    digits = max(get_currency_precision(row["currency"]), -value.as_tuple().exponent)
    return f"{value:,.{digits}f} {row['currency']}"


def vendor_memory_settings(service):
    with ui.card().classes("w-full mb-6 gap-3").style(
        "border-radius:16px;padding:clamp(16px,4vw,32px);max-width:800px"
    ).props('role=region aria-label="Vendor memory"'):
        ui.label("Vendor memory").classes("text-base font-bold")
        ui.label(
            "Matching learns from saved receipts, completed reports and your corrections across reports. "
            "Review mixed vendors or choose a default for charges without receipts. "
            "Purchase history stays on this device."
        ).classes("text-sm").style("color:var(--text-muted)")
        ui.button("Manage vendor memory", icon="storefront",
                  on_click=lambda: _open_memory(service)).props("outline no-caps")


def _open_memory(service):
    options = service.get_portal_expense_types()
    vendors = []
    page = 0
    size = 8

    def reload(*, rebuild=False):
        try:
            vendors[:] = service.vendor_summary(rebuild=rebuild)
        except (OSError, ValueError):
            ui.notify("Could not load vendor memory. Check saved reports and try again.", type="negative")
            return
        listing.refresh()
        if rebuild:
            status.set_text("Rebuilt vendor memory using available purchases.")

    def change(vendor, **kwargs):
        try:
            service.edit_vendor_memory(vendor["key"], **kwargs)
        except (OSError, ValueError) as exc:
            ui.notify(str(exc) if isinstance(exc, ValueError) else "Could not save vendor memory.", type="negative")
            return False
        reload()
        return True

    def review(vendor):
        def save_default():
            if change(vendor, default=default.value or ""):
                details.close()
                status.set_text("Default updated.")

        def forget():
            def confirmed():
                if change(vendor, forget=True):
                    confirm.close()
                    details.close()
                    status.set_text("Vendor forgotten. Future purchases can teach the app again.")

            with ui.dialog() as confirm, ui.card().classes("p-6 gap-4"):
                ui.label("Forget this vendor?").classes("text-lg font-bold")
                ui.label("Remove the default and exclude existing purchases from memory, even after rebuilding. "
                         "Your receipts, reports and transaction edits stay intact.").classes("text-sm")
                with ui.row().classes("self-end"):
                    ui.button("Cancel", on_click=confirm.close).props("flat no-caps")
                    ui.button("Confirm forget", on_click=confirmed).props("unelevated no-caps color=negative")
            confirm.open()

        def correct(row):
            def save():
                if choice.value and change(vendor, purchase_id=row["id"], category=choice.value):
                    editor.close()
                    details.close()
                    status.set_text("Memory corrected.")

            with ui.dialog() as editor, ui.card().classes("w-96 p-6"):
                ui.label("Correct memory").classes("text-lg font-bold")
                ui.label("This changes future suggestions only. Saved reports and receipts stay intact.").classes("text-sm")
                choice = ui.select(options, label="Correct expense type",
                                   value=row["category"] if row["category"] in options else None).props(
                    "outlined dense").classes("w-full")
                with ui.row().classes("self-end"):
                    ui.button("Cancel", on_click=editor.close).props("flat no-caps")
                    save_button = ui.button("Save correction", on_click=save).props("unelevated no-caps")
                    save_button.set_enabled(bool(choice.value))
                    choice.on_value_change(lambda event: save_button.set_enabled(bool(event.value)))
            editor.open()

        with ui.dialog() as details, ui.card().classes("gap-3 p-5").style(
            "width:680px;max-width:95vw;max-height:88vh;flex-wrap:nowrap"
        ):
            with ui.row().classes("w-full items-center flex-nowrap"):
                ui.label(vendor["name"]).classes("text-lg font-bold grow break-words min-w-0")
                ui.button(icon="close", on_click=details.close).props('flat round dense aria-label="Close vendor"')
            if vendor["counts"]:
                with ui.row().classes("w-full gap-2"):
                    for category, n in vendor["counts"].items():
                        ui.label(f"{n} {category}").classes("text-sm font-medium rounded-lg px-2 py-1").style(
                            "background:rgba(59,130,246,0.10)")
            ui.label("Defaults apply only without a receipt. Your transaction edits always take priority.").classes(
                "text-xs text-slate-500")
            with ui.row().classes("w-full items-center gap-2"):
                default = ui.select(options, label="Default expense type",
                                    value=vendor["default"] if vendor["default"] in options else None).props(
                    "outlined dense clearable").classes("grow min-w-0").style("flex-basis:220px")
                ui.button("Save default", on_click=save_default).props("no-caps unelevated")
            if not options:
                ui.label("Add Oracle expense types in Settings to make corrections.").classes("text-sm")
            if vendor["earlier"]:
                ui.label("Earlier vendor type · " + ", ".join(vendor["earlier"])).classes("text-sm")
                ui.label("The old list did not record purchase counts or approvals.").classes("text-xs text-slate-500")
            else:
                ui.label("Purchase history").classes("font-semibold text-sm")
            with ui.column().classes("w-full gap-1 overflow-auto min-h-0").style("min-height:90px"):
                for row in vendor["purchases"]:
                    with ui.row().classes("w-full items-center gap-2 flex-nowrap py-2").style(
                        "border-bottom:1px solid var(--border-default,#e2e8f0)"
                    ):
                        with ui.column().classes("grow gap-1 min-w-0"):
                            amount = _amount(row)
                            ui.label(" · ".join(filter(None, [row["date"], amount, row["source"]]))).classes(
                                "text-xs text-slate-500")
                            ui.label(" · ".join(dict.fromkeys(filter(None, [
                                row["product"], row["category"] or "Unclear",
                            ])))).classes("text-sm font-medium break-words")
                        if options:
                            ui.button("Correct", on_click=lambda r=row: correct(r)).props("flat dense no-caps")
            ui.button("Forget vendor", icon="delete_outline", on_click=forget).props("flat no-caps color=negative")
        details.open()

    def move(value):
        nonlocal page
        page = value
        listing.refresh()

    @ui.refreshable
    def listing():
        nonlocal page
        query = (search.value or "").strip().casefold()
        results = [v for v in vendors if query in v["name"].casefold() or query in v["key"]]
        page = min(page, max(0, (len(results) - 1) // size))
        with ui.column().classes("w-full gap-0 overflow-auto min-h-0"):
            if not results:
                ui.label("No matching vendors." if query else "No purchases to learn from yet.").classes("text-sm py-4")
            for vendor in results[page * size:(page + 1) * size]:
                with ui.row().classes("items-center flex-nowrap gap-2 w-full py-2").style(
                    "border-bottom:1px solid var(--border-default,#e2e8f0)"
                ):
                    with ui.column().classes("min-w-0 grow gap-1"):
                        ui.label(vendor["name"]).classes("text-sm font-semibold break-words")
                        count = vendor["count"]
                        summary = f"{count} purchase{'s' if count != 1 else ''} · {vendor['category']}"
                        if vendor["earlier"]:
                            summary = "Earlier vendor type · " + ", ".join(vendor["earlier"])
                        if count > 1:
                            top = max(vendor["counts"], key=vendor["counts"].get)
                            if vendor["category"] == "Mixed":
                                summary += f" · {vendor['consistency']}% {top}"
                            else:
                                summary += f" · {vendor['consistency']}% agree"
                        if vendor["default"]:
                            summary += f" · Default {vendor['default']}"
                        ui.label(summary).classes("text-xs text-slate-500")
                    ui.button("Review", on_click=lambda v=vendor: review(v)).props("flat no-caps")
        with ui.row().classes("w-full items-center justify-between gap-1"):
            ui.button("Rebuild memory", icon="refresh", on_click=lambda: reload(rebuild=True)).props("flat no-caps")
            with ui.row().classes("items-center gap-1"):
                ui.button(icon="chevron_left", on_click=lambda: move(page - 1)).props(
                    'flat dense aria-label="Previous vendors"').set_enabled(page > 0)
                ui.label(f"{page + 1} / {max(1, (len(results) + size - 1) // size)}").classes("text-xs")
                ui.button(icon="chevron_right", on_click=lambda: move(page + 1)).props(
                    'flat dense aria-label="Next vendors"').set_enabled((page + 1) * size < len(results))

    with ui.dialog() as dialog, ui.card().classes("gap-3 p-5").style(
        "width:700px;max-width:95vw;max-height:88vh;flex-wrap:nowrap"
    ):
        with ui.row().classes("items-center justify-between w-full"):
            ui.label("Vendor memory").classes("text-lg font-bold")
            ui.button(icon="close", on_click=dialog.close).props('flat round dense aria-label="Close vendor memory"')
        ui.label("Each vendor shows up to 100 recent purchases and the share of its most common type. "
                 "Rebuilding keeps your corrections and defaults.").classes("text-xs text-slate-500")
        search = ui.input("Search vendors", on_change=lambda: move(0)).props("dense outlined clearable").classes("w-full")
        status = ui.label("").props("role=status").classes("text-xs text-green-700")
        listing()
    dialog.open()
    reload()
