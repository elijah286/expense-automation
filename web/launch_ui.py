"""Self-contained launch styling shared by the native window and web UI."""

from html import escape

# NiceGUI reads sessionStorage during bootstrap, before it can show an error.
# A managed browser can deny storage even on loopback. Keep tab state and
# preferences in this document only when the real store is inaccessible.
BROWSER_STORAGE = """<script>
for (const name of ["localStorage", "sessionStorage"]) {
    try {
        const storage = window[name];
        storage.setItem("ea-storage-test", "1");
        storage.removeItem("ea-storage-test");
    } catch {
        const values = new Map();
        Object.defineProperty(window, name, {configurable: true, value: {
            getItem: key => values.get(key) ?? null,
            setItem: (key, value) => values.set(key, String(value)),
            removeItem: key => values.delete(key),
        }});
    }
}
</script>"""


def view_loading(active: str) -> str:
    # Run independently of NiceGUI and DOMContentLoaded. Either can be blocked
    # by an interrupted request for a local script during an app restart.
    return f"""<div class="ea-view-loading" role="status">
    <span>Opening {escape(active)}...</span>
    <button hidden type="button" onclick="location.reload()">Reload</button>
</div>""" + """
<script>
(() => {
    const banner = document.currentScript.previousElementSibling;
    setTimeout(() => {
        if (document.documentElement.classList.contains("ea-view-ready")) return;
        // Never automatically discard a mounted form. History state survives
        // reloads, including when sessionStorage is unavailable.
        if (!document.querySelector(".ea-header") && !history.state?.eaRetried) {
            history.replaceState({...history.state, eaRetried: true}, "");
            location.reload();
            return;
        }
        banner.querySelector("span").textContent =
            "This page couldn’t finish loading. Reload it or reopen Expense Automator.";
        banner.querySelector("button").hidden = false;
        banner.setAttribute("role", "alert");
    }, 10000);
})();
</script>"""


LAUNCH_STYLE = """<style>
.ea-launch {
    color-scheme: light dark;
    --launch-background: #f1f5f9;
    --launch-glow: #dbeafe;
    --launch-surface: #fff;
    --launch-border: #cbd5e1;
    --launch-text: #0f172a;
    --launch-muted: #475569;
    --launch-track: #e2e8f0;
    --launch-accent: #2563eb;
    position: fixed;
    inset: 0;
    display: grid;
    overflow: auto;
    box-sizing: border-box;
    padding: clamp(1rem, 5vw, 3rem);
    background: radial-gradient(ellipse at 50% 15%, var(--launch-glow), transparent 65%),
        var(--launch-background);
    color: var(--launch-text);
    font: 1rem/1.5 system-ui, -apple-system, sans-serif;
}
@media (prefers-color-scheme: dark) {
    .ea-launch {
        --launch-background: #0a1628;
        --launch-glow: #172f50;
        --launch-surface: #142136;
        --launch-border: #334963;
        --launch-text: #f1f5f9;
        --launch-muted: #afc1d5;
        --launch-track: #293d58;
        --launch-accent: #7cb1ff;
    }
}
.ea-launch-card {
    box-sizing: border-box;
    width: min(100%, 28rem);
    margin: auto;
    padding: clamp(1.25rem, 5vw, 2rem);
    background: var(--launch-surface);
    border: 1px solid var(--launch-border);
    border-radius: 1.25rem;
    box-shadow: 0 1rem 3.5rem rgb(15 23 42 / 12%);
}
.ea-launch-brand { display: flex; align-items: center; gap: 1rem; }
.ea-launch-mark {
    flex: none;
    width: 2.75rem;
    height: 2.75rem;
    padding: .5rem;
    box-sizing: border-box;
    color: #fff;
    background: linear-gradient(145deg, #2563eb, #1e40af);
    border-radius: .8rem;
}
.ea-launch-brand h1 {
    margin: 0;
    font-size: clamp(1.125rem, 4vw, 1.5rem);
    font-weight: 650;
    line-height: 1.2;
    letter-spacing: -.025em;
}
.ea-launch-caption { color: var(--launch-muted); font-size: .875rem; }
.ea-launch-flow { margin-top: 1.75rem; }
.ea-launch-row { display: flex; justify-content: space-between; align-items: baseline; gap: .75rem; }
.ea-launch-status { margin: 0; font-weight: 600; }
.ea-launch-detail { margin: .5rem 0 0; color: var(--launch-muted); font-size: .875rem; }
.ea-launch-progress {
    display: block;
    width: 100%;
    height: .5rem;
    margin-top: .75rem;
    appearance: none;
    border: 0;
    border-radius: 1rem;
    overflow: hidden;
    background: var(--launch-track);
}
.ea-launch-progress::-webkit-progress-bar { background: transparent; }
.ea-launch-progress::-webkit-progress-value { background: var(--launch-accent); }
.ea-launch-progress::-moz-progress-bar { background: var(--launch-accent); }
.ea-launch-progress:indeterminate {
    background: linear-gradient(90deg, transparent, var(--launch-accent), transparent)
        left / 35% 100% no-repeat var(--launch-track);
    animation: ea-launch-sweep 1.5s ease-in-out infinite alternate;
}
.ea-launch-progress:indeterminate::-moz-progress-bar { background: transparent; }
@keyframes ea-launch-sweep { to { background-position: right; } }
@media (prefers-reduced-motion: reduce) {
    .ea-launch-progress:indeterminate { animation: none; background-position: center; }
}
@media (forced-colors: active) {
    .ea-launch-progress { appearance: auto; }
}
</style>"""

KEYCHAIN_STYLE = """<style>
.ea-keychain-action {
    --keychain-accent: #1d4ed8;
    min-height: 2.5rem;
    padding: .5rem .875rem;
    border-radius: .5rem;
    font-size: .875rem;
    font-weight: 600;
    cursor: pointer;
}
.ea-keychain-continue { background: var(--keychain-accent); color: #fff; }
.ea-keychain-action:hover { box-shadow: inset 0 0 0 2rem rgb(127 127 127 / 12%); }
.ea-keychain-action:focus-visible {
    outline: 2px solid var(--keychain-accent);
    outline-offset: 3px;
}
body.body--dark .ea-keychain-action { --keychain-accent: #93c5fd; }
body.body--dark .ea-keychain-continue { color: #0f172a; }
@media (forced-colors: active) {
    .ea-keychain-action:focus-visible { outline-color: Highlight; }
}
</style>"""

LAUNCH_BRAND = """<div class="ea-launch-brand">
  <svg class="ea-launch-mark" viewBox="0 0 24 24" fill="none" stroke="currentColor"
       stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M5 3l2.3 1.5L9.7 3 12 4.5 14.3 3l2.4 1.5L19 3v18l-2.3-1.5-2.4 1.5-2.3-1.5L9.7 21l-2.4-1.5L5 21z"/>
    <path d="M9 8.5h6M9 12h6M9 15.5h3"/>
  </svg>
  <div><h1>Expense Automator</h1><div class="ea-launch-caption">Expense reporting workspace</div></div>
</div>"""


def native_launch_page(message: str, detail: str, *, failed: bool = False) -> str:
    role = "alert" if failed else "status"
    progress = "" if failed else (
        '<progress class="ea-launch-progress" max="100" aria-label="Startup progress"></progress>'
    )
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="light dark">
  <title>Expense Automator</title>
  {LAUNCH_STYLE}
</head>
<body>
  <main class="ea-launch">
    <section class="ea-launch-card">
      {LAUNCH_BRAND}
      <div class="ea-launch-flow">
        <p class="ea-launch-status" role="{role}">{escape(message)}</p>
        {progress}
        <p class="ea-launch-detail">{escape(detail)}</p>
      </div>
    </section>
  </main>
</body>
</html>
"""
