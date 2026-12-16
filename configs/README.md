# Configuration

- `serving.json` supplies the standalone Research and ingestion profile for `finrag_live_ready`.
- `conversation-memory-evaluation.json` supplies the frozen retrieval and memory settings for the live B launcher and evaluation runs. The launcher selects the provider and orchestration mode separately.
- `indexes.json`: only the selected `structure_512_table_context` recipe; removing unused recipes does not change existing vectors.
- `companies.json`: original issuer metadata used by download / manifest publication.
- `generalization_companies.json`: Alphabet/Amazon metadata used by the new-issuer helper.
- `serving_company_aliases.json`: trusted alias-registration input.
- `best.json`: frozen historical selection bytes referenced by the reviewed 20-question validator. It is a provenance hash anchor, not the service configuration.

Retired candidate profiles, synthetic benchmarks and old sweep configuration were deleted. Commands and side effects are listed in the main README.
