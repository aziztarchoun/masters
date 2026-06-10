#!/usr/bin/env python3
"""
Facebook Master's Degree Announcement Extractor
================================================

Fetches posts from a Facebook Page via the Graph API, filters for
master's degree program announcements, extracts program details,
optionally scrapes linked pages for more programs, and stores
everything in Google Sheets.

Requirements:
  - Facebook User Access Token with 'pages_read_engagement' permission
  - Google Cloud service account with Google Sheets API enabled
  - Python 3.10+

Usage:
  python facebook_master_scraper.py --page UniExamplePage \\
      --token-file credentials/facebook_token.txt \\
      --google-sheet "Master Programs 2026" \\
      --google-creds credentials/google_sheets_creds.json \\
      --days 30
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup
import gspread
from dateutil import parser as dateparser
from google.oauth2.service_account import Credentials

# ── Constants ────────────────────────────────────────────────────────────────

GRAPH_API_BASE = "https://graph.facebook.com/v21.0"
GRAPH_API_FIELDS = "message,created_time,permalink_url,attachments{url,type,target{url}}"
DEFAULT_DAYS = 30

KEYWORDS = [
    "master", "master's degree", "master program", "masters",
    "master's programme", "master programme", "masters degree",
]

REGISTRATION_KEYWORDS = [
    "apply", "application", "register", "admission",
    "enroll", "enrol", "application-form",
]

DEADLINE_PATTERNS: list[tuple[re.Pattern, int]] = [
    (re.compile(r'\b(\d{2}[/-]\d{2}[/-]\d{4})\b'), 1),
    (re.compile(
        r'(?:deadline|closes?|due\s+date|apply\s+by|before)[:\s]+'
        r'(\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*'
        r'\s+\d{4})', re.IGNORECASE), 1),
    (re.compile(
        r'(\d{1,2}(?:st|nd|rd|th)?\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*'
        r'\s+\d{4})', re.IGNORECASE), 1),
    (re.compile(
        r'(?:deadline|closes?|due|apply\s+by)[:\s]+(\d{1,2}[/-]\d{1,2}[/-]\d{2,4})',
        re.IGNORECASE), 1),
]

SHEET_HEADERS = [
    "University Name", "Master Program", "Registration Link",
    "Deadline", "Post Link", "Timestamp", "Dedup Key",
]

STATE_FILE = ".last_run_state.json"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  [%(levelname)s]  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("master_scraper")


# ── Utility Helpers ──────────────────────────────────────────────────────────

def _extract_deadline(text: str) -> str:
    """Return the first deadline date found in *text* as ``YYYY-MM-DD``."""
    if not text:
        return ""
    for pattern, group_idx in DEADLINE_PATTERNS:
        match = pattern.search(text)
        if match:
            raw = match.group(group_idx).strip()
            try:
                dt = dateparser.parse(raw, fuzzy=True)
                if dt:
                    return dt.strftime("%Y-%m-%d")
            except (ValueError, OverflowError):
                continue
    return ""


def _extract_program_snippet(text: str) -> str:
    """Return a 120‑char snippet around the first keyword match."""
    if not text:
        return ""
    text_lower = text.lower()
    kw_index = -1
    matched_kw = ""
    for kw in KEYWORDS:
        idx = text_lower.find(kw.lower())
        if idx != -1 and (kw_index == -1 or idx < kw_index):
            kw_index = idx
            matched_kw = kw
    if kw_index == -1:
        return ""
    start = max(0, kw_index - 60)
    end = min(len(text), kw_index + len(matched_kw) + 60)
    snippet = text[start:end].strip()
    snippet = re.sub(r'\s+', ' ', snippet)
    if len(snippet) > 120:
        snippet = snippet[:117] + "..."
    return snippet


def _is_registration_url(url: str) -> bool:
    """Heuristic: does the URL look like a registration / application page?"""
    if not url:
        return False
    try:
        parsed = urlparse(url)
        if not parsed.netloc:
            return False
    except Exception:
        return False
    url_lower = url.lower()
    return any(kw in url_lower for kw in REGISTRATION_KEYWORDS)


def _normalize_url(url: str) -> str:
    if not url:
        return ""
    if url.startswith("//"):
        url = "https:" + url
    return url


def _make_dedup_key(*parts: str) -> str:
    return hashlib.md5(":".join(parts).encode("utf-8")).hexdigest()


# ── Facebook Graph API Client ────────────────────────────────────────────────


class FacebookClient:
    """Thin wrapper around the Facebook Graph API (v21.0)."""

    def __init__(self, access_token: str) -> None:
        self.token = access_token
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "MasterScraper/1.0"})

    # -----------------------------------------------------------------
    def _request(self, path: str, params: dict[str, Any] | None = None,
                 retries: int = 3) -> dict[str, Any]:
        """GET a Graph API endpoint with automatic rate‑limit back‑off."""
        url = f"{GRAPH_API_BASE}/{path.lstrip('/')}"
        p: dict[str, Any] = {"access_token": self.token}
        if params:
            p.update(params)

        for attempt in range(1, retries + 1):
            resp = self.session.get(url, params=p, timeout=30)
            data: dict[str, Any] = resp.json()

            error = data.get("error")
            if not error:
                return data

            code = error.get("code", 0)
            msg = error.get("message", "unknown error")
            subcode = error.get("error_subcode", 0)

            # Rate limiting or temporary issues
            if code in (4, 17, 613, 80000, 80004, 80006) or subcode == 2446079:
                wait = min(60 * attempt, 300)
                log.warning("Rate limited (code %s). Backing off %ds …", code, wait)
                time.sleep(wait)
                continue

            raise RuntimeError(f"Graph API error [{code}]: {msg}")

        raise RuntimeError(f"Exhausted {retries} retries for {url}")

    # -----------------------------------------------------------------
    def get_page_name(self, page_id: str) -> str:
        """Resolve a Facebook Page ID/username to its display name."""
        data = self._request(page_id, {"fields": "name"})
        return data.get("name", page_id)

    # -----------------------------------------------------------------
    def get_posts(self, page_id: str, since: str | None = None,
                  until: str | None = None) -> list[dict[str, Any]]:
        """Fetch all posts for *page_id* between *since* and *until*."""
        all_posts: list[dict[str, Any]] = []
        params: dict[str, Any] = {
            "fields": GRAPH_API_FIELDS,
            "limit": 100,
        }
        if since:
            params["since"] = since
        if until:
            params["until"] = until

        next_url: str | None = f"{page_id}/posts"
        params_sent = True

        while next_url:
            if params_sent:
                data = self._request(next_url, params)
            else:
                data = self._request(next_url)
            posts = data.get("data", [])
            all_posts.extend(posts)
            log.info("  Fetched %d post(s)  [total: %d]", len(posts), len(all_posts))

            paging = data.get("paging", {})
            next_url = paging.get("next")
            params_sent = False

            if len(all_posts) >= 2000:
                log.warning("Reached 2000‑post safety limit; stopping.")
                break

        return all_posts


# ── Registration‑Page Scraper ──────────────────────────────────────────────


class LinkScraper:
    """Scrape a registration / programme page for additional master titles."""

    PROGRAM_SELECTORS = [
        "h2", "h3", "h4",
        ".program-title", ".program-name",
        ".programme-title", ".programme-name",
        ".course-title", ".course-name",
        ".degree-title", ".degree-name",
        "[class*='program-title']", "[class*='program-name']",
        "[class*='course-title']", "[class*='degree-title']",
    ]

    def __init__(self, timeout: int = 15) -> None:
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml",
        })
        self.timeout = timeout

    # -----------------------------------------------------------------
    def scrape(self, url: str) -> list[str]:
        """Return a list of unique master programme names found on *url*."""
        programmes: list[str] = []
        try:
            resp = self.session.get(url, timeout=self.timeout)
            resp.raise_for_status()
            if "text/html" not in resp.headers.get("Content-Type", ""):
                return []
            soup = BeautifulSoup(resp.text, "lxml")

            for selector in self.PROGRAM_SELECTORS:
                for el in soup.select(selector):
                    text = el.get_text(strip=True)
                    if not text or len(text) > 200:
                        continue
                    text_lower = text.lower()
                    if any(kw in text_lower for kw in KEYWORDS) and text not in programmes:
                        programmes.append(text)
        except requests.RequestException as exc:
            log.warning("  Could not scrape %s — %s", url, exc)
        return programmes


# ── Google Sheets Client ─────────────────────────────────────────────────────


class SheetsClient:
    """Write rows to a Google Sheet (creates it if needed)."""

    SCOPES = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]

    def __init__(self, creds_json: str | dict[str, Any],
                 sheet_name: str) -> None:
        if isinstance(creds_json, str):
            creds_dict = json.loads(creds_json)
        else:
            creds_dict = creds_json
        creds = Credentials.from_service_account_info(creds_dict,
                                                      scopes=self.SCOPES)
        self.client = gspread.authorize(creds)
        self.sheet_name = sheet_name
        self.worksheet = self._ensure_sheet()

    # -----------------------------------------------------------------
    def _ensure_sheet(self) -> gspread.Worksheet:
        """Open or create the spreadsheet and the ``Data`` worksheet."""
        try:
            ss = self.client.open(self.sheet_name)
        except gspread.SpreadsheetNotFound:
            ss = self.client.create(self.sheet_name)
            log.info("Created new spreadsheet: '%s'", self.sheet_name)

        try:
            ws = ss.worksheet("Data")
        except gspread.WorksheetNotFound:
            ws = ss.add_worksheet("Data", rows=1000, cols=len(SHEET_HEADERS))
            ws.append_row(SHEET_HEADERS)
            log.info("Created worksheet 'Data' with headers")
        return ws

    # -----------------------------------------------------------------
    def get_existing_dedup_keys(self) -> set[str]:
        """Return all ``Dedup Key`` values already in the sheet."""
        try:
            records = self.worksheet.get_all_values()
        except Exception as exc:
            log.warning("Could not read sheet — %s", exc)
            return set()
        if len(records) <= 1:
            return set()
        header = records[0]
        try:
            col_idx = header.index("Dedup Key")
        except ValueError:
            return set()
        existing: set[str] = set()
        for row in records[1:]:
            if len(row) > col_idx and row[col_idx].strip():
                existing.add(row[col_idx].strip())
        return existing

    # -----------------------------------------------------------------
    def append_rows(self, rows: list[list[Any]]) -> None:
        """Append multiple rows; the Timestamp column is filled here."""
        if not rows:
            log.info("No new rows to append.")
            return
        now_iso = datetime.now(timezone.utc).isoformat()
        for row in rows:
            row.append(now_iso)
        self.worksheet.append_rows(rows, value_input_option="USER_ENTERED")
        log.info("Appended %d row(s) to '%s'", len(rows), self.sheet_name)


# ── Main Orchestrator ────────────────────────────────────────────────────────


class FacebookMasterScraper:
    """Orchestrate the full extraction pipeline."""

    def __init__(
        self,
        fb_token: str,
        page_id: str,
        sheet_name: str,
        google_creds: str | dict[str, Any],
        days: int = DEFAULT_DAYS,
        incremental: bool = False,
        scrape_links: bool = True,
    ) -> None:
        self.fb = FacebookClient(fb_token)
        self.page_id = page_id
        self.sheets = SheetsClient(google_creds, sheet_name)
        self.days = days
        self.incremental = incremental
        self.scrape_links = scrape_links
        self.link_scraper = LinkScraper()

        self.page_name: str = ""
        self.stats: dict[str, int] = {
            "fetched": 0,
            "matched": 0,
            "new": 0,
            "duplicates": 0,
            "scraped_programs": 0,
            "errors": 0,
        }

    # -----------------------------------------------------------------
    def run(self) -> None:
        """Execute the full pipeline."""
        start = time.time()
        log.info("─" * 55)
        log.info("Starting extraction for page:  %s", self.page_id)

        self.page_name = self.fb.get_page_name(self.page_id)
        log.info("Page display name:             %s", self.page_name)

        since, until = self._resolve_date_range()
        log.info("Date range:                    %s  →  %s", since, until)

        posts = self.fb.get_posts(self.page_id, since=since, until=until)
        self.stats["fetched"] = len(posts)
        log.info("Total posts retrieved:         %d", len(posts))

        existing_keys = self.sheets.get_existing_dedup_keys()
        log.info("Existing entries in sheet:     %d rows", len(existing_keys))

        new_rows: list[list[Any]] = []
        for post in posts:
            try:
                rows = self._process_post(post, existing_keys)
                new_rows.extend(rows)
            except Exception as exc:
                self.stats["errors"] += 1
                log.warning("Error processing post %s — %s",
                            post.get("id", "?"), exc)

        if new_rows:
            self.sheets.append_rows(new_rows)
        else:
            log.info("Nothing new to append.")

        self._save_state()
        self._print_summary(time.time() - start)

    # -----------------------------------------------------------------
    def _resolve_date_range(self) -> tuple[str, str]:
        now = datetime.now(timezone.utc)
        if self.incremental:
            since = self._load_last_run()
        else:
            since = now - timedelta(days=self.days)
        return since.isoformat(), now.isoformat()

    # -----------------------------------------------------------------
    def _load_last_run(self) -> datetime:
        try:
            with open(STATE_FILE, "r") as f:
                state = json.load(f)
            if state.get("page_id") == self.page_id:
                dt = dateparser.parse(state["last_run"])
                if dt:
                    log.info("Incremental: last run was %s", dt.isoformat())
                    return dt
        except (FileNotFoundError, json.JSONDecodeError, KeyError):
            pass
        log.info("No prior state; using last %d days.", self.days)
        return datetime.now(timezone.utc) - timedelta(days=self.days)

    # -----------------------------------------------------------------
    def _save_state(self) -> None:
        state = {
            "last_run": datetime.now(timezone.utc).isoformat(),
            "page_id": self.page_id,
        }
        with open(STATE_FILE, "w") as f:
            json.dump(state, f, indent=2)
        log.info("Saved state to %s", STATE_FILE)

    # -----------------------------------------------------------------
    def _process_post(self, post: dict[str, Any],
                      existing_keys: set[str]) -> list[list[Any]]:
        """
        Inspect a single post, return rows ready for the sheet.

        *existing_keys* is mutated in place to prevent duplicates within
        the same run (in‑memory dedup across multiple posts).
        """
        self.stats["matched"] += 1
        post_id: str = post.get("id", "")
        message: str = post.get("message", "") or ""
        permalink: str = post.get("permalink_url", "") or ""
        _ = post.get("created_time", "")

        deadline = _extract_deadline(message)
        reg_urls = self._find_registration_urls(post)
        program_snippet = _extract_program_snippet(message)

        rows: list[list[Any]] = []

        # ── row from the post itself ────────────────────────────
        if program_snippet:
            key = _make_dedup_key(post_id, program_snippet)
            if key not in existing_keys:
                existing_keys.add(key)
                rows.append([
                    self.page_name,
                    program_snippet,
                    "; ".join(reg_urls) if reg_urls else "",
                    deadline,
                    permalink,
                    "",  # Timestamp — filled by SheetClient.append_rows
                    key,
                ])
                self.stats["new"] += 1
            else:
                self.stats["duplicates"] += 1

        # ── scrape registration links (enabled by default) ──────
        if self.scrape_links and reg_urls:
            for url in reg_urls:
                try:
                    extra = self.link_scraper.scrape(url)
                except Exception:
                    extra = []
                for prog in extra:
                    key = _make_dedup_key("scraped", post_id, prog)
                    if key in existing_keys:
                        continue
                    existing_keys.add(key)
                    rows.append([
                        self.page_name,
                        prog,
                        url,
                        "",  # deadline unknown from scraped page
                        permalink,
                        "",
                        key,
                    ])
                    self.stats["scraped_programs"] += 1

        return rows

    # -----------------------------------------------------------------
    @staticmethod
    def _find_registration_urls(post: dict[str, Any]) -> list[str]:
        """Collect registration‑looking URLs from post text + attachments."""
        urls: list[str] = []
        message = post.get("message", "") or ""

        # URL regex (captures URLs up to common terminators)
        for m in re.finditer(r'https?://[^\s<>"\'()]+', message):
            u = _normalize_url(m.group(0))
            if _is_registration_url(u) and u not in urls:
                urls.append(u)

        # Attachments (shared links, photo links, etc.)
        attachments = post.get("attachments", {}).get("data", [])
        for att in attachments:
            for field in ("url",):
                raw = att.get(field, "") or ""
                target = att.get("target", {}) or {}
                candidates = [raw, target.get("url", "")]
                for c in candidates:
                    u = _normalize_url(c)
                    if u and _is_registration_url(u) and u not in urls:
                        urls.append(u)
        return urls

    # -----------------------------------------------------------------
    def _print_summary(self, elapsed: float) -> None:
        log.info("─" * 55)
        log.info("  SUMMARY")
        log.info("─" * 55)
        log.info("  Page:                %s", self.page_name)
        log.info("  Posts fetched:       %d", self.stats["fetched"])
        log.info("  Keyword matches:     %d", self.stats["matched"])
        log.info("  New rows:            %d", self.stats["new"])
        log.info("  Duplicates skipped:  %d", self.stats["duplicates"])
        log.info("  Extra from scraping: %d", self.stats["scraped_programs"])
        if self.stats["errors"]:
            log.info("  Errors:              %d", self.stats["errors"])
        log.info("  Elapsed:             %.1f s", elapsed)
        log.info("─" * 55)


# ── CLI Entry Point ──────────────────────────────────────────────────────────


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=(
            "Extract master's degree announcements from a Facebook Page "
            "and store them in Google Sheets."
        ),
    )
    p.add_argument("--page", required=True,
                   help="Facebook Page ID or username (e.g. UniExamplePage)")
    p.add_argument("--token",
                   help="Facebook User Access Token (inline)")
    p.add_argument("--token-file",
                   default="credentials/facebook_token.txt",
                   help="Path to file containing the FB token")
    p.add_argument("--google-sheet", required=True,
                   help="Name of the Google Sheet to write to")
    p.add_argument(
        "--google-creds",
        default="credentials/google_sheets_creds.json",
        help="Path to Google service‑account JSON file, or the JSON string")
    p.add_argument("--days", type=int, default=DEFAULT_DAYS,
                   help=f"Days to look back (default: {DEFAULT_DAYS})")
    p.add_argument("--incremental", action="store_true",
                   help="Start from the last successful run instead of --days")
    p.add_argument("--no-scrape", action="store_true",
                   help="Skip scraping registration links for extra programs")
    p.add_argument("--verbose", "-v", action="store_true",
                   help="Enable debug‑level logging")
    return p.parse_args()


def _resolve_fb_token(args: argparse.Namespace) -> str:
    """Return the FB token from —token, —token-file, or env var."""
    if args.token:
        return args.token
    path = args.token_file or os.environ.get("FB_ACCESS_TOKEN_FILE",
                                             "credentials/facebook_token.txt")
    try:
        with open(path, "r") as f:
            return f.read().strip()
    except FileNotFoundError:
        pass
    env_token = os.environ.get("FB_ACCESS_TOKEN", "")
    if env_token:
        return env_token
    log.error(
        "No Facebook token found. Provide --token, --token-file, "
        "or set the FB_ACCESS_TOKEN environment variable."
    )
    sys.exit(1)


def _resolve_google_creds(
    args: argparse.Namespace,
) -> str | dict[str, Any]:
    """Return parsed Google credentials from args or env var."""
    raw = args.google_creds or os.environ.get("GOOGLE_SHEETS_CREDENTIALS", "")
    if not raw:
        log.error(
            "No Google credentials. Provide --google-creds or set "
            "the GOOGLE_SHEETS_CREDENTIALS environment variable."
        )
        sys.exit(1)

    # If it's a file path, read it.
    if os.path.isfile(raw):
        with open(raw, "r") as f:
            return json.load(f)

    # Otherwise try to parse it as JSON.
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        log.error("--google-creds is neither a valid file path nor valid JSON.")
        sys.exit(1)


def main() -> None:
    args = _parse_args()
    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    fb_token = _resolve_fb_token(args)
    google_creds = _resolve_google_creds(args)

    scraper = FacebookMasterScraper(
        fb_token=fb_token,
        page_id=args.page,
        sheet_name=args.google_sheet,
        google_creds=google_creds,
        days=args.days,
        incremental=args.incremental,
        scrape_links=not args.no_scrape,
    )
    try:
        scraper.run()
    except Exception:
        log.exception("Fatal error — aborting.")
        sys.exit(1)


if __name__ == "__main__":
    main()
