# ADR 0003 — Demo slice through Phases 2–4

Status: accepted · Date: 2026-12-03

## Context
A pitch demo needed the whole journey working within 1–2 days: ideal customer → discovery → scoring → coverage map → rep routes → export. The full Phases 2–4 are weeks of work. We built a thin, honest slice on `demo/phase-2-4-slice`. Cost and legal guardrails were kept in full; breadth was cut.

## What is real
- **Rules:** a Gemini planner turns plain-language ICP text into a `DiscoveryProfileSpec` (v1 subset). It is validated, metered, and editable while in draft. It is immutable once active.
- **Discovery:** Google Places (New) only.
  - H3 cells (res 8) over a preset area or a point + radius.
  - IDs-only Text Search per cell, through the shared query cache; saturated cells split into their children.
  - Place Details only for new IDs, stored ≤ 30 days, with a per-run budget cap (default $20).
- **Scoring:** deterministic, from Google fields (review count, rating, website, phone, types, name). Unknown evidence lowers confidence, not the score.
- **Coverage:** per-cell classification (well / under / virgin / not enough data).
- **Routing:**
  - Balanced rep territories (seeded k-means + rebalancing, imbalance ≤ 15%).
  - Per-rep, per-day routes with OR-Tools, using a time budget per day and a span cost so work spreads across days.
  - Chunked Google Maps navigation links.
- **Pitches and export:** visit pitches in English and Arabic for planned stops only; CSV/XLSX export with an attribution sheet and handling of expired Google fields.
- **Offline fallback:**
  - The map draws itself without a Maps key.
  - `scripts/demo_seed.py` records and replays a workspace. Import refuses a seed whose Google data has expired.
  - `docker compose --profile demo` runs the whole stack on a laptop.

## Deliberate shortcuts (not Phase 2–4 complete)
- **Spec and validation:**
  - The spec is a subset. Signals use flat fields instead of `params`, and there are fewer extractors.
  - No taginfo or Table A validation. An unknown `included_type` is dropped after a 400 from Google, and the run carries on.
- **Not built:** OSM discovery, registry matching, polygon drawing, customer grounding, the golden evaluation suite, website/DNS enrichment, LLM qualification, evidence-cited pitch validation, Google Routes polylines, visit check-ins, marker clustering, and the nightly purge job.
- **Rough geography:** areas are approximate centre + radius circles (`catalogs/areas_ae.json`), not admin boundaries.
- **Approximate travel times:** haversine × 1.3 at 25 km/h, not road travel times.
- **Single office:** the plan uses one office point for all reps (the centre of the leads unless given).

## Decisions made while building
1. **Different Google place IDs are never merged.** Two shops a few metres apart with similar names (one building, two tenants) were being merged by the name + distance rule.
2. **A run keeps its own cell list** (`stats.estimate.cell_ids`). Grid cells are shared per workspace, so a repeat run over the same area used to find no cells.
3. **Plan rows are committed in their own transaction before the job is queued.** Otherwise a background job could start before the row was visible to it.
4. **Inline task failures are logged**, not swallowed.
5. **Days are balanced.** Pure travel minimisation packed visits into a few days (4/14/0); a global span cost evens them out (6/6/6).
6. **API keys:** in cloud sessions the egress proxy injects keys (`GEMINI_KEY_FROM_PROXY=true` sends a placeholder). Docker and laptop runs use env vars.
