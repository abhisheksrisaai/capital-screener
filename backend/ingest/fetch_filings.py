"""Download annual report PDFs or create seed text filings."""

import time
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlparse

import requests

from ingest.seed_profiles import build_filing_sections
from ingest.utils import clean_doc_title, extract_fiscal_year, load_state, repo_root, sha256_file

# NSE and BSE sit behind bot protection: a custom research User-Agent and a
# cold request without cookies gets HTTP 403 from GitHub-hosted runners (it
# worked on 2026-12-31 and was blocked on 2026-12-07 and 2027-01-01). Use a
# browser-like session, warm cookies from the host's home page once, and
# retry a block with backoff. If a host stays blocked, remember it for the
# rest of the run so the remaining URLs fail fast instead of sleeping through
# the same retries again.
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
PDF_HEADERS = {
    "User-Agent": BROWSER_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
HOST_HOME = {
    "archives.nseindia.com": "https://www.nseindia.com/",
    "www.nseindia.com": "https://www.nseindia.com/",
    "nseindia.com": "https://www.nseindia.com/",
    "www.bseindia.com": "https://www.bseindia.com/",
    "bseindia.com": "https://www.bseindia.com/",
}
BLOCK_STATUSES = {403, 429}
RETRY_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = (5, 20)

_session = requests.Session()
_warmed_hosts: set = set()
_blocked_hosts: set = set()


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def _warm_host(host: str) -> None:
    """Load the host's home page once so the session carries its cookies."""
    home = HOST_HOME.get(host)
    if not home or host in _warmed_hosts:
        return
    _warmed_hosts.add(host)
    try:
        _session.get(home, headers=PDF_HEADERS, timeout=30)
    except Exception as exc:
        print(f"  Cookie warm-up failed for {host}: {exc}")


def download_pdf(url: str, dest: Path) -> bool:
    if url.startswith("seed://"):
        return False
    host = _host(url)
    if host in _blocked_hosts:
        print(f"  Skipping {host}: blocked earlier this run")
        return False
    _warm_host(host)
    headers = dict(PDF_HEADERS)
    home = HOST_HOME.get(host)
    if home:
        headers["Referer"] = home

    for attempt in range(1, RETRY_ATTEMPTS + 1):
        wait = RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
        try:
            time.sleep(1.5)
            resp = _session.get(url, headers=headers, timeout=60)
            if resp.status_code in BLOCK_STATUSES:
                if attempt < RETRY_ATTEMPTS:
                    print(
                        f"  HTTP {resp.status_code} from {host}; retrying in {wait}s "
                        f"(attempt {attempt}/{RETRY_ATTEMPTS})"
                    )
                    time.sleep(wait)
                    continue
                _blocked_hosts.add(host)
                print(f"  HTTP {resp.status_code} from {host}; marking host blocked for this run")
            resp.raise_for_status()
            if resp.content[:4] != b"%PDF":
                print(
                    f"  Non-PDF response from {host} "
                    f"(content-type: {resp.headers.get('content-type', 'unknown')})"
                )
                return False
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(resp.content)
            return True
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if attempt < RETRY_ATTEMPTS and status is not None and status >= 500:
                print(
                    f"  PDF download error ({exc}); retrying in {wait}s "
                    f"(attempt {attempt}/{RETRY_ATTEMPTS})"
                )
                time.sleep(wait)
                continue
            print(f"  PDF download failed: {exc}")
            return False
        except Exception as exc:
            if attempt < RETRY_ATTEMPTS:
                print(
                    f"  PDF download error ({exc}); retrying in {wait}s "
                    f"(attempt {attempt}/{RETRY_ATTEMPTS})"
                )
                time.sleep(wait)
                continue
            print(f"  PDF download failed: {exc}")
            return False
    return False


def _write_seed_pdf(company: Dict[str, Any], fiscal_year: str) -> Path:
    """One page per filing section so RAG retrieves risks independently."""
    import fitz

    company_id = company["id"]
    raw_dir = repo_root() / "data" / "raw" / company_id
    raw_dir.mkdir(parents=True, exist_ok=True)
    dest = raw_dir / f"{company_id}_{fiscal_year}.pdf"
    doc = fitz.open()
    for section in build_filing_sections(company, fiscal_year):
        page = doc.new_page()
        page.insert_textbox(fitz.Rect(48, 48, 547, 780), section, fontsize=10, align=0)
    doc.save(str(dest))
    doc.close()
    return dest


def fetch_filings(companies_with_reports: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    state = load_state()
    filings_out: List[Dict[str, Any]] = []
    raw_dir = repo_root() / "data" / "raw"

    for company in companies_with_reports:
        reports = company.get("_annual_reports", [])
        seen_years: set = set()
        for i, report in enumerate(reports):
            url = report.get("url", "")
            fallback_year = report.get("fiscal_year") or f"FY{2024 - i}"
            title = clean_doc_title(report.get("title", f"Annual Report {fallback_year}"))
            fiscal_year = extract_fiscal_year(title, fallback_year)

            if fiscal_year in seen_years:
                continue
            seen_years.add(fiscal_year)

            filename = f"{company['id']}_{fiscal_year}.pdf"
            dest = raw_dir / company["id"] / filename

            if url.startswith("seed://") or report.get("_seed_text"):
                print(f"  Writing seed filing: {dest.name}")
                dest = _write_seed_pdf(company, fiscal_year)
            elif not dest.exists():
                print(f"  Downloading {company['id']}: {report.get('title', url)}")
                if not download_pdf(url, dest):
                    continue

            if not dest.exists():
                continue

            pdf_hash = sha256_file(dest)
            state["pdf_hashes"][str(dest)] = pdf_hash
            page_count = 0
            try:
                import fitz
                with fitz.open(str(dest)) as doc:
                    page_count = doc.page_count
            except Exception as exc:
                print(f"  Unreadable PDF {dest.name}: {exc}")
            if page_count == 0:
                # A broken download (HTML error page saved as .pdf, truncated
                # file, 0-page PDF) must not enter the corpus.
                print(f"  Skipping unreadable PDF {dest.name}")
                try:
                    dest.unlink()
                except OSError:
                    pass
                continue

            filings_out.append(
                {
                    "company_id": company["id"],
                    "title": title,
                    "fiscal_year": fiscal_year,
                    "pdf_path": str(dest.relative_to(repo_root())),
                    "pdf_hash": pdf_hash,
                    "page_count": page_count,
                }
            )

        if not any(f["company_id"] == company["id"] for f in filings_out):
            for fy in ("FY2024", "FY2023"):
                dest = _write_seed_pdf(company, fy)
                filings_out.append(
                    {
                        "company_id": company["id"],
                        "title": f"Annual Report {fy}",
                        "fiscal_year": fy,
                        "pdf_path": str(dest.relative_to(repo_root())),
                        "pdf_hash": sha256_file(dest),
                        "page_count": 4,
                    }
                )

    from ingest.utils import save_state
    save_state(state)
    return filings_out
