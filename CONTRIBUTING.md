# Contributing to Expense Automator

Thanks for helping improve Expense Automator. Feedback, documentation fixes, and small code changes are all welcome. You do not need an Oracle account to contribute.

## Tell us what would help

- [Share an idea](https://github.com/elijah286/expense-automation/discussions/new?category=ideas). Tell us what you were trying to do and what would make it easier.
- [Ask a question](https://github.com/elijah286/expense-automation/discussions/new?category=q-a). Setup, privacy, and cost questions are welcome. The [README](README.md#how-it-works--what-it-does-with-your-data) explains how the app handles data and what an AI scan may cost.
- [Report a bug](https://github.com/elijah286/expense-automation/issues/new/choose). Include your app version, operating system, what you expected, and steps to reproduce it. Check [existing issues](https://github.com/elijah286/expense-automation/issues) first.

**GitHub posts and pull requests are public.** Use fictional examples. Before sharing screenshots, logs, or test data, remove real receipts, expense details, internal Oracle URLs, credentials, API keys, and personal or company information.

For receipt bugs, keep examples in regression tests. Base production decisions on
the printed evidence, transaction details and configured expense types. Repeat
the example with a different seller, layout or product, and include a similar
case that should stay unlinked. Describe the behavior and its limits in release
notes.

For changes to scanning, classification, matching or report handoff, follow the
[receipt regression guide](tests/receipts/README.md). Include a small fictional
reproduction and a near miss for each new failure mode. In the pull request,
name the case and explain what failed before the fix. If existing coverage is
sufficient, identify the relevant test.

## Work on the code or docs

In the app, open **About > Want to contribute code?** and choose **Copy IDE prompt** to get setup help from your IDE's coding assistant. To do it yourself:

1. [Fork the repository](https://github.com/elijah286/expense-automation/fork) to your GitHub account. Clone your fork and create a feature branch from the latest upstream `main`. Replace `YOUR-GITHUB-USER` with your username and choose a branch name that describes your change.

   ```sh
   git clone https://github.com/YOUR-GITHUB-USER/expense-automation.git
   cd expense-automation
   git remote add upstream https://github.com/elijah286/expense-automation.git
   git fetch upstream
   git switch --no-track -c fix/describe-your-change upstream/main
   ```

2. Follow the [Quick Start](README.md#quick-start--get-the-app-running-in-5-minutes) to install dependencies and run the app from source. Make a focused change, then run the relevant tests with fictional data. For example, `python -m unittest discover -s tests -p test_receipt_ai.py` runs the receipt AI unit tests without a live API key.
3. Review the diff, commit your change, and push the branch to your fork (`git push -u origin fix/describe-your-change`). Open a pull request from that branch into `elijah286/expense-automation:main`. Describe what changed, why it helps, and how you tested it. Link a related issue or discussion if there is one.

## Write upgrade notes

When bumping `VERSION`, update [the upgrade notes](.github/release-notes.md) in the same commit. The release workflow publishes these notes, not the commit message.

- Start with `# v<version>` matching `VERSION`, followed by 1 to 5 single-line `- ` bullets. Limit each bullet's text to 140 characters, not counting `- `.
- Put any required upgrade action first. Use plain language and group related user-visible changes.
- Leave out internal changes, build and test details, and commit trailers. Example: `- Find receipts with the searchable picker in Matching.`

From the repository root, run `python3 .github/scripts/validate_release_notes.py` to check the format and print the exact release body.

## Usage collector and landing-page totals

To test the collector and landing page using temporary storage, install
[the download service dependencies](download/requirements.txt) and run
`python -m unittest discover -s download/tests`.

The existing landing site needs just one additional service: a trusted HTTPS
collector with persistent disk storage for its SQLite file. No database
server, GitHub token, or website migration is needed.

### Run the collector on one host

1. Use a host you control with Docker Compose and persistent storage. Point a
   dedicated DNS hostname directly at it and allow inbound TCP ports 80 and
   443 for Caddy's automatic TLS. The public Railway website, including its
   custom domains, must never receive desktop usage requests:
   [Railway's edge logs source IPs](https://docs.railway.com/observability/railql/data-sources).
2. Create `/etc/expense-impact.env` outside the checkout with mode `0600`.
   Set `IMPACT_COLLECTOR_HOST` to the hostname (no scheme or path),
   `IMPACT_SUMMARY_TOKEN` to a new value from `openssl rand -hex 32`, and
   `IMPACT_PRIVATE_INGRESS_VERIFIED=0`. From the repository root, run:

   ```sh
   docker compose --env-file /etc/expense-impact.env -f download/collector/compose.yml up -d --build
   ```

3. Verify that HTTPS reaches the proxy (a GET to `/` returns 404) and that the
   host and any intermediaries do not retain source IPs, request bodies, or
   per-request metadata. The [Compose setup](download/collector/compose.yml)
   publishes only Caddy's ports, discards proxy logs, strips client headers
   and queries, and mounts a named SQLite volume. Leave access logs, flow logs,
   request tracing, and log forwarding off; network hops can still see IPs in
   transit. Only after verifying this, set `IMPACT_PRIVATE_INGRESS_VERIFIED=1`
   and rerun the same Compose command. Keep the volumes when updating.

### Connect the site and the desktop app

1. Deploy the site update to the existing public web service. Set the same
   `IMPACT_SUMMARY_TOKEN` there and set `IMPACT_SUMMARY_URL` to
   `https://<collector-host>/internal/impact/v1/summary`. This authenticated
   request runs server-to-server; neither the token nor the URL goes to the
   visitor's browser.
2. Pilot on v1.17.4 or newer. Set `EXPENSE_AUTOMATOR_IMPACT_URL` to
   `https://<collector-host>/api/impact/v1` in the desktop app's environment
   or `.env` (`~/.expense-automator/.env` for installed apps), then restart.
   Users still must opt in under **Settings > Usage reporting** before they
   start a report.

The collector stores cumulative counts and a publication snapshot in
`impact.sqlite3`, with no per-installation or per-report records. The website
shows no numbers until at least 10 installations have reported. It publishes
another snapshot only after at least 10 more reports start, rounds installation
counts down to tens and time down to whole hours, and caches the result for at
most five minutes. These figures are estimates from opt-in installations,
not an audited user count, and anonymous writes are unauthenticated. If the
summary is unavailable or unconfigured, the downloads still work and the
impact section stays hidden.
