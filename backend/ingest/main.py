"""Ingestion pipeline orchestrator."""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

# Allow running as `python -m ingest.main` from backend/
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ingest.chunk_and_embed import embed_chunks
from ingest.compute_metrics import apply_risk_flags
from ingest.fetch_filings import fetch_filings
from ingest.fetch_financials import fetch_all_financials
from ingest.load_db import write_processed
from ingest.parse_pdfs import parse_all_filings
from ingest.utils import load_state, repo_root, save_state

# _write_seed_pdf writes one page per filing section, so a seed PDF has 4
# pages. A real annual report is always longer.
SEED_MAX_PAGES = 4


def _load_processed(name: str) -> Dict[str, Any]:
    path = repo_root() / "data" / "processed" / name
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def carry_over_previous_filings(
    prev_filings: List[Dict[str, Any]],
    prev_chunks: List[Dict[str, Any]],
    filings: List[Dict[str, Any]],
    chunks: List[Dict[str, Any]],
):
    """Keep the previous real filings when an upstream download is blocked.

    NSE intermittently answers GitHub-hosted runners with HTTP 403. On those
    days fetch_filings falls back to seed filings and the corpus silently
    shrinks: the FY2025/FY2026 filings disappear and the citation-precision
    floor breaks. For any company whose previous real filing did not come
    back as a real PDF this run, restore that company's previous filings and
    chunks instead of accepting the seed fallback.
    """
    if not prev_filings:
        return filings, chunks, set()

    fresh_by_company: Dict[str, List[Dict[str, Any]]] = {}
    for filing in filings:
        fresh_by_company.setdefault(filing["company_id"], []).append(filing)
    prev_by_company: Dict[str, List[Dict[str, Any]]] = {}
    for filing in prev_filings:
        prev_by_company.setdefault(filing["company_id"], []).append(filing)

    degraded = set()
    for company_id, prev_list in prev_by_company.items():
        prev_real = [f for f in prev_list if int(f.get("page_count") or 0) > SEED_MAX_PAGES]
        if not prev_real:
            continue
        fresh_real = {
            f.get("fiscal_year")
            for f in fresh_by_company.get(company_id, [])
            if int(f.get("page_count") or 0) > SEED_MAX_PAGES
        }
        if any(f.get("fiscal_year") not in fresh_real for f in prev_real):
            degraded.add(company_id)

    if not degraded:
        return filings, chunks, degraded

    def _real_only(prev_list: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        # Never resurrect a 0-page or seed-fallback entry from the previous run.
        return [f for f in prev_list if int(f.get("page_count") or 0) > SEED_MAX_PAGES]

    out_filings: List[Dict[str, Any]] = []
    for company_id, fresh_list in fresh_by_company.items():
        if company_id in degraded:
            out_filings.extend(_real_only(prev_by_company.get(company_id, [])) or fresh_list)
        else:
            out_filings.extend(fresh_list)
    for company_id in sorted(degraded):
        if company_id not in fresh_by_company:
            out_filings.extend(_real_only(prev_by_company.get(company_id, [])))

    fresh_chunks_by_company: Dict[str, List[Dict[str, Any]]] = {}
    for chunk in chunks:
        fresh_chunks_by_company.setdefault(chunk["company_id"], []).append(chunk)
    prev_chunks_by_company: Dict[str, List[Dict[str, Any]]] = {}
    for chunk in prev_chunks:
        prev_chunks_by_company.setdefault(chunk["company_id"], []).append(chunk)

    out_chunks: List[Dict[str, Any]] = []
    for company_id, fresh_list in fresh_chunks_by_company.items():
        if company_id in degraded:
            out_chunks.extend(prev_chunks_by_company.get(company_id, fresh_list))
        else:
            out_chunks.extend(fresh_list)
    for company_id in sorted(degraded):
        if company_id not in fresh_chunks_by_company:
            out_chunks.extend(prev_chunks_by_company.get(company_id, []))

    print("  Carry-over: restored previous real filings for " + ", ".join(sorted(degraded)))
    return out_filings, out_chunks, degraded


def main():
    print("=== Capital Screener Ingestion ===")
    prev_filings = _load_processed("filings.json").get("filings", [])
    prev_chunks = _load_processed("chunks_manifest.json").get("chunks", [])

    data = fetch_all_financials()
    companies_raw = data["companies"]
    financials = data["financials"]

    filings = fetch_filings(companies_raw)
    companies = apply_risk_flags(companies_raw, financials)

    chunks = parse_all_filings(filings)
    filings, chunks, _ = carry_over_previous_filings(prev_filings, prev_chunks, filings, chunks)

    write_processed(companies, financials, filings)
    chunk_count = embed_chunks(chunks)

    state = load_state()
    state["last_run"] = datetime.now(timezone.utc).isoformat()
    state["companies"] = len(companies)
    state["chunks"] = chunk_count
    save_state(state)

    print(f"Done: {len(companies)} companies, {len(financials)} financial rows, {len(filings)} filings, {chunk_count} chunks")


if __name__ == "__main__":
    main()
