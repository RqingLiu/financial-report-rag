# Results

[Supervisor B](public/supervisor-direct-17.json) · [Decision, scoring rules and remaining gaps](../docs/evaluation.md)

[Public evidence](public/README.md) includes sanitized scores, experiment settings and validation receipts. Check them with `python scripts/verify_public_evidence.py`.

The ignored `current/` directory holds the earliest baseline, 41-question playback traces, compact conversational results and recent Supervisor reviews. Its local README lists the retained files. Obsolete private jobs and caches were removed. Some historical comparisons can only be reviewed through their summaries.

`test_release.json` records frozen dataset provenance. The compound dataset validator checks its hash.

Use `python -m finrag.evaluation --help` for current runs and scoring.
