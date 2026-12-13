# Receipt regression cases

Each JSON file in this directory is a small, independent report. Use fictional text and card lines only. The repository and workflow logs are public. Never upload originals, OCR dumps, account or card identifiers, booking codes, exported reports or screenshots.

## Add a regression

1. Reproduce the failure privately and identify the evidence a person would use to decide the match. Replace the seller, amounts, locations, dates, references and products. Keep the relationships that trigger the bug.
2. Start with [stationery.json](stationery.json) or [split.json](split.json). Give the new file a name describing the behavior. Each receipt has printed text and separate expected seller, purchase date, currency and total. Use `copies` for more than one export of a purchase. Use `payments` only for separately settled charges.
3. Label each card line from the printed evidence. Set `expect` to a receipt key or to `null` for no link. For component payments also set `payment` to the settlement key. Add `type` and a short, stable `description` fragment where relevant. Include a plausible wrong candidate or another charge that should remain unlinked.
4. Demonstrate a failure on the old code and a pass with the fix. Add a different seller or layout if a rule could depend on one example. Use a focused Python test for image orientation, incomplete documents, ambiguity, review behavior or other cases that need more than a text PDF. One small batch per distinct failure mode is usually enough.
5. Review labels independently. Never regenerate expected answers from current matcher output. Existing JSON cases are append-only in CI. If a label is provably wrong, document the evidence and have a maintainer review a narrowly scoped correction to the baseline protection and test together.

## Run the checks

From the project root on macOS or Windows with Python 3.13 and a virtual environment, run

```sh
python -m pip install -r requirements.txt
python packaging/prepare_receipt_ocr.py
python tests/run_receipt_ci.py
```

Setup downloads verified OCR assets. Regression tests use temporary reports and no provider credentials. The runner discovers receipt, matching, payment, date, classification and Qwen modules by filename. Skipped tests fail the check. To run only the labeled PDF batches use `python -m unittest discover -s tests -p test_receipt_corpus.py`.

The replay checks every PDF copy, including seller, date, amount, currency and payment components. It checks each expected link and rejection, compares saved matches with the displayed report, checks for duplicate payments and repeats in reverse order. Counts are per purchase and transaction. Extra exports do not add expected matches. Report handoff and manual decisions have separate service tests.

The release workflow repeats these checks on the release commit before building. Both native model checks must match a generated receipt without also linking an item price. The macOS job also runs the multi-image benchmark before either installer is published. It checks the same evidence with and without scanning, including a review candidate that should appear in the report without automatic approval. No paid API or user documents are required. With local Qwen already installed, run

```sh
python tests/qwen_regression.py --model-dir /path/to/app-data --benchmark
```

A single wrong or missed payment, missing negative case, lost field, or reused charge fails the affected check. Investigate the first failing case and its near miss. Do not lower a threshold or remove a difficult case to restore a green build.

## Check private originals locally

To check a new real-world batch before minimizing it, work outside the checkout on a trusted device. Keep the original files and a manually labeled JSON manifest there. Use the same `receipts` and `lines` shape as the examples, with these differences.

- Replace `text` and `copies` with a `files` list of local paths relative to the manifest. Group duplicate exports under one document. Set the same `purchase` key on different documents for the same purchase and list the acceptable document keys in the line's `expect` array.
- Label the exact seller, date, currency, total and any settled component amounts independently. For each transaction use the original merchant, amount, date and currency. Use `null` only when no receipt in this batch belongs to that line.
- Run `python tests/replay_private_receipts.py /path/to/manifest.json --model-dir /path/to/app-data`. This local test checks evidence and resolved payment links. It does not check descriptions or types. The test requires an installed local model, operates in a temporary app directory, and refuses CI or input files inside this checkout. Keep its results private and do not submit a real report.

The local replay does not run in GitHub Actions. Convert each distinct failure into a fictional public test so it stays covered after private files expire.
