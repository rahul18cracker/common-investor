import re

import httpx
from bs4 import BeautifulSoup

from app.core.config import settings

SEC_HEADERS = {
    "User-Agent": settings.sec_user_agent,
    "Accept-Encoding": "gzip, deflate",
}


def _company_submissions(cik: str) -> dict:
    url = f"https://data.sec.gov/submissions/CIK{int(cik):010d}.json"
    with httpx.Client(timeout=30.0, headers=SEC_HEADERS) as client:
        r = client.get(url)
        r.raise_for_status()
        return r.json()  # type: ignore[no-any-return]


def _fetch_primary_doc(cik: str, accession_no_nodash: str, primary_doc: str) -> str:
    url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession_no_nodash}/{primary_doc}"
    with httpx.Client(timeout=30.0, headers=SEC_HEADERS) as client:
        r = client.get(url)
        r.raise_for_status()
        return r.text


def latest_10k_primary_doc(cik: str):
    data = _company_submissions(cik)
    recent = data.get("filings", {}).get("recent", {})
    forms = recent.get("form", [])
    accessions = recent.get("accessionNumber", [])
    primary_docs = recent.get("primaryDocument", [])
    for form, acc, doc in zip(forms, accessions, primary_docs):
        if form in ("10-K", "20-F"):
            return acc, doc
    return None, None


def extract_item_1_business(html_text: str) -> str:
    import warnings

    from bs4 import XMLParsedAsHTMLWarning

    warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

    # Strip iXBRL hidden header block before text extraction — avoids XBRL
    # metadata polluting the extracted text and corrupting position ordering.
    html_clean = re.sub(r"<ix:header[^>]*>.*?</ix:header>", "", html_text, flags=re.DOTALL | re.IGNORECASE)

    soup = BeautifulSoup(html_clean, "lxml")
    text = soup.get_text("\n")

    # Broader pattern: handles em-dash (—), en-dash (–), hyphen, and
    # "Business Description" variant (Berkshire). Terminates at Item 1A or Item 2.
    pattern = re.compile(
        r"(item[\s\xa0]+1[\s\xa0]*[\.\-–—]?[\s\xa0]*(?:business|description)[^\n]*\n.{50,}?)"
        r"(?=item[\s\xa0]+1[aAbB][\.\s\xa0]|item[\s\xa0]+2[\.\s\xa0])",
        re.IGNORECASE | re.DOTALL,
    )
    matches = list(pattern.finditer(text))

    # Pick longest match whose first 200 chars contain real prose (not just TOC page numbers)
    _toc_like = re.compile(r"^[\s\S]{0,200}(?:page\s+\d|K-\s*\d|\n\s*\d{1,3}\s*\n)", re.IGNORECASE)
    content_matches = [m for m in matches if not _toc_like.match(m.group(1))]
    best = max(content_matches, key=lambda m: len(m.group(1)), default=None)
    if best and len(best.group(1)) >= 100:
        chunk = re.sub(r"\n{3,}", "\n\n", best.group(1))
        return chunk.strip()[:25000]

    # Fallback: skip SEC cover page then extract first substantial prose block.
    # "DOCUMENTS INCORPORATED BY REFERENCE" is the last standard cover page item;
    # actual body content follows. Handles non-standard formats (MCD, BRK-B).
    cover_end = text.find("DOCUMENTS INCORPORATED BY REFERENCE")
    body_start = (cover_end + len("DOCUMENTS INCORPORATED BY REFERENCE")) if cover_end >= 0 else 0

    search_window = text[body_start : body_start + 60000]
    paragraphs = re.split(r"\n\s*\n", search_window)
    _page_ref = re.compile(r"(?i)(?:page\s+\d|K-\s*\d|\n\d{1,3}\s*$|^[\d\s\xa0]+$|table\s+of\s+contents)")
    collected: list[str] = []
    total_len = 0
    for para in paragraphs:
        clean = re.sub(r"\n{2,}", "\n", para).strip()
        if len(clean) < 200 or _page_ref.search(clean):
            continue
        collected.append(clean)
        total_len += len(clean)
        if total_len >= 15000:
            break

    if collected:
        chunk = "\n\n".join(collected)
        return chunk.strip()[:25000]

    # Last resort: return first 20k of text after cover page
    return re.sub(r"\n{3,}", "\n\n", search_window[:20000]).strip()


def get_meaning_item1(cik: str) -> dict:
    acc, doc = latest_10k_primary_doc(cik)
    if not acc or not doc:
        return {"status": "not_found"}
    html = _fetch_primary_doc(cik, acc.replace("-", ""), doc)
    item1 = extract_item_1_business(html)
    return {"status": "ok", "accession": acc, "doc": doc, "item1_excerpt": item1[:25000]}
