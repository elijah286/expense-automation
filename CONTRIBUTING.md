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

## Usage collector

The website has no public stats display or read API. To test the write endpoint
with a temporary database, install [the download service dependencies](download/requirements.txt)
and run `python -m unittest discover -s download/tests`.

Collection is disabled unless explicitly configured. Run the collector behind
HTTPS ingress verified not to retain source IPs, request bodies, or per-request
metadata. Do not point the desktop app at the public Railway website, including
any custom domain on that service: [Railway's edge logs source IPs](https://docs.railway.com/observability/railql/data-sources).
The collector rejects writes when Railway public networking is configured.
Keep application access logs, request tracing, and log forwarding off for the
collector. Ordinary network hops can still see source IPs in transit.

Set `IMPACT_STORAGE_DIR` to an existing, absolute directory on persistent
storage for the collector. For a private Railway deployment, use a mounted
volume and a separately verified no-logging ingress. The collector updates one
row in `impact.sqlite3` (`impact_totals`: installations, reports started,
estimated minutes). Read it privately for future display; the unauthenticated
counts are estimates and should not be treated as an audited user count.

Only after verifying the ingress, set `EXPENSE_AUTOMATOR_IMPACT_URL` in the
desktop app's environment or [.env file](.env.example) to the approved HTTPS
URL ending in `/api/impact/v1`. Users must still opt in from Settings.
