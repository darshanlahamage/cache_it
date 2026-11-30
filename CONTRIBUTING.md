# Contributing

Thanks for your interest. This project is in alpha, so the most valuable contributions right now are about **evidence and method**: real-world data, scenarios and method review.

## Most wanted

1. **Support matrix data.** Corrections, new surfaces, and probe results. Every claim needs a source URL and a date. See [support-matrix/README.md](support-matrix/README.md).
2. **Scenarios.** If you've seen a cache break in production, describe the sequence of events that caused it as a [cachebench scenario](cachebench/scenarios/), with the `category` (source of misses) it belongs to. Scenarios that reproduce real failures are worth more than synthetic ones.
3. **Method review.** Read [cachebench/METHOD.md](cachebench/METHOD.md) and open an issue if a formula, threshold or pass/fail rule seems wrong or gameable.
4. **Design guide corrections.** Provider behaviour changes often. If something in the [design guide](docs/design-guide.md) is out of date, open an issue or PR with the source.

## Ground rules

- **Cite sources.** Provider behaviour claims need a link: documentation, a changelog, an issue, or a probe run.
- **Remove secrets.** Never include API keys, account IDs, or customer data in logs, issues or PRs.
- **Keep it plain.** Write for an engineer who is new to the topic. Explain terms the first time you use them, and prefer short sentences.
- **No vendor favouritism.** Describe each provider's behaviour accurately, including its limits.

## Development setup

```bash
pip install -e "./stableprefix[test]" -e "./cachebench[test]" jsonschema
pytest -q stableprefix/tests cachebench/tests tests
```

`cachebench` must never import `stableprefix`. A few modules (hashing, sections, usage normalization, matrix lookup, miss attribution) and `support-matrix/matrix.json` are therefore copied into both packages. Edit them in `stableprefix/src/stableprefix/` or `support-matrix/`, then run `python scripts/sync_shared.py`. CI fails if the copies are out of sync.

## Process

1. Open an issue first for anything larger than a small fix, so we can agree on direction.
2. Keep pull requests focused on one change.
3. Diagrams are PNG images built from code. To change one, edit `docs/diagrams/build.py` and run `python docs/diagrams/build.py` (needs `rsvg-convert` and the Inter font). Commit both the `svg/` and `png/` output.
