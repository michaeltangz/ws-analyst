# ws-analyst agent handbook

This repository is the Warehouse Stationery competitive-intelligence pipeline.
The stable production target is currently **Warehouse Stationery vs OfficeMax**.
Whitcoulls and Paper Plus expansion work must happen in their own feature
worktrees/branches, not in the stable OfficeMax master used by OpenClaw.

## Non-negotiable operating rules

1. **Approval before code:** do not implement product/code changes until the
   user has approved the proposed approach. Investigation, read-only analysis,
   tests against fixtures, and clearly requested documentation are allowed.
2. **Saved data and fixtures only by default:** do not fetch retailer pages,
   product images, search results, or other live data unless the user has
   explicitly approved that live run.
3. **No fresh live run without explicit approval:** do not use `--mode fresh`,
   `--mode scheduled`, `--fresh-search`, or any equivalent fresh-fetching path
   unless the user explicitly approves it for that run.
4. **Robots and identity compliance:** read and obey the current robots.txt,
   use the configured honest user agent, keep polite per-host pacing, respect
   crawl delays and rate-limit responses, and save dated robots snapshots.
5. **No bot-protection evasion:** never rotate identities/proxies, solve or
   bypass CAPTCHAs, conceal automation, or otherwise evade bot protection. The
   Chromium `--no-sandbox` wrapper is only a local Linux/AppArmor compatibility
   workaround for the confined analyst account, not a retailer-evasion mechanism.
6. **Prices:** customer-facing prices are reported as `$X.XX inc GST` unless a
   unit price explicitly carries a unit such as `$0.06/m`. Multi-buy mechanics
   are mechanics text, never was/now shelf prices.
7. **Reviewer/validators must pass:** `weekly_brief.md` is the canonical
   Reviewer-checked source. Do not treat derived HTML/CSV as authoritative if
   deterministic validators or the Reviewer fail.
8. **No secrets in git:** `.env`, API keys, tokens, credentials, and local data
   artifacts must not be committed.
9. **Main stability:** the master checkout at `/home/analyst/ws-analyst` is the
   OpenClaw production path. Do not use it for Whitcoulls/Paper Plus experiments.

## Architecture overview

Pipeline stages for a scheduled run:

1. **Scout / collection**
   - Discovers enabled retailer pages, captures allowed pages and screenshots,
     records homepage/campaign placements, and writes raw saved artifacts.
   - Robots policy is checked before fetching; dated robots snapshots are saved.
2. **Extractor / enrichment**
   - Extracts promotion cards, ribbons, quantity-break mechanics, freebie offer
     text and promotion dates from saved HTML/screenshots.
   - Enriches product rows from product-page JSON-LD already collected through
     the normal pipeline.
3. **WS candidate search / hydration**
   - Uses Tavily/search-derived evidence, cached sitemap data, manual CSV rows,
     and controlled Warehouse Stationery product-page hydration where permitted.
   - Product-page hydration is politely paced and handles 429/`Retry-After`.
4. **Matcher**
   - Ranks deterministic candidates, applies product-type and ontology guards,
     consults persistent human review memory first, then optionally uses the LLM
     judge for reviewable candidates.
   - Writes per-run `product_matches`; persistent decisions live separately in
     `match_reviews`.
5. **Analysis**
   - Builds deterministic facts: promotions, homepage/campaign capture, accepted
     comparisons, unit-price gaps, confirmed/possible range gaps, and rows needing
     checking.
6. **Writer / deterministic renderer / Reviewer**
   - The Writer owns only constrained prose. Deterministic rendering owns tables
     and numbers. Validators check format/content before the Reviewer evaluates
     evidencefaithfulness.
7. **Report outputs**
   - Canonical: `data/reports/run_{id}/weekly_brief.md`.
   - Derived: `weekly_brief_full.html` and `report_products.csv` are written only
     after the canonical Markdown validates.
   - Compared pairs render as self-contained link-preview cards. Product images
     are SKU-cached local compressed copies or placeholders; never hotlinks.

## Module map

| Path | Responsibility |
|---|---|
| `src/ws_analyst/orchestrator.py` | Run modes, scheduled/fresh orchestration, Writer/Reviewer retries, run result metadata |
| `src/ws_analyst/fresh_pipeline.py` | Fresh collection-to-matching pipeline glue used by scheduled mode |
| `src/ws_analyst/discovery.py` | Browser-assisted retailer discovery within robots/politeness limits |
| `src/ws_analyst/collector.py` | Polite page collection, HTML/screenshot artifacts, robots snapshots |
| `src/ws_analyst/campaigns.py` | Homepage/campaign target selection, campaign capture, card extraction annotations |
| `src/ws_analyst/placement.py` | Homepage and promotions-page placement extraction/artifacts |
| `src/ws_analyst/extraction.py` | Promotion extraction, ribbon/label normalization, quantity-break and freebie parsing |
| `src/ws_analyst/enrichment.py` | Product JSON-LD extraction and product upserts |
| `src/ws_analyst/search_ws.py` | WS search query construction, Tavily cache/search parsing, sitemap-derived candidates |
| `src/ws_analyst/ws_candidates.py` | Manual WS CSV import and candidate selection |
| `src/ws_analyst/ws_product_pages.py` | Polite WS product-page hydration and rate-limit handling |
| `src/ws_analyst/matching.py` | Deterministic matching, match persistence, review-memory integration, ontology guards |
| `src/ws_analyst/llm_judge.py` | Structured LLM candidate judgments |
| `src/ws_analyst/review_memory.py` | Persistent accepted/rejected human match decisions, including MT14 seed |
| `src/ws_analyst/ontology.py` | Versioned product ontology, deterministic attributes, category-specific compatibility rules |
| `src/ws_analyst/product_images.py` | JSON-LD image extraction, robots-aware SKU image cache, compression, pair lookup |
| `src/ws_analyst/analysis.py` | Deterministic analysis facts, canonical Markdown rendering, validators, Writer/Reviewer flow |
| `src/ws_analyst/full_report.py` | Self-contained full HTML report, link-preview pair cards, CSV export |
| `src/ws_analyst/report_common.py` | Shared report/table helpers |
| `src/ws_analyst/db.py` | SQLite schema and persistence helpers |
| `src/ws_analyst/politeness.py` | Honest UA, robots parsing/snapshots, rate limiting, challenge detection |
| `src/ws_analyst/config.py` | Repo/data/database paths, YAML config and `.env` loading |
| `src/ws_analyst/agent_runtime.py` | Structured agent invocation, artifacts, token/cost accounting |
| `src/ws_analyst/agent_contracts.py` | Pydantic contracts for pipeline/run results |
| `src/ws_analyst/product_types.py` | Core product-type normalization |
| `src/ws_analyst/brands.py` | Brand/house-brand helpers |
| `src/ws_analyst/evaluation.py` | Matcher evaluation helpers |
| `src/ws_analyst/policy.py` | Small policy constants/helpers |

## Configuration, data and database locations

- Repo root: `/home/analyst/ws-analyst`
- Python environment: `/home/analyst/ws-analyst/.venv`
- Config: `config/sites.yaml`
- Secrets: `.env` (**ignored; never commit or print**)
- SQLite DB: `data/ws_analyst.sqlite` (about 4.4 MB at the v1 OfficeMax stable point)
- Canonical reports: `data/reports/run_{id}/`
- Raw saved run artifacts: `data/run_{id}/`
- Robots snapshots: `data/robots_snapshots/{retailer}/`
- Product image cache: `data/image_cache/{retailer}/`
- Tavily cache: `data/tavily/`
- WS product-page cache/artifacts: `data/wsl_product_pages/`
- Agent artifacts: `data/agent_runs/`
- Manual labels/fixtures allowed in git: `data/manual/`

Important tables include `runs`, `retailers`, `pages_visited`, `products`,
`promotions`, `campaign_pages`, `campaign_product_links`, `search_queries`,
`product_matches`, `match_reviews`, `ontology_versions`, `ontology_categories`,
`ontology_attributes`, `product_category_assignments`, `product_images`,
`analysis_results`, `reports`, `llm_calls`, and `agent_steps`.

## How to run tests

From the repo root:

```bash
cd /home/analyst/ws-analyst
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests
```

At the v1 OfficeMax stable point this was **133 tests passing**.

Useful focused examples:

```bash
PYTHONPATH=src .venv/bin/python -m unittest tests.test_full_report -v
PYTHONPATH=src .venv/bin/python -m unittest tests.test_product_images tests.test_review_memory -v
PYTHONPATH=src .venv/bin/python -m unittest tests.test_ontology -v
```

Caveat: some report integration tests intentionally read the local saved run-46
SQLite data/artifacts, so they are not fully self-contained on a clean clone.

## Offline replay/regeneration commands

These use saved local data. They do not fetch retailer pages or Tavily results.
The orchestrator replay can still make Writer/Reviewer LLM calls; use it only
when those LLM calls are acceptable.

```bash
# Deterministic run-18 Writer/Reviewer replay using saved match judgments.
PYTHONPATH=src .venv/bin/python -m ws_analyst.orchestrator --mode dev --run-id 18

# Offline regeneration of the run-46 full HTML report and stable CSV.
PYTHONPATH=src .venv/bin/python scripts/render_weekly_brief_full.py 46

# Offline matcher replay using cached WS sitemap data; choose a pass number.
PYTHONPATH=src .venv/bin/python scripts/offline_matcher_replay.py --pass-number 1
```

## Weekly job and OpenClaw schedule

The live OpenClaw cron job is currently enabled:

- **Job id:** `6762ea72-cd5e-4668-9ca5-72e6de185f3c`
- **Declaration key:** `ws-analyst-weekly-v1`
- **Name:** `ws-analyst-weekly`
- **Display name:** `WS analyst weekly OfficeMax brief`
- **Schedule:** `30 6 * * 1` in `Pacific/Auckland` — Mondays at 06:30
- **Next run observed at documentation time:** Monday 2026-12-14 06:30 NZDT
- **Delivery:** none / not requested
- **Command:**

```bash
/usr/sbin/runuser -u analyst -- env PYTHONPATH=/home/analyst/ws-analyst/src \
  /home/analyst/ws-analyst/.venv/bin/python -m ws_analyst.orchestrator --mode scheduled
```

Do not run this manually without explicit approval. It performs live collection,
Tavily search, WS hydration, product-image cache warming, LLM Writer/Reviewer
calls, and report generation.

`config/openclaw_weekly_job.disabled.json` is a stale prepared/disabled note that
says Sunday 22:00; it does **not** describe the currently enabled OpenClaw job.
Treat the cron output above as authoritative until that file is cleaned up.

## Worktree layout

Stable production checkout:

```text
/home/analyst/ws-analyst          master, used by OpenClaw
```

Feature isolation created at stage 0:

```text
/home/analyst/ws-analyst-whitcoulls  feature/whitcoulls
/home/analyst/ws-analyst-paperplus   feature/paperplus
```

Each feature worktree has its own copy of `data/ws_analyst.sqlite`. Copying the
DB preserves local fixtures/review memory without letting feature experiments
mutate the production database. Do not copy `.env` or secrets into feature
worktrees unless the user explicitly asks and the files remain ignored.

## Git/data publication rules

- There was **no git remote** when stage 0 was prepared.
- Keep generated/local `data/` out of git except manual labelling material under
  `data/manual/`.
- `.env` and all API keys/secrets must stay untracked.
- Before any first push, re-check both ignore rules and full history for secrets.
- Do not publish raw retailer HTML snapshots, local databases, reports, caches,
  or image caches unless the user explicitly changes the publication policy.

## Open items and known caveats

1. **Product images not cached yet:** the offline run-46 HTML uses placeholders
   in all 54 compared-pair image slots. No separate image backfill is approved.
   The first real image downloads are deferred to the normal Monday scheduled run.
2. **Expected first image count:** for a run-46-shaped week, 47 unique SKU images
   have JSON-LD URLs. Monday's actual count may differ. The run output/report
   facts should record requests, successes/failures and resulting HTML size.
3. **Three WS image gaps:** three WS products lack saved hydrated JSON-LD image
   URLs. They remain placeholders; do not hydrate extra pages solely for images.
4. **Wall-planner validation caveat:** the ±2% wall-planner ontology rule is
   validated only on tuning row MT14. The frozen held-out set contains no planner
   rows, so there is no positive held-out evidence yet.
5. **Review memory seed:** the accepted MT14 planner pair is a business decision
   dated 2026-12-11. It is not threshold tuning and does not change the global
   0.82 auto-match threshold.
6. **Historical WS robots evidence:** older saved WS URL audits lack a
   contemporaneous WS robots.txt snapshot. Dated snapshots are now saved on live
   runs for both retailers.
7. **Legacy weekly script:** `scripts/run_weekly_pipeline.py` is an older
   milestone-based flow and defaults to fresh Tavily search. Do not use it unless
   explicitly approved; prefer the orchestrator for current production behavior.
8. **Test portability:** some tests depend on local run-46 database/report
   artifacts rather than pure fixtures.
9. **OpenClaw output truncation:** the cron payload has `outputMaxBytes: 6000`,
   so diagnostics can be truncated even when the run succeeds.
10. **Notifications disabled:** OpenClaw delivery is `none`; WhatsApp code in the
    legacy script is opt-in and must remain disabled unless explicitly approved.
11. **Canonical source ordering:** if HTML/CSV disagree with `weekly_brief.md`,
    investigate the derivation bug; do not edit derived artifacts by hand.
12. **Data size:** the local `data/` directory is large and machine-specific.
    It is operational evidence/cache, not portable source code.
