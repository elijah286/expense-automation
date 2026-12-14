"""Browser-local column layouts for the app's grids and HTML tables."""

import json
from html import escape
from typing import NamedTuple

from nicegui import ui


class Column(NamedTuple):
    key: str
    label: str = ""  # Unlabelled selection and action columns stay in place.
    width: int = 64
    grow: float = 0

    @property
    def track(self) -> str:
        return f"minmax({self.width}px, {self.grow}fr)" if self.grow else f"{self.width}px"


def column_grid_style(columns: tuple[Column, ...], inset: int) -> str:
    return (
        f"--ea-default-column-tracks:{' '.join(col.track for col in columns)};"
        f"--ea-default-column-min-width:{sum(col.width for col in columns) + inset}px"
    )


def table_columns(
    key: str, title: str, columns: tuple[Column, ...], *, grid_inset: int | None = None,
) -> ui.element:
    with ui.element("div").classes("ea-column-layout") as layout:
        if grid_inset is not None:
            layout.style(column_grid_style(columns, grid_inset))
        checks = "".join(
            f'<label><input type="checkbox" value="{escape(col.key)}" checked>{escape(col.label)}</label>'
            for col in columns if col.label
        )
        options_id = f"ea-column-options-{layout.id}"
        ui.html(
            '<div class="ea-column-menu">'
            f'<button type="button" class="ea-column-toggle" disabled aria-label="Columns for {escape(title)}" '
            f'aria-expanded="false" aria-controls="{options_id}">Columns</button>'
            f'<div class="ea-column-options" id="{options_id}">'
            '<p>Drag a header edge or use its Left and Right arrow keys to resize.</p>'
            f'{checks}<button type="button">Reset columns</button>'
            '</div></div><div class="ea-column-status" role="status"></div>',
            sanitize=False,
        )
        ui.element("style")
    config = [
        {"key": col.key, "label": col.label, "width": col.width, "track": col.track}
        for col in columns
    ]
    ui.run_javascript(
        f"window.eaTableColumns(getHtmlElement({layout.id}), "
        f"{json.dumps(key)}, {json.dumps(config)}, {json.dumps(grid_inset)})"
    )
    return layout


TABLE_COLUMNS_HEAD = """
<style>
.ea-column-layout { width: 100%; min-width: 0; }
.ea-column-menu { position: relative; width: max-content; margin-block: 0 8px; color: var(--text-body); }
.ea-column-toggle, .ea-column-options button {
    cursor: pointer;
    padding: 4px 10px;
    border: 1px solid var(--border-default);
    border-radius: 6px;
    background: var(--bg-card);
    font-size: .8rem;
    font-weight: 600;
}
.ea-column-toggle::after {
    content: "";
    display: inline-block;
    border: 4px solid transparent;
    border-top-color: currentColor;
    margin-inline-start: 6px;
    transform: translateY(2px);
}
.ea-column-toggle:disabled { cursor: default; opacity: .6; }
.ea-column-menu:has(> .ea-column-toggle[aria-expanded="true"]) { z-index: 20; }
.ea-column-toggle[aria-expanded="true"] + .ea-column-options { display: grid; }
.ea-column-options {
    position: absolute;
    inset: calc(100% + 4px) auto auto 0;
    display: none;
    gap: 4px;
    width: min(220px, calc(100vw - 32px));
    box-sizing: border-box;
    max-height: max(0px, calc(100dvh - var(--activity-panel-height, 0px) - var(--ea-column-menu-bottom, 0px) - 12px));
    overflow-y: auto;
    padding: 10px;
    border: 1px solid var(--border-default);
    border-radius: 8px;
    background: var(--bg-card);
    box-shadow: 0 4px 16px #0002;
    font-size: .8rem;
}
.ea-column-options[data-open-above] {
    inset: auto auto calc(100% + 4px) 0;
    max-height: var(--ea-column-menu-room-above);
}
.ea-column-options p { margin: 0 0 4px; color: var(--text-muted); }
.ea-column-options label { display: flex; align-items: center; gap: 8px; padding: 2px 4px; cursor: pointer; }
.ea-column-options input { accent-color: #3b82f6; }
.ea-column-options button { justify-self: start; margin-top: 4px; }
.ea-column-status:not(:empty) { font-size: .75rem; color: var(--badge-low-color); margin-bottom: 4px; }
.ea-column-layout [data-ea-column] { min-width: 0; }
.ea-column-layout :not(.ea-column-head) > [data-ea-column] { overflow: hidden; }
.ea-column-layout :is([data-ea-column], th):has(> .ea-column-grip) { position: relative; }
.ea-column-head > [data-ea-column] { align-self: stretch; }
.ea-column-grip {
    position: absolute;
    inset: 0 0 0 auto;
    width: 10px;
    cursor: col-resize;
    touch-action: none;
    user-select: none;
    z-index: 1;
}
.ea-column-grip::after {
    content: "";
    position: absolute;
    inset: 4px 0 4px auto;
    width: 2px;
    background: var(--border-default);
}
.ea-column-grip:is(:hover, :active, :focus-visible)::after { background: #3b82f6; }
[data-ea-column-fixed] :is(th, td) { box-sizing: border-box; overflow: hidden; text-overflow: ellipsis; }
[data-ea-column-fixed] td { overflow-wrap: anywhere; }
</style>
<script>
(() => {
    const maxWidth = 1600;
    const minWidth = column => Math.min(48, column.width);
    const clamp = (width, column) => Math.max(minWidth(column), Math.min(maxWidth, Math.round(width)));
    const expandedToggle = '.ea-column-toggle[aria-expanded="true"]';

    function fitOptions(toggle) {
        const options = toggle.nextElementSibling;
        const {top, bottom} = toggle.getBoundingClientRect();
        const header = document.querySelector(".report-header-bar") ?? document.querySelector(".ea-header");
        const footer = document.querySelector(".activity-footer");
        const headerBottom = header?.getBoundingClientRect().bottom ?? 0;
        const above = Math.max(0, top - headerBottom - 12);
        const below = (footer?.getBoundingClientRect().top ?? window.innerHeight) - bottom - 12;
        options.style.setProperty("--ea-column-menu-bottom", `${bottom}px`);
        options.style.setProperty("--ea-column-menu-room-above", `${above}px`);
        options.toggleAttribute("data-open-above", below < options.scrollHeight && above > below);
    }

    function fitOpenOptions(event) {
        if (event.target instanceof Element && event.target.closest(".ea-column-options")) return;
        for (const toggle of document.querySelectorAll(expandedToggle)) fitOptions(toggle);
    }
    window.addEventListener("resize", fitOpenOptions);
    document.addEventListener("scroll", fitOpenOptions, {capture: true, passive: true});

    document.addEventListener("click", event => {
        for (const button of document.querySelectorAll(expandedToggle)) {
            if (!button.parentElement.contains(event.target)) button.setAttribute("aria-expanded", "false");
        }
    });
    document.addEventListener("keydown", event => {
        if (event.key !== "Escape" || event.defaultPrevented) return;
        const button = document.querySelector(expandedToggle);
        if (!button) return;
        event.preventDefault();
        button.setAttribute("aria-expanded", "false");
        button.focus();
    });

    window.eaTableColumns = (layout, key, columns, gridInset) => {
        const storageKey = `ea-table-columns:${key}`;
        const grid = gridInset !== null;
        const scope = `#${CSS.escape(layout.id)}`;
        const menu = layout.querySelector(".ea-column-menu");
        const toggle = menu.querySelector(".ea-column-toggle");
        const checks = [...menu.querySelectorAll("input")];
        const style = layout.querySelector("style");
        const status = layout.querySelector(".ea-column-status");
        const hidden = new Set();
        const widths = new Map();

        function reportError(message, error) {
            status.textContent = message;
            console.warn(message, error);
        }

        try {
            const saved = JSON.parse(localStorage.getItem(storageKey) ?? "{}");
            for (const col of columns.filter(col => col.label)) {
                if (Array.isArray(saved.hidden) && saved.hidden.includes(col.key)) hidden.add(col.key);
                if (Number.isFinite(saved.widths?.[col.key])) {
                    widths.set(col.key, clamp(saved.widths[col.key], col));
                }
            }
            if (hidden.size === checks.length) hidden.clear();
        } catch (error) {
            reportError("Could not load saved columns.", error);
        }

        function save() {
            try {
                localStorage.setItem(storageKey, JSON.stringify({
                    hidden: [...hidden], widths: Object.fromEntries(widths),
                }));
                status.textContent = "";
            } catch (error) {
                reportError("Could not save columns for next time.", error);
            }
        }

        function apply() {
            const visible = columns.filter(col => !hidden.has(col.key));
            const fixed = !grid && visible.some(col => widths.has(col.key));
            const rules = [];
            columns.forEach((col, index) => {
                const cells = grid
                    ? `${scope} [data-ea-column="${CSS.escape(col.key)}"]`
                    : `${scope} table > :is(thead, tbody) > tr > :nth-child(${index + 1}):not([colspan])`;
                if (hidden.has(col.key)) rules.push(`${cells} { display: none !important; }`);
                if (fixed && (!col.label || widths.has(col.key))) {
                    rules.push(`${scope} table > thead > tr > :nth-child(${index + 1}) `
                        + `{ width: ${widths.get(col.key) ?? col.width}px; }`);
                }
            });
            if (grid) {
                const min = visible.reduce((sum, col) => sum + (widths.get(col.key) ?? col.width), gridInset);
                const tracks = visible.map(col => widths.has(col.key) ? `${widths.get(col.key)}px` : col.track);
                rules.push(`${scope} { --ea-column-tracks: ${tracks.join(" ")}; --ea-column-min-width: ${min}px; }`);
            } else if (fixed) {
                const min = visible.reduce((sum, col) => sum + (widths.get(col.key) ?? col.width), 0);
                const flexible = visible.some(col => col.label && !widths.has(col.key));
                const width = flexible ? `max(100%, ${min}px)` : `${min}px`;
                rules.push(`${scope} table { table-layout: fixed; width: ${width}; }`);
            }
            layout.toggleAttribute("data-ea-column-fixed", fixed);
            style.textContent = rules.join("\\n");
            for (const check of checks) {
                check.checked = !hidden.has(check.value);
                check.disabled = check.checked && hidden.size === checks.length - 1;
            }
        }

        function addGrip(cell, col) {
            const grip = document.createElement("span");
            grip.className = "ea-column-grip";
            grip.tabIndex = 0;
            grip.setAttribute("role", "separator");
            grip.setAttribute("aria-orientation", "vertical");
            grip.setAttribute("aria-label", `Resize ${col.label} column`);
            grip.setAttribute("aria-valuemin", minWidth(col));
            grip.setAttribute("aria-valuemax", maxWidth);
            const actualWidth = () => Math.round(cell.getBoundingClientRect().width) || col.width;
            const announceWidth = () => grip.setAttribute("aria-valuenow", clamp(actualWidth(), col));
            const resize = width => {
                widths.set(col.key, clamp(width, col));
                apply();
                announceWidth();
            };
            let drag;
            grip.addEventListener("focus", announceWidth);
            grip.addEventListener("click", event => event.stopPropagation());
            grip.addEventListener("pointerdown", event => {
                if (!event.isPrimary || event.button !== 0) return;
                event.preventDefault();
                grip.focus({preventScroll: true});
                grip.setPointerCapture(event.pointerId);
                drag = {x: event.clientX, width: actualWidth(), changed: false};
            });
            grip.addEventListener("pointermove", event => {
                if (!drag || !grip.hasPointerCapture(event.pointerId)) return;
                if (event.clientX === drag.x && !drag.changed) return;
                drag.changed = true;
                resize(drag.width + event.clientX - drag.x);
            });
            grip.addEventListener("lostpointercapture", () => {
                if (drag?.changed) save();
                drag = undefined;
            });
            grip.addEventListener("keydown", event => {
                const next = {
                    ArrowLeft: actualWidth() - 16, ArrowRight: actualWidth() + 16,
                    Home: minWidth(col), End: maxWidth,
                };
                if (!Object.hasOwn(next, event.key)) return;
                event.preventDefault();
                event.stopPropagation();
                resize(next[event.key]);
                save();
            });
            cell.append(grip);
            announceWidth();
        }

        function mountGrips() {
            const header = layout.querySelector(grid ? ".ea-column-head" : "table > thead > tr");
            if (!header) return;
            columns.forEach((col, index) => {
                if (!col.label) return;
                const cell = grid ? header.querySelector(`[data-ea-column="${CSS.escape(col.key)}"]`)
                    : header.children[index];
                if (cell && !cell.querySelector(".ea-column-grip")) addGrip(cell, col);
            });
        }

        menu.addEventListener("change", event => {
            const check = event.target;
            if (check.checked) hidden.delete(check.value);
            else if (hidden.size < checks.length - 1) hidden.add(check.value);
            apply();
            save();
        });
        menu.querySelector(".ea-column-options button").addEventListener("click", () => {
            hidden.clear();
            widths.clear();
            apply();
            save();
        });
        const isOpen = () => toggle.getAttribute("aria-expanded") === "true";
        const setOpen = open => {
            toggle.setAttribute("aria-expanded", String(open));
            if (open) fitOptions(toggle);
        };
        toggle.addEventListener("click", () => setOpen(!isOpen()));
        menu.addEventListener("focusout", event => {
            if (event.relatedTarget && !menu.contains(event.relatedTarget)) setOpen(false);
        });
        apply();
        mountGrips();
        toggle.disabled = false;
        // Sorting, filtering and data refreshes can replace the header without remounting the layout.
        new MutationObserver(mountGrips).observe(layout, {childList: true, subtree: true});
    };
})();
</script>
"""
