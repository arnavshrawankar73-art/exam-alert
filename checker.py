"""Official Exam Alert checker.

Zero AI/LLM calls. Uses requests + BeautifulSoup (+ optional Playwright JS
fallback) and pypdf for PDF notices. Sends deduplicated Telegram alerts and
writes docs/data.json for the GitHub Pages dashboard.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup, Comment

try:
    from pypdf import PdfReader
except ImportError:  # pragma: no cover
    PdfReader = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parent
EXAMS_PATH = ROOT / "exams.json"
STATE_PATH = ROOT / "state.json"
DASHBOARD_DATA_PATH = ROOT / "docs" / "data.json"

IST = timezone(timedelta(hours=5, minutes=30))
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}
REMINDER_DAYS = (14, 7, 3, 1)
FAILURE_ALERT_THRESHOLD = 3
HEARTBEAT_INTERVAL_DAYS = 7
MAX_PDFS_PER_EXAM = 3

MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

DATE_PATTERN_DMY = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?[\s\-/]+("
    + "|".join(MONTH_MAP.keys())
    + r")[a-z]*[\s,\-/]+(20\d{2})\b",
    re.IGNORECASE,
)
DATE_PATTERN_ISO = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
DATE_PATTERN_NUMERIC = re.compile(r"\b(\d{1,2})[/\-](\d{1,2})[/\-](20\d{2})\b")
FEE_PATTERN = re.compile(
    r"(?:₹|Rs\.?|INR)\s*([0-9][0-9,]{2,6})(?:\s*/-)?", re.IGNORECASE
)

OPEN_WORDS = (
    "apply now",
    "click here to apply",
    "online application form",
    "registration is open",
    "registration open",
    "applications are open",
    "applications open",
    "apply online",
    "register now",
    "form is live",
    "link is live",
    "portal is live",
    "last date to apply",
    "application window is open",
)
ANNOUNCED_WORDS = (
    "will be live",
    "tentative",
    "to be announced",
    "coming soon",
    "schedule",
    "dates of commencement",
    "information bulletin",
    "brochure",
    "public notice",
    "will open",
    "will start",
    "shortly",
)
CLOSED_WORDS = (
    "registration closed",
    "application closed",
    "applications closed",
    "admissions closed",
    "are now closed",
    "window closed",
    "last date is over",
    "closed for",
)
EVENT_PATTERNS = {
    "correction_window": (
        "correction window",
        "form correction",
        "application correction",
        "edit window",
        "rectification window",
    ),
    "admit_card": (
        "admit card",
        "hall ticket",
        "call letter",
        "city intimation",
    ),
    "result": (
        "result declared",
        "results declared",
        "result is live",
        "results are live",
        "score card",
        "scorecard",
        "final result",
        "check result",
    ),
}
DEADLINE_CONTEXT_WORDS = (
    "last date",
    "deadline",
    "closes on",
    "closing date",
    "end date",
    "till ",
    "upto ",
    "up to ",
    "by ",
)
APPLY_WORDS = (
    "apply",
    "register",
    "registration",
    "application form",
    "login",
    "enroll",
)
NOT_LIVE_WORDS = (
    "will be live",
    "will be active soon",
    "coming soon",
    "tentative",
    "link will be activated",
)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def format_ist(dt: datetime) -> str:
    return dt.astimezone(IST).strftime("%d %b %Y, %I:%M %p IST")


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return default


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def default_state() -> dict[str, Any]:
    return {
        "sent_alerts": [],
        "last_heartbeat_iso": None,
        "exams": {},
    }


def parse_date_string(text: str) -> str | None:
    """Parse a date string into YYYY-MM-DD, or return None if uncertain."""
    if not text:
        return None
    m = DATE_PATTERN_ISO.search(text)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return datetime(y, mo, d).strftime("%Y-%m-%d")
        except ValueError:
            pass
    m = DATE_PATTERN_DMY.search(text)
    if m:
        d = int(m.group(1))
        mo = MONTH_MAP[m.group(2).lower()[:3]]
        y = int(m.group(3))
        try:
            return datetime(y, mo, d).strftime("%Y-%m-%d")
        except ValueError:
            pass
    m = DATE_PATTERN_NUMERIC.search(text)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return datetime(y, mo, d).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return None


def extract_fee(text: str) -> str | None:
    """Return a fee string only when an explicit currency amount appears near fee context."""
    for m in FEE_PATTERN.finditer(text):
        start = max(0, m.start() - 40)
        end = min(len(text), m.end() + 30)
        ctx = text[start:end].lower()
        if any(w in ctx for w in ("fee", "application", "registration", "cost", "exam fee", "charges")):
            amount = m.group(1)
            return f"₹{amount}"
    return None


def extract_deadline_iso(text: str, year: int) -> tuple[str | None, str | None]:
    """Find a deadline date (ISO + display text) only from explicit deadline context."""
    lower = text.lower()
    candidates: list[tuple[str, str]] = []
    for kw in DEADLINE_CONTEXT_WORDS:
        idx = 0
        while True:
            pos = lower.find(kw, idx)
            if pos == -1:
                break
            snippet = text[pos:min(len(text), pos + 80)]
            iso = parse_date_string(snippet)
            if iso and iso.startswith(str(year)):
                candidates.append((iso, snippet.strip()[:70]))
            idx = pos + len(kw)
    if not candidates:
        return None, None
    # Prefer the earliest upcoming/latest clear match; sort chronologically and pick first future or latest
    today_iso = now_utc().astimezone(IST).strftime("%Y-%m-%d")
    future = [c for c in sorted(candidates) if c[0] >= today_iso]
    return future[0] if future else sorted(candidates)[-1]


def strip_comments_and_extract(html: str, base_url: str) -> dict[str, Any]:
    """Parse HTML while stripping HTML comments so old commented-out links never trigger alerts."""
    soup = BeautifulSoup(html, "html.parser")
    for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()

    # Keep script text separately (for JS redirects like BITS Pilani's swal.fire)
    script_texts = [s.get_text(" ", strip=True) for s in soup.find_all("script") if s.string or s.get_text(strip=True)]
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()

    # Separate block elements (menus, table rows, headings, paragraphs) so adjacent
    # links like "2022 Session-2" never bleed into a "2027 Session-1" notice.
    for block in soup.find_all(["li", "tr", "p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "br", "button"]):
        block.insert_after(" | ")
    visible_text = " ".join(soup.get_text(" ", strip=True).split())
    visible_text = re.sub(r"(?:\s*\|\s*){2,}", " | ", visible_text).strip(" |")
    links: list[dict[str, str]] = []
    for a in soup.find_all("a"):
        raw_href = (a.get("href") or "").strip()
        onclick = (a.get("onclick") or "").strip()
        if not raw_href and not onclick:
            continue
        href = urljoin(base_url, raw_href) if raw_href else ""
        label = " ".join(a.get_text(" ", strip=True).split())
        title = (a.get("title") or "").strip()
        links.append({
            "href": href,
            "text": label,
            "title": title,
            "onclick": onclick,
            "id": (a.get("id") or "").strip(),
        })

    # Re-parse raw (comment-stripped) HTML for data-next-intake-details JSON if present
    soup_raw = BeautifulSoup(html, "html.parser")
    for comment in soup_raw.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()
    intake_jsons: list[dict[str, Any]] = []
    for el in soup_raw.find_all(attrs={"data-next-intake-details": True}):
        raw_val = el.get("data-next-intake-details")
        if not raw_val:
            continue
        try:
            intake_jsons.append(json.loads(raw_val))
        except json.JSONDecodeError:
            pass

    return {
        "text": visible_text,
        "links": links,
        "scripts": script_texts,
        "intake_jsons": intake_jsons,
    }


def extract_pdf_text(pdf_bytes: bytes, max_pages: int = 4) -> str:
    """Extract text from the first few pages of a PDF notice."""
    if PdfReader is None:
        return ""
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        chunks = []
        for page in reader.pages[:max_pages]:
            chunks.append(page.extract_text() or "")
        return " ".join(" ".join(chunks).split())
    except Exception:
        return ""


def fetch_url_static(url: str, timeout: int = 25) -> tuple[int, str, str]:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=timeout, allow_redirects=True)
    except requests.exceptions.SSLError:
        # Some Indian university servers (e.g. BITS Pilani) omit an intermediate TLS cert on Linux runners.
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        print(f"[WARN] TLS verification failed for {url}; retrying without verify.")
        resp = requests.get(url, headers=HEADERS, timeout=timeout, allow_redirects=True, verify=False)
    return resp.status_code, resp.url, resp.text


def fetch_url_playwright(url: str, timeout_ms: int = 30000) -> str:
    """Fallback for JavaScript-rendered pages."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(user_agent=HEADERS["User-Agent"])
            page.goto(url, wait_until="networkidle", timeout=timeout_ms)
            return page.content()
        finally:
            browser.close()


def fetch_pdf_bytes(url: str, timeout: int = 25) -> bytes | None:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=timeout, allow_redirects=True)
        if resp.status_code == 200 and (
            "pdf" in resp.headers.get("content-type", "").lower()
            or url.lower().split("?")[0].endswith(".pdf")
        ):
            return resp.content
    except requests.RequestException:
        return None
    return None


def matches_exam_filters(text: str, exam: dict[str, Any]) -> bool:
    """Enforce include/exclude rules (e.g. MHT CET PCM only, JEE Main Session 2 only)."""
    low = text.lower()
    include_kws = [k.lower() for k in exam.get("include_keywords", [])]
    if include_kws and not any(k in low for k in include_kws):
        return False
    for bad in exam.get("exclude_keywords", []):
        if bad.lower() in low:
            return False

    # Example: skip PCB-only notices when PCM is required
    exclude_if_only = [k.lower() for k in exam.get("exclude_if_only_keywords", [])]
    must_have_any = [k.lower() for k in exam.get("require_any_if_group_mentioned", [])]
    if exclude_if_only and any(k in low for k in exclude_if_only):
        if must_have_any and not any(k in low for k in must_have_any):
            return False
        if not must_have_any and not any(k in low for k in include_kws):
            return False
    return True


ACTIVE_APPLY_PHRASES = (
    "apply now",
    "apply online",
    "click here to apply",
    "online application form",
    "register now",
    "registration link",
    "proceed to apply",
    "submit application",
    "candidate login",
    "new registration",
)


def is_active_apply_link(link: dict[str, str], exam: dict[str, Any]) -> bool:
    href_low = link["href"].lower()
    # PDFs are official notices, not active online application portals
    if href_low.split("?")[0].endswith(".pdf"):
        return False
    combined = f"{link['text']} {link['title']} {link['href']} {link['onclick']}".lower()
    if any(p in combined for p in NOT_LIVE_WORDS):
        return False
    if href_low.endswith("#") or href_low.startswith("javascript:"):
        if not link["onclick"]:
            return False
    hints = [h.lower() for h in exam.get("apply_url_hints", [])]
    if not any(h in combined for h in hints):
        return False
    if not any(w in combined for w in ACTIVE_APPLY_PHRASES):
        return False
    return True


def find_relevant_sentences(text: str, exam: dict[str, Any], year_str: str) -> list[str]:
    """Split text into short chunks/clauses and keep matching exam+year chunks plus nearby fee/date context."""
    chunks = [
        c.strip()
        for c in re.split(
            r"(?<!Rs\.)(?<!rs\.)(?<!Dr\.)(?<!Mr\.)(?<!No\.)(?<!Ph\.D\.)(?<!M\.Sc\.)(?<!B\.E\.)(?<=[.!?])\s+|\s*\|\s*|\s*•\s*",
            text,
        )
        if c.strip() and len(c.strip()) >= 8
    ]
    exclude_kws = [k.lower() for k in exam.get("exclude_keywords", [])]
    exclude_if_only = [k.lower() for k in exam.get("exclude_if_only_keywords", [])]
    must_have_any = [k.lower() for k in exam.get("require_any_if_group_mentioned", [])]
    selected: list[int] = []
    seen: set[int] = set()
    for i, cleaned in enumerate(chunks):
        if year_str in cleaned and matches_exam_filters(cleaned, exam):
            if i not in seen:
                selected.append(i)
                seen.add(i)
            # Keep up to 3 following sentences for fee/deadline details (e.g. "Fee: Rs. 1,500. Last date is ..."),
            # stopping if a sentence enters an excluded exam/group context.
            for j in range(i + 1, min(len(chunks), i + 4)):
                nxt_low = chunks[j].lower()
                if any(b in nxt_low for b in exclude_kws):
                    break
                if exclude_if_only and any(b in nxt_low for b in exclude_if_only) and (
                    not must_have_any or not any(m in nxt_low for m in must_have_any)
                ):
                    break
                if j not in seen and any(
                    w in nxt_low
                    for w in ("fee", "rs.", "₹", "inr", "last date", "deadline", "apply", "closes", "end date", "admit", "correction", "result")
                ):
                    selected.append(j)
                    seen.add(j)
    return [chunks[idx] for idx in selected]


def analyze_bitsat_html(parsed: dict[str, Any], exam: dict[str, Any]) -> dict[str, Any]:
    """Specialized parser for BITS Pilani admissions (ignores commented-out 2026 & non-BITSAT links)."""
    year = int(exam["year"])
    year_str = str(year)
    text = parsed["text"]
    low = text.lower()

    # Check active apply links in visible DOM (after HTML comments were stripped),
    # including <a> tags with onclick-only JS popups (no href), which BITS Pilani uses.
    active_apply_url = None
    for link in parsed["links"]:
        label_all = f"{link.get('id', '')} {link['text']} {link['title']} {link['onclick']} {link['href']}"
        label_low = label_all.lower()
        if any(p in label_low for p in NOT_LIVE_WORDS):
            continue
        if any(bad in label_low for bad in ("bitshd", "baat", "phd", "isa-", "fd2026", "bitsat-2026", "bitsat_2026")):
            continue
        if (
            ("bitsat" in label_low and year_str in label_low)
            or (f"fd{year_str}" in label_low)
        ) and any(w in label_low for w in ("apply", "click here", "bitspilaniedu.com", "digialm.com")):
            if link["href"].startswith("http") and "admissions.bits-pilani.ac.in/FD/FD.html" not in link["href"]:
                active_apply_url = link["href"]
                break
            # Check JS handler for redirect URL (e.g. swal.fire -> window.open(...))
            for script in parsed["scripts"]:
                m = re.search(
                    rf"(https://(?:bitspilaniedu\.com|cdn3\.digialm\.com)/[^\s\"']*{year_str}[^\s\"']*)",
                    script,
                    re.IGNORECASE,
                )
                if m:
                    active_apply_url = m.group(1)
                    break
            if not active_apply_url and link["onclick"]:
                active_apply_url = exam["primary_url"]
            if active_apply_url:
                break

    # Extract notice lines directly around BITSAT-2027 / "Application form will be live"
    notice_snippets = []
    for pat in (
        rf"BITSAT[\-\s]*{year_str}[^.]{{0,220}}(?:\.|$)",
        r"Notice:\-?\s*Application form[^.]{0,220}(?:\.|$)",
    ):
        for m in re.finditer(pat, text, re.IGNORECASE):
            s = m.group(0).strip()
            if s not in notice_snippets:
                notice_snippets.append(s)

    status = "Not announced"
    events: list[dict[str, str]] = []
    manual_check = False
    manual_reason = None

    if active_apply_url:
        status = "Open"
        events.append({"type": "registration_open", "label": f"BITSAT {year} registration is OPEN", "url": active_apply_url})
    elif notice_snippets:
        joined = " ".join(notice_snippets).lower()
        if any(w in joined for w in OPEN_WORDS) and not any(w in joined for w in NOT_LIVE_WORDS):
            # Says open but no active 2027 apply link found -> ask user to check manually
            status = "Announced"
            manual_check = True
            manual_reason = "Page mentions BITSAT application is open/live, but no active 2027 apply link was detected."
        elif any(w in joined for w in ANNOUNCED_WORDS) or "will be live" in joined:
            status = "Announced"
        else:
            status = "Announced"
    elif "bitsat" in low and year_str in low:
        status = "Announced"
        manual_check = True
        manual_reason = f"BITSAT {year} appears on the official page; please verify status manually."

    # Check other milestones strictly near BITSAT 2027 context
    relevant_text = " ".join(notice_snippets)
    for ev_type, kws in EVENT_PATTERNS.items():
        if any(k in relevant_text.lower() for k in kws):
            events.append({"type": ev_type, "label": ev_type.replace("_", " ").title(), "url": exam["primary_url"]})

    deadline_iso, deadline_text = extract_deadline_iso(relevant_text, year)
    fee = extract_fee(relevant_text) or "Not announced"
    dates_summary = " | ".join(notice_snippets[:2]) if notice_snippets else "Not announced"

    return {
        "status": status,
        "apply_url": active_apply_url,
        "dates_text": dates_summary,
        "deadline_iso": deadline_iso,
        "deadline_label": deadline_text,
        "fee": fee,
        "events": events,
        "manual_check": manual_check,
        "manual_reason": manual_reason,
    }


def analyze_scaler_intake(parsed: dict[str, Any], exam: dict[str, Any]) -> dict[str, Any]:
    """Parse Scaler SST NSET structured data-next-intake-details JSON."""
    year = int(exam["year"])
    year_str = str(year)
    intakes = parsed.get("intake_jsons", [])
    if not intakes:
        # Fall back to generic analysis if Scaler changes page markup
        result = analyze_generic_html(parsed, exam)
        if result["status"] == "Not announced" and "nset" in parsed["text"].lower():
            result["manual_check"] = True
            result["manual_reason"] = "Scaler admission page markup changed (no intake JSON found). Please check manually."
        return result

    intake = intakes[0]
    header = str(intake.get("header") or "Current Round").strip()
    test_id = str(intake.get("test_id") or "").strip()
    raw_status = str(intake.get("status") or "").strip().lower()
    deadline_raw = str(intake.get("deadline") or "").strip()
    start_raw = str(intake.get("start_date") or "").strip()
    test_date_raw = str(intake.get("test_date") or "").strip()
    result_date_raw = str(intake.get("result_date") or "").strip()
    interview_raw = str(intake.get("interview_date") or "").strip()
    offer_raw = str(intake.get("offer_release_date") or "").strip()

    combined = " ".join([header, deadline_raw, test_date_raw, result_date_raw, offer_raw])
    if year_str not in combined:
        return {
            "status": "Not announced",
            "apply_url": None,
            "dates_text": "Not announced",
            "deadline_iso": None,
            "deadline_label": None,
            "fee": "Not announced",
            "events": [],
            "manual_check": False,
            "manual_reason": None,
            "round_id": None,
        }

    deadline_iso = parse_date_string(deadline_raw)
    today_iso = now_utc().astimezone(IST).strftime("%Y-%m-%d")

    if raw_status == "active" and (not deadline_iso or deadline_iso >= today_iso):
        status = "Open"
    elif deadline_iso and deadline_iso < today_iso:
        status = "Closed"
    elif raw_status in ("upcoming", "announced"):
        status = "Announced"
    else:
        status = "Announced"

    round_id = test_id or re.sub(r"[^a-z0-9]+", "_", header.lower()).strip("_")
    parts = [f"Round: {header}"]
    if start_raw:
        parts.append(f"Opens: {start_raw}")
    if deadline_raw:
        parts.append(f"Last date: {deadline_raw}")
    if test_date_raw:
        parts.append(f"NSET date: {test_date_raw}")
    if result_date_raw:
        parts.append(f"Result: {result_date_raw}")
    if interview_raw:
        parts.append(f"Interviews: {interview_raw}")
    if offer_raw:
        parts.append(f"Offer: {offer_raw}")

    fee = extract_fee(parsed["text"]) or "Not announced"
    events: list[dict[str, str]] = []
    if status == "Open":
        events.append({
            "type": f"new_round_{round_id}",
            "label": f"{header} (NSET) is OPEN",
            "url": exam["primary_url"],
        })

    return {
        "status": status,
        "apply_url": exam["primary_url"] if status == "Open" else None,
        "dates_text": " | ".join(parts),
        "deadline_iso": deadline_iso,
        "deadline_label": f"{header} deadline ({deadline_raw})" if deadline_raw else None,
        "fee": fee,
        "events": events,
        "manual_check": False,
        "manual_reason": None,
        "round_id": round_id,
    }


def analyze_generic_html(
    parsed: dict[str, Any],
    exam: dict[str, Any],
    pdf_texts: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Strict year + apply-link/notice analyzer for NTA, CET Cell, RBU, and tests."""
    year = int(exam["year"])
    year_str = str(year)
    pdf_texts = pdf_texts or []

    # 1. Inspect matching links (text + href)
    matching_apply_links: list[dict[str, str]] = []
    matching_notices: list[dict[str, str]] = []
    events: list[dict[str, str]] = []

    for link in parsed["links"]:
        label_all = f"{link['text']} {link['title']} {link['href']}".strip()
        low = label_all.lower()
        if not matches_exam_filters(low, exam):
            continue
        has_year = year_str in low
        if is_active_apply_link(link, exam):
            if has_year:
                matching_apply_links.append(link)
        if has_year and any(
            w in low for w in ("notice", "circular", "schedule", "bulletin", "brochure", "date", ".pdf", "admit card", "correction", "result", "registration", "application")
        ):
            matching_notices.append(link)
            for ev_type, kws in EVENT_PATTERNS.items():
                if any(k in low for k in kws):
                    events.append({
                        "type": ev_type,
                        "label": (link["text"] or ev_type.replace("_", " ").title())[:120],
                        "url": link["href"],
                    })

    # 2. Inspect relevant sentences on the page + inside PDFs
    relevant_chunks = find_relevant_sentences(parsed["text"], exam, year_str)
    for pdf_url, pdf_text in pdf_texts:
        if year_str in pdf_text and matches_exam_filters(pdf_text, exam):
            relevant_chunks.extend(find_relevant_sentences(pdf_text, exam, year_str)[:5])
            for ev_type, kws in EVENT_PATTERNS.items():
                if any(k in pdf_text.lower() for k in kws):
                    events.append({
                        "type": ev_type,
                        "label": f"{ev_type.replace('_', ' ').title()} (official PDF)",
                        "url": pdf_url,
                    })

    relevant_text = " ".join(relevant_chunks)
    relevant_low = relevant_text.lower()

    status = "Not announced"
    apply_url = None
    manual_check = False
    manual_reason = None

    # Strict rule: OPEN requires matching year + active apply link OR explicit open official notice (with no "not live" wording)
    has_open_phrase = any(w in relevant_low for w in OPEN_WORDS) and not any(w in relevant_low for w in NOT_LIVE_WORDS)
    has_closed_phrase = any(w in relevant_low for w in CLOSED_WORDS)
    has_announced_phrase = any(w in relevant_low for w in ANNOUNCED_WORDS) or bool(matching_notices)

    if matching_apply_links:
        status = "Open"
        apply_url = matching_apply_links[0]["href"]
        events.append({
            "type": "registration_open",
            "label": f"{exam['name']} registration is OPEN",
            "url": apply_url,
        })
    elif has_open_phrase and matching_notices:
        status = "Open"
        apply_url = matching_notices[0]["href"]
        events.append({
            "type": "registration_open",
            "label": f"{exam['name']} registration notice is OPEN",
            "url": apply_url,
        })
    elif has_closed_phrase and not has_open_phrase:
        status = "Closed"
    elif has_open_phrase and not matching_notices:
        status = "Announced"
        manual_check = True
        manual_reason = "Page says registration/application is open for 2027, but no active apply link or PDF notice was found."
    elif has_announced_phrase:
        status = "Announced"
    else:
        # Check if "registration" appears near exam keyword without the year (avoid false Open, send manual check if suspicious)
        full_low = parsed["text"].lower()
        if any(w in full_low for w in ("registration is open", "apply now")) and matches_exam_filters(full_low, exam):
            # Only flag manual check if year is missing from that specific mention
            if year_str not in relevant_text:
                status = "Not announced"
                manual_check = False  # Don't spam on old 2026 banners unless page hash actually changed

    deadline_iso, deadline_text = extract_deadline_iso(relevant_text, year)
    fee = extract_fee(relevant_text) or "Not announced"

    if matching_notices:
        dates_text = matching_notices[0]["text"][:140] or "Official notice posted"
        if deadline_text:
            dates_text = f"{dates_text} | {deadline_text}"
    elif relevant_chunks:
        dates_text = relevant_chunks[0][:140]
    else:
        dates_text = "Not announced"

    # Deduplicate events by (type, url)
    seen_ev = set()
    unique_events = []
    for ev in events:
        k = (ev["type"], ev["url"])
        if k not in seen_ev:
            seen_ev.add(k)
            unique_events.append(ev)

    return {
        "status": status,
        "apply_url": apply_url,
        "dates_text": dates_text,
        "deadline_iso": deadline_iso,
        "deadline_label": deadline_text,
        "fee": fee,
        "events": unique_events,
        "manual_check": manual_check,
        "manual_reason": manual_reason,
    }


def collect_exam_pdfs(parsed: dict[str, Any], exam: dict[str, Any]) -> list[tuple[str, str]]:
    """Download and parse up to MAX_PDFS_PER_EXAM relevant PDF notices."""
    if not exam.get("pdf_enabled"):
        return []
    year_str = str(exam["year"])
    urls: list[str] = []
    for link in parsed["links"]:
        href = link["href"]
        if ".pdf" not in href.lower():
            continue
        blob = f"{link['text']} {link['title']} {href}".lower()
        if year_str not in blob:
            continue
        if not matches_exam_filters(blob, exam):
            continue
        if href not in urls:
            urls.append(href)
        if len(urls) >= MAX_PDFS_PER_EXAM:
            break

    out: list[tuple[str, str]] = []
    for u in urls:
        raw = fetch_pdf_bytes(u)
        if raw:
            txt = extract_pdf_text(raw)
            if txt:
                out.append((u, txt))
    return out


def compute_reminders(
    exam_id: str,
    exam_name: str,
    deadline_iso: str | None,
    official_url: str,
    today: datetime | None = None,
) -> list[tuple[str, str]]:
    """Return [(alert_key, message)] for 14, 7, 3, or 1 day before a verified deadline."""
    if not deadline_iso:
        return []
    try:
        dl_date = datetime.strptime(deadline_iso, "%Y-%m-%d").date()
    except ValueError:
        return []
    ref_date = (today or now_utc().astimezone(IST)).date()
    days_left = (dl_date - ref_date).days
    if days_left in REMINDER_DAYS:
        key = f"{exam_id}:reminder:{deadline_iso}:{days_left}d"
        day_word = "day" if days_left == 1 else "days"
        msg = (
            f"⏰ Deadline Reminder ({days_left} {day_word} left)\n"
            f"Exam: {exam_name}\n"
            f"Deadline: {deadline_iso}\n"
            f"Official link: {official_url}"
        )
        return [(key, msg)]
    return []


def format_exam_alert(
    exam_name: str,
    headline: str,
    status: str,
    dates_text: str,
    fee: str,
    link: str,
    extra: str | None = None,
) -> str:
    lines = [
        f"🔔 {headline}",
        f"Exam: {exam_name}",
        f"Status: {status}",
        f"Dates: {dates_text or 'Not announced'}",
        f"Fee: {fee or 'Not announced'}",
        f"Official link: {link}",
    ]
    if extra:
        lines.append(f"Note: {extra}")
    return "\n".join(lines)


def send_telegram(message: str, token: str | None = None, chat_id: str | None = None) -> bool:
    token = (token if token is not None else os.environ.get("TELEGRAM_BOT_TOKEN", "")).strip()
    chat_id = (chat_id if chat_id is not None else os.environ.get("TELEGRAM_CHAT_ID", "")).strip()
    if not token or not chat_id:
        missing = []
        if not token:
            missing.append("TELEGRAM_BOT_TOKEN")
        if not chat_id:
            missing.append("TELEGRAM_CHAT_ID")
        print(f"[WARN] Missing GitHub Secret(s): {', '.join(missing)}. Skipping Telegram send.")
        return False
    if token.lower().startswith("bot"):
        print("[ERROR] TELEGRAM_BOT_TOKEN should NOT start with 'bot'. Remove the leading 'bot' in GitHub Secrets.")
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        resp = requests.post(
            url,
            json={
                "chat_id": chat_id,
                "text": message,
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        if resp.status_code == 200:
            print("[OK] Telegram message sent.")
            return True
        print(f"[ERROR] Telegram API returned {resp.status_code}: {resp.text[:240]}")
        return False
    except requests.RequestException as exc:
        print(f"[ERROR] Telegram send failed: {exc}")
        return False


def send_once(
    state: dict[str, Any],
    alert_key: str,
    message: str,
    sender: Callable[[str], bool],
    dry_run: bool = False,
) -> bool:
    sent = state.setdefault("sent_alerts", [])
    if alert_key in sent:
        return False
    if dry_run:
        print(f"[DRY RUN] Would send ({alert_key}):\n{message}\n---")
        return True
    if sender(message):
        sent.append(alert_key)
        # Keep state.json compact while preserving recent history
        if len(sent) > 500:
            state["sent_alerts"] = sent[-500:]
        return True
    return False


def text_fingerprint(text: str) -> str:
    norm = re.sub(r"\s+", " ", text.lower()).strip()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def process_exam(
    exam: dict[str, Any],
    state: dict[str, Any],
    sender: Callable[[str], bool],
    dry_run: bool = False,
    checked_at: datetime | None = None,
) -> dict[str, Any]:
    checked_at = checked_at or now_utc()
    exam_id = exam["id"]
    prev = state.setdefault("exams", {}).setdefault(exam_id, {})

    combined_html_parts: list[str] = []
    combined_parsed: dict[str, Any] = {"text": "", "links": [], "scripts": [], "intake_jsons": []}
    fetch_errors: list[str] = []

    for url in exam.get("urls", [exam["primary_url"]]):
        try:
            code, final_url, html = fetch_url_static(url)
            if code >= 400:
                fetch_errors.append(f"{url} returned HTTP {code}")
                continue
            parsed = strip_comments_and_extract(html, final_url)
            # Use Playwright JS fallback only if static content looks empty/JS-shell
            if exam.get("js_fallback") and len(parsed["text"]) < 200:
                try:
                    js_html = fetch_url_playwright(url)
                    parsed = strip_comments_and_extract(js_html, final_url)
                except Exception as js_exc:
                    fetch_errors.append(f"JS fallback failed for {url}: {js_exc}")
            combined_html_parts.append(parsed["text"])
            combined_parsed["links"].extend(parsed["links"])
            combined_parsed["scripts"].extend(parsed["scripts"])
            combined_parsed["intake_jsons"].extend(parsed["intake_jsons"])
        except Exception as exc:
            fetch_errors.append(f"{url}: {exc}")

    # Optional probe URLs (e.g., admissions.rbunagpur.in which is 404 until admissions open)
    portal_live_url = None
    for probe_url in exam.get("optional_probe_urls", []):
        try:
            code, final_url, html = fetch_url_static(probe_url, timeout=15)
            if code == 200 and len(html) > 300:
                portal_live_url = final_url
                probe_parsed = strip_comments_and_extract(html, final_url)
                combined_html_parts.append(probe_parsed["text"])
                combined_parsed["links"].extend(probe_parsed["links"])
        except Exception:
            pass

    combined_parsed["text"] = " ".join(combined_html_parts)

    # All primary URLs failed -> bump consecutive failure counter
    if not combined_html_parts:
        fails = int(prev.get("consecutive_failures", 0)) + 1
        prev["consecutive_failures"] = fails
        prev["last_error"] = "; ".join(fetch_errors)[:240]
        prev["last_checked_iso"] = checked_at.isoformat()
        if fails == FAILURE_ALERT_THRESHOLD:
            fail_key = f"{exam_id}:failure:{checked_at.strftime('%Y-%m-%d')}:{fails}"
            msg = (
                f"⚠️ Site Check Failing ({fails} times in a row)\n"
                f"Exam: {exam['name']}\n"
                f"URL: {exam['primary_url']}\n"
                f"Error: {prev['last_error']}"
            )
            send_once(state, fail_key, msg, sender, dry_run)
        return {
            "id": exam_id,
            "name": exam["name"],
            "status": prev.get("status", "Not announced"),
            "official_url": exam["primary_url"],
            "apply_url": prev.get("apply_url"),
            "dates_text": prev.get("dates_text", "Not announced"),
            "deadline_iso": prev.get("deadline_iso"),
            "deadline_label": prev.get("deadline_label"),
            "fee": prev.get("fee", "Not announced"),
            "events": prev.get("events", []),
            "manual_check": True,
            "manual_reason": f"Site failed {fails}x in a row: {prev['last_error']}",
            "last_checked_iso": checked_at.isoformat(),
            "last_checked_ist": format_ist(checked_at),
            "consecutive_failures": fails,
            "notes": exam.get("notes", ""),
        }

    # Reset failure counter on successful fetch
    prev["consecutive_failures"] = 0
    prev["last_error"] = None

    parser_name = exam.get("parser", "generic")
    if parser_name == "bitsat":
        analysis = analyze_bitsat_html(combined_parsed, exam)
    elif parser_name == "scaler_nset":
        analysis = analyze_scaler_intake(combined_parsed, exam)
    else:
        pdfs = collect_exam_pdfs(combined_parsed, exam)
        analysis = analyze_generic_html(combined_parsed, exam, pdfs)

    if portal_live_url and analysis["status"] == "Not announced":
        analysis["manual_check"] = True
        analysis["manual_reason"] = f"Portal {portal_live_url} just started responding (HTTP 200). Please check manually."

    # Emit event alerts (deduplicated)
    for ev in analysis["events"]:
        ev_key = f"{exam_id}:event:{ev['type']}:{hashlib.sha1(ev['url'].encode('utf-8')).hexdigest()[:8]}"
        headline = ev["label"]
        msg = format_exam_alert(
            exam_name=exam["name"],
            headline=headline,
            status=analysis["status"],
            dates_text=analysis["dates_text"],
            fee=analysis["fee"],
            link=ev["url"],
        )
        send_once(state, ev_key, msg, sender, dry_run)

    # Emit "Please check manually" alert on ambiguous registration changes
    fp = text_fingerprint(combined_parsed["text"])
    prev_fp = prev.get("fingerprint")
    if (
        not analysis["manual_check"]
        and analysis["status"] == "Not announced"
        and prev_fp
        and prev_fp != fp
        and find_relevant_sentences(combined_parsed["text"], exam, str(exam["year"]))
        and any(
            w in " ".join(find_relevant_sentences(combined_parsed["text"], exam, str(exam["year"]))).lower()
            for w in ("registration", "apply now", "apply online", "application form")
        )
    ):
        analysis["manual_check"] = True
        analysis["manual_reason"] = (
            "Official page changed and mentions registration/application near this exam and year, "
            "but an active apply link could not be confirmed automatically."
        )
    if analysis["manual_check"]:
        man_key = f"{exam_id}:manual:{fp}"
        msg = format_exam_alert(
            exam_name=exam["name"],
            headline="Please check manually",
            status=analysis["status"],
            dates_text=analysis["dates_text"],
            fee=analysis["fee"],
            link=exam["primary_url"],
            extra=analysis["manual_reason"],
        )
        send_once(state, man_key, msg, sender, dry_run)

    # Emit deadline reminders (14, 7, 3, 1 day before)
    for rem_key, rem_msg in compute_reminders(
        exam_id=exam_id,
        exam_name=exam["name"],
        deadline_iso=analysis["deadline_iso"],
        official_url=analysis["apply_url"] or exam["primary_url"],
        today=checked_at.astimezone(IST),
    ):
        send_once(state, rem_key, rem_msg, sender, dry_run)

    # Status changed from previous run to Announced/Closed (if not already covered by an event)
    prev_status = prev.get("status")
    if prev_status and prev_status != analysis["status"] and analysis["status"] in ("Announced", "Closed"):
        ch_key = f"{exam_id}:status:{analysis['status']}:{analysis['deadline_iso'] or 'na'}"
        msg = format_exam_alert(
            exam_name=exam["name"],
            headline=f"Status changed: {prev_status} → {analysis['status']}",
            status=analysis["status"],
            dates_text=analysis["dates_text"],
            fee=analysis["fee"],
            link=exam["primary_url"],
        )
        send_once(state, ch_key, msg, sender, dry_run)

    prev.update({
        "status": analysis["status"],
        "apply_url": analysis["apply_url"],
        "dates_text": analysis["dates_text"],
        "deadline_iso": analysis["deadline_iso"],
        "deadline_label": analysis["deadline_label"],
        "fee": analysis["fee"],
        "events": analysis["events"],
        "fingerprint": fp,
        "prev_fingerprint": prev_fp,
        "last_checked_iso": checked_at.isoformat(),
    })

    return {
        "id": exam_id,
        "name": exam["name"],
        "status": analysis["status"],
        "official_url": exam["primary_url"],
        "apply_url": analysis["apply_url"],
        "dates_text": analysis["dates_text"],
        "deadline_iso": analysis["deadline_iso"],
        "deadline_label": analysis["deadline_label"],
        "fee": analysis["fee"],
        "events": analysis["events"],
        "manual_check": analysis["manual_check"],
        "manual_reason": analysis["manual_reason"],
        "last_checked_iso": checked_at.isoformat(),
        "last_checked_ist": format_ist(checked_at),
        "consecutive_failures": 0,
        "notes": exam.get("notes", ""),
    }


def maybe_send_heartbeat(
    state: dict[str, Any],
    results: list[dict[str, Any]],
    sender: Callable[[str], bool],
    now: datetime | None = None,
    dry_run: bool = False,
) -> bool:
    """Send a weekly 'still working' message once every 7 days."""
    now = now or now_utc()
    last_iso = state.get("last_heartbeat_iso")
    should_send = False
    if not last_iso:
        should_send = True
    else:
        try:
            last_dt = datetime.fromisoformat(last_iso)
            if (now - last_dt) >= timedelta(days=HEARTBEAT_INTERVAL_DAYS):
                should_send = True
        except ValueError:
            should_send = True

    if not should_send:
        return False

    summary_lines = [f"💚 Exam Alert is still working ({format_ist(now)})", ""]
    for r in results:
        dl = f" | Deadline: {r['deadline_iso']}" if r.get("deadline_iso") else ""
        summary_lines.append(f"• {r['name']}: {r['status']}{dl}")
    msg = "\n".join(summary_lines)

    if dry_run:
        print(f"[DRY RUN] Would send weekly heartbeat:\n{msg}\n---")
        return True
    if sender(msg):
        state["last_heartbeat_iso"] = now.isoformat()
        return True
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Check official exam pages and send Telegram alerts.")
    parser.add_argument("--dry-run", action="store_true", help="Do not send Telegram messages or write state.json.")
    parser.add_argument("--test-alert", action="store_true", help="Send a fake-page test alert to Telegram.")
    args = parser.parse_args()

    if args.test_alert:
        fake_path = ROOT / "tests" / "fake_open_page.html"
        fake_html = fake_path.read_text(encoding="utf-8")
        fake_exam = {
            "id": "demo_exam_2027",
            "name": "DEMO EXAM 2027 (TEST ALERT)",
            "year": 2027,
            "primary_url": "https://example.org/demo-2027",
            "include_keywords": ["demo exam"],
            "apply_url_hints": ["apply", "register"],
        }
        parsed = strip_comments_and_extract(fake_html, fake_exam["primary_url"])
        res = analyze_generic_html(parsed, fake_exam)
        msg = format_exam_alert(
            exam_name=fake_exam["name"],
            headline="TEST ALERT: Fake 'registration open' page detected!",
            status=res["status"],
            dates_text=res["dates_text"],
            fee=res["fee"],
            link=res["apply_url"] or fake_exam["primary_url"],
            extra="If you received this on Telegram, your Exam Alert bot is working!",
        )
        ok = send_telegram(msg)
        print("Test alert sent:", ok)
        return 0 if ok else 1

    exams = load_json(EXAMS_PATH, [])
    state = load_json(STATE_PATH, default_state())
    checked_at = now_utc()

    results = []
    for exam in exams:
        print(f"Checking {exam['name']}...")
        results.append(process_exam(exam, state, send_telegram, dry_run=args.dry_run, checked_at=checked_at))

    maybe_send_heartbeat(state, results, send_telegram, now=checked_at, dry_run=args.dry_run)

    dashboard_payload = {
        "updated_at_iso": checked_at.isoformat(),
        "updated_at_ist": format_ist(checked_at),
        "exams": results,
    }

    if not args.dry_run:
        save_json(STATE_PATH, state)
        save_json(DASHBOARD_DATA_PATH, dashboard_payload)
        print("Updated state.json and docs/data.json.")
    else:
        print(json.dumps(dashboard_payload, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
