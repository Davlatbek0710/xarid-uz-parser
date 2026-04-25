"""
xarid.uzex.uz — API-based scraper
==================================
STEP 1  (auto-discovery): Launches a headless Chromium once, intercepts every
         XHR / fetch the page makes, and dumps them to `discovered_apis.json`.
STEP 2  (replay):         Replays those captured calls with `requests`, parses
         each JSON response, and saves structured data to CSV + JSON.

Install:
    pip install playwright requests pandas
    playwright install chromium
"""

from __future__ import annotations

import json
import time
import re
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
import pandas as pd
from playwright.sync_api import sync_playwright, Request, Response

# ─── CONFIG ──────────────────────────────────────────────────────────────────

BASE_URL            = "https://xarid.uzex.uz/home"
DISCOVERY_FILE      = "discovered_apis.json"
OUTPUT_JSON         = "uzex_api_data.json"
OUTPUT_CSV_PREFIX   = "uzex"
HEADLESS            = True
SCROLL_STEPS        = 8
SCROLL_PAUSE        = 1.5
WAIT_AFTER_LOAD     = 5          # seconds after networkidle

# Known / guessed API base — filled automatically from discovered calls
API_BASE: str | None = None

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept":          "application/json, text/plain, */*",
    "Accept-Language": "uz-UZ,uz;q=0.9,ru;q=0.8,en;q=0.7",
    "Referer":         "https://xarid.uzex.uz/",
    "Origin":          "https://xarid.uzex.uz",
})


# ─── STEP 1: DISCOVERY ───────────────────────────────────────────────────────

def discover_api_calls() -> list[dict]:
    """
    Open the page in headless Chromium, capture every XHR / fetch call
    that returns JSON, and return a deduplicated list of call descriptors.
    """
    captured: list[dict] = []
    seen_urls: set[str] = set()

    def on_response(response: Response) -> None:
        url  = response.url
        ct   = response.headers.get("content-type", "")
        method = response.request.method

        # Only capture JSON responses from the same domain or its APIs
        if "json" not in ct:
            return
        parsed = urlparse(url)
        if "uzex.uz" not in parsed.netloc and "xarid" not in parsed.netloc:
            return
        if url in seen_urls:
            return
        seen_urls.add(url)

        # Capture request headers (useful for Auth tokens, cookies, etc.)
        req_headers = dict(response.request.headers)
        # Capture POST body if present
        post_data: Any = None
        try:
            raw = response.request.post_data
            if raw:
                try:
                    post_data = json.loads(raw)
                except Exception:
                    post_data = raw
        except Exception:
            pass

        # Capture a preview of the response body
        try:
            body = response.json()
            preview = str(body)[:400]
        except Exception:
            body    = None
            preview = "(parse error)"

        captured.append({
            "method":      method,
            "url":         url,
            "path":        parsed.path,
            "query":       parsed.query,
            "req_headers": req_headers,
            "post_data":   post_data,
            "status":      response.status,
            "preview":     preview,
        })
        print(f"  [captured] {method} {url}")

    print(f"\n{'─'*60}")
    print("STEP 1 — Discovering API calls …")
    print(f"{'─'*60}")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=HEADLESS)
        context = browser.new_context(
            locale="uz-UZ",
            viewport={"width": 1440, "height": 900},
        )
        page = context.new_page()
        page.on("response", on_response)

        print(f"  Opening {BASE_URL}")
        try:
            page.goto(BASE_URL, wait_until="networkidle", timeout=40_000)
        except Exception:
            page.goto(BASE_URL, wait_until="domcontentloaded", timeout=40_000)

        print(f"  Waiting {WAIT_AFTER_LOAD}s for JS …")
        time.sleep(WAIT_AFTER_LOAD)

        # Scroll to trigger lazy-loaded sections / pagination pre-fetches
        print("  Scrolling to trigger lazy loads …")
        for i in range(1, SCROLL_STEPS + 1):
            page.evaluate(
                f"window.scrollTo(0, document.body.scrollHeight * {i}/{SCROLL_STEPS})"
            )
            time.sleep(SCROLL_PAUSE)

        # Click common tab/section labels that may trigger additional API calls
        for selector in [
            "[class*='tab']", "[class*='nav-item']",
            "[class*='filter']", "[class*='category']",
        ]:
            try:
                items = page.query_selector_all(selector)
                for el in items[:4]:       # at most 4 clicks per selector
                    el.click(timeout=1000)
                    time.sleep(1)
            except Exception:
                pass

        time.sleep(2)
        browser.close()

    print(f"\n  → {len(captured)} unique JSON endpoints captured")
    Path(DISCOVERY_FILE).write_text(
        json.dumps(captured, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"  → Saved to {DISCOVERY_FILE}")
    return captured


# ─── STEP 2: REPLAY + STRUCTURED PARSING ─────────────────────────────────────

class UzexApiClient:
    """
    Thin wrapper around requests.Session that replays captured API calls
    and exposes named methods for each data section.
    """

    def __init__(self, api_calls: list[dict]) -> None:
        self.calls = api_calls
        self._index_calls()

    # ── internal helpers ────────────────────────────────────────────────────

    def _index_calls(self) -> None:
        """Build a path→call lookup for fast retrieval."""
        self.by_path: dict[str, dict] = {}
        for call in self.calls:
            self.by_path[call["path"]] = call

        # Derive API base URL from the first captured call
        global API_BASE
        if self.calls and API_BASE is None:
            first = self.calls[0]["url"]
            parsed = urlparse(first)
            # API base is scheme + netloc (+ /api prefix if present)
            m = re.match(r"(https?://[^/]+(?:/api(?:/v\d+)?)?)", first)
            API_BASE = m.group(1) if m else f"{parsed.scheme}://{parsed.netloc}"
            print(f"  API base detected: {API_BASE}")

    def _replay(self, call: dict) -> Any:
        """Replay a single captured API call and return parsed JSON."""
        url     = call["url"]
        method  = call.get("method", "GET").upper()
        headers = {
            k: v for k, v in call.get("req_headers", {}).items()
            if k.lower() not in ("host", "content-length")
        }
        SESSION.headers.update(headers)

        try:
            if method == "GET":
                r = SESSION.get(url, timeout=20)
            else:
                r = SESSION.request(
                    method, url,
                    json=call.get("post_data"),
                    timeout=20,
                )
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            print(f"    [!] {method} {url} → {exc}")
            return None

    def _get_or_fetch(self, path_fragment: str, fallback_url: str | None = None) -> Any:
        """
        Find a captured call whose path contains `path_fragment`
        and replay it; if not found, attempt a direct GET to fallback_url.
        """
        for path, call in self.by_path.items():
            if path_fragment in path:
                print(f"  Replaying captured call: {call['method']} {call['url']}")
                return self._replay(call)

        if fallback_url:
            print(f"  No captured call for '{path_fragment}', trying: {fallback_url}")
            try:
                r = SESSION.get(fallback_url, timeout=20)
                r.raise_for_status()
                return r.json()
            except Exception as exc:
                print(f"    [!] {fallback_url} → {exc}")
        return None

    # ── paginated fetcher ────────────────────────────────────────────────────

    def _fetch_all_pages(
        self,
        base_url: str,
        page_param: str = "page",
        size_param: str = "size",
        page_size: int = 20,
        data_key: str | None = None,
        total_key: str | None = None,
        max_pages: int = 10,
    ) -> list[dict]:
        """
        Auto-paginate a list endpoint. Tries common response shapes:
          { data: [...], total: N }
          { content: [...], totalElements: N }
          { result: { list: [...], total: N } }
          [ ... ]  (plain array)
        """
        all_items: list[dict] = []

        for page_no in range(0, max_pages):
            url = f"{base_url}?{page_param}={page_no}&{size_param}={page_size}"
            print(f"    page {page_no}: GET {url}")
            try:
                r = SESSION.get(url, timeout=20)
                r.raise_for_status()
                body = r.json()
            except Exception as exc:
                print(f"      [!] {exc}")
                break

            items = _extract_list(body, data_key)
            if not items:
                break
            all_items.extend(items)
            print(f"      → {len(items)} items (total so far: {len(all_items)})")

            # Stop if we got fewer items than page_size (last page)
            if len(items) < page_size:
                break

            # Stop if we've reached the declared total
            total = _extract_total(body, total_key)
            if total and len(all_items) >= total:
                break

        return all_items

    # ── public section fetchers ──────────────────────────────────────────────

    def get_statistics(self) -> dict:
        """Home-page summary stats (total tenders, amounts, etc.)."""
        candidates = [
            ("statistic",    f"{API_BASE}/statistic"),
            ("statistics",   f"{API_BASE}/statistics"),
            ("home",         f"{API_BASE}/home"),
            ("dashboard",    f"{API_BASE}/dashboard"),
            ("summary",      f"{API_BASE}/summary"),
        ]
        for fragment, fallback in candidates:
            data = self._get_or_fetch(fragment, fallback)
            if data:
                return data
        return {}

    def get_tenders(self, max_pages: int = 5) -> list[dict]:
        """Procurement lots / tender announcements."""
        # First try to find the URL from captured calls
        base = self._find_list_base(["tender", "lot", "xarid", "purchase", "procurement"])
        if not base:
            # Guess common paths
            for path in ["/api/v1/tender/list", "/api/tender", "/api/v1/lot/list",
                         "/api/v1/purchase/list", "/api/lots"]:
                base = f"https://xarid.uzex.uz{path}"
                break

        return self._fetch_all_pages(base, max_pages=max_pages)

    def get_news(self, max_pages: int = 3) -> list[dict]:
        """News and announcements."""
        base = self._find_list_base(["news", "yangilik", "announce", "article"])
        if not base:
            base = "https://xarid.uzex.uz/api/v1/news/list"

        return self._fetch_all_pages(base, max_pages=max_pages)

    def get_categories(self) -> list[dict]:
        """Product / service categories."""
        data = self._get_or_fetch(
            "categor",
            f"https://xarid.uzex.uz/api/v1/category/list"
        )
        return _extract_list(data) if data else []

    def get_regions(self) -> list[dict]:
        """Administrative regions."""
        data = self._get_or_fetch(
            "region",
            f"https://xarid.uzex.uz/api/v1/region/list"
        )
        return _extract_list(data) if data else []

    def get_organizations(self, max_pages: int = 3) -> list[dict]:
        """Purchasing organizations / customers."""
        base = self._find_list_base(["organ", "customer", "buyurtm", "company"])
        if not base:
            base = "https://xarid.uzex.uz/api/v1/organization/list"
        return self._fetch_all_pages(base, max_pages=max_pages)

    # ── helper ───────────────────────────────────────────────────────────────

    def _find_list_base(self, keywords: list[str]) -> str | None:
        """Find the base URL of a list endpoint from captured calls."""
        for path, call in self.by_path.items():
            for kw in keywords:
                if kw in path.lower():
                    # Strip query params → just the path
                    url = call["url"].split("?")[0]
                    return url
        return None


# ─── UTILITY FUNCTIONS ────────────────────────────────────────────────────────

def _extract_list(data: Any, hint_key: str | None = None) -> list[dict]:
    """
    Try multiple common response envelope shapes and return the list inside.
    """
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return []

    # If caller gave us a hint
    if hint_key and hint_key in data:
        v = data[hint_key]
        return v if isinstance(v, list) else []

    # Common envelope patterns
    for key in ["data", "content", "items", "result", "list",
                "results", "records", "rows", "payload", "body"]:
        v = data.get(key)
        if isinstance(v, list):
            return v
        if isinstance(v, dict):
            # nested: { result: { list: [...] } }
            for inner in ["list", "items", "data", "content"]:
                if isinstance(v.get(inner), list):
                    return v[inner]
    return []


def _extract_total(data: Any, hint_key: str | None = None) -> int | None:
    if not isinstance(data, dict):
        return None
    if hint_key and hint_key in data:
        return int(data[hint_key])
    for key in ["total", "totalElements", "totalCount", "count",
                "total_count", "totalItems", "recordsTotal"]:
        v = data.get(key)
        if v is not None:
            return int(v)
    return None


# ─── SAVE RESULTS ─────────────────────────────────────────────────────────────

def save_results(all_data: dict) -> None:
    # Full JSON dump
    Path(OUTPUT_JSON).write_text(
        json.dumps(all_data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\n[✓] {OUTPUT_JSON}")

    # Individual CSVs
    for section, rows in all_data.items():
        if not rows:
            continue
        path = f"{OUTPUT_CSV_PREFIX}_{section}.csv"
        try:
            if isinstance(rows, list) and rows:
                df = pd.json_normalize(rows)
            elif isinstance(rows, dict):
                df = pd.json_normalize([rows])
            else:
                continue
            df.to_csv(path, index=False, encoding="utf-8-sig")
            print(f"[✓] {path}  ({len(df)} rows, {len(df.columns)} cols)")
        except Exception as exc:
            print(f"[!] Could not save {section}: {exc}")


# ─── MAIN ────────────────────────────────────────────────────────────────────

def main() -> None:
    # ── Step 1: discover (or reuse cached) ────────────────────────────────
    disc_path = Path(DISCOVERY_FILE)
    if disc_path.exists():
        print(f"\n[*] Reusing cached discovery from {DISCOVERY_FILE}")
        print("    (delete the file to re-run browser discovery)")
        api_calls = json.loads(disc_path.read_text(encoding="utf-8"))
    else:
        api_calls = discover_api_calls()

    # ── Step 2: replay via requests ───────────────────────────────────────
    print(f"\n{'─'*60}")
    print("STEP 2 — Fetching data via API calls …")
    print(f"{'─'*60}")

    client = UzexApiClient(api_calls)

    all_data: dict[str, Any] = {}

    print("\n[1/6] Statistics")
    all_data["statistics"] = client.get_statistics()

    print("\n[2/6] Tenders")
    all_data["tenders"] = client.get_tenders(max_pages=5)

    print("\n[3/6] News")
    all_data["news"] = client.get_news(max_pages=3)

    print("\n[4/6] Categories")
    all_data["categories"] = client.get_categories()

    print("\n[5/6] Regions")
    all_data["regions"] = client.get_regions()

    print("\n[6/6] Organizations")
    all_data["organizations"] = client.get_organizations(max_pages=3)

    # ── Step 3: save ──────────────────────────────────────────────────────
    print(f"\n{'─'*60}")
    print("STEP 3 — Saving results …")
    print(f"{'─'*60}")
    save_results(all_data)

    print("\n── SUMMARY ──────────────────────────────────────────────")
    for section, data in all_data.items():
        n = len(data) if isinstance(data, list) else (1 if data else 0)
        print(f"  {section:20} {n:>6} {'items' if isinstance(data, list) else 'fields'}")
    print("\nDone ✓")


if __name__ == "__main__":
    main()