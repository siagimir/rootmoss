#!/usr/bin/env python3
"""Fetch a page with browser-like headers; retry UA profiles when bot-walled.

Stdlib only: needs no curl, node, or third-party packages.

Usage:
  fetch_page.py URL                  # extracted plain text to stdout
  fetch_page.py URL --html           # raw HTML to stdout
  fetch_page.py URL --out FILE       # save raw HTML
  fetch_page.py URL --product        # title / price / availability
  fetch_page.py URL --json           # machine-readable result

Exit codes: 0 ok, 2 blocked by bot wall, 1 network/other error.
"""

import argparse
import gzip
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# Ordered by observed success; first profile that returns a real page wins.
PROFILES = [
    (
        "firefox-win",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) "
        "Gecko/20100101 Firefox/133.0",
    ),
    (
        "safari-mac",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 "
        "Safari/605.1.15",
    ),
    (
        "chrome-win",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 "
        "Safari/537.36",
    ),
    ("python-urllib", ""),
]

LANG_BY_TLD = {
    "de": "de-DE,de;q=0.9,en;q=0.7",
    "at": "de-AT,de;q=0.9,en;q=0.7",
    "es": "es-ES,es;q=0.9,en;q=0.7",
    "it": "it-IT,it;q=0.9,en;q=0.7",
    "fr": "fr-FR,fr;q=0.9,en;q=0.7",
    "co.uk": "en-GB,en;q=0.9",
    "com": "en-US,en;q=0.9",
    "cz": "cs-CZ,cs;q=0.9,en;q=0.7",
}

WALL_MARKERS = (
    "api-services-support@amazon.com",
    "validatecaptcha",
    "/errors/validateCaptcha",
    "enter the characters you see below",
    "type the characters you see in this image",
)


def accept_language(url: str) -> str:
    host = urllib.parse.urlsplit(url).hostname or ""
    if host.endswith("co.uk"):
        return LANG_BY_TLD["co.uk"]
    tld = host.rsplit(".", 1)[-1]
    return LANG_BY_TLD.get(tld, "en-US,en;q=0.9")


def looks_walled(status: int, body: str) -> bool:
    if status in (403, 429, 503):
        return True
    low = body.lower()
    if any(m.lower() in low for m in WALL_MARKERS):
        return True
    # Amazon soft-block: tiny page with no product markup.
    if status == 200 and len(body) < 60_000:
        title = re.search(r"<title[^>]*>(.*?)</title>", body, re.S)
        name = title.group(1).strip() if title else ""
        if name in {"Amazon.de", "Amazon.es", "Amazon.com", "Amazon.it",
                    "Amazon.fr", "Amazon.co.uk"} and "productTitle" not in body:
            return True
    return False


def fetch(url: str, timeout: int = 30):
    """Try profiles in order; return (profile, status, body) or raise."""
    last = None
    for idx, (name, ua) in enumerate(PROFILES):
        req = urllib.request.Request(url)
        if ua:
            req.add_header("User-Agent", ua)
        req.add_header("Accept-Language", accept_language(url))
        req.add_header(
            "Accept",
            "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                body = raw.decode("utf-8", "replace")
                status = resp.status
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            status = exc.code
        except Exception as exc:  # network, DNS, timeout
            last = exc
            if idx < len(PROFILES) - 1:
                time.sleep(1.5)
            continue
        if not looks_walled(status, body):
            return name, status, body
        last = RuntimeError(f"{name}: HTTP {status} (bot wall)")
        if idx < len(PROFILES) - 1:
            time.sleep(1.5)  # be polite; rapid retries invite rate limits
    raise last or RuntimeError("all profiles failed")


def to_text(html: str) -> str:
    html = re.sub(
        r"(?is)<(script|style|noscript|svg|template)[^>]*>.*?</\1>", " ", html
    )
    html = re.sub(r"(?is)<!--.*?-->", " ", html)
    html = re.sub(r"(?is)<br\s*/?>", "\n", html)
    html = re.sub(r"(?is)</(p|div|li|tr|h[1-6]|section)>", "\n", html)
    text = re.sub(r"(?s)<[^>]+>", " ", html)
    text = (
        text.replace("&nbsp;", " ")
        .replace("&amp;", "&")
        .replace("&quot;", '"')
        .replace("&#39;", "'")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
    )
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def first(patterns, body, flags=re.S):
    for pat in patterns:
        for m in re.finditer(pat, body, flags):
            chunk = m.group(1) if m.groups() else m.group(0)
            value = re.sub(r"\s+", " ", to_text(chunk)).strip()
            if value:
                return value
    return ""


def price_of(html: str) -> str:
    # Prefer the featured "buy box" price, skipping whitespace placeholders.
    m = re.search(r'id="corePriceDisplay[^"]*"', html)
    scopes = []
    if m:
        scopes.append(html[m.start():m.start() + 8000])
    scopes.append(html)
    for scope in scopes:
        for mm in re.finditer(r'class="a-offscreen">([^<]{1,40})<', scope):
            value = mm.group(1).strip()
            if value:
                return value
    return ""


def offer_text(html: str, marker: str) -> str:
    i = html.find(marker)
    if i < 0:
        return ""
    chunk = html[i:i + 6000]
    m = re.search(
        r'offer-display-feature-text-message[^>]*>(.*?)</span>', chunk, re.S
    )
    if not m:
        return ""
    return re.sub(r"\s+", " ", to_text(m.group(1))).strip()


def product_facts(html: str) -> dict:
    return {
        "title": first(
            [r'id="productTitle"[^>]*>(.*?)</span>',
             r"<title[^>]*>(.*?)</title>"],
            html,
        ),
        "price": price_of(html),
        "availability": first(
            [r'id="availability".*?<span[^>]*>(.*?)</span>'], html
        ),
        "ships_from": offer_text(html, 'fulfillerInfoFeature_feature_div'),
        "sold_by": offer_text(html, 'merchantInfoFeature_feature_div'),
        "size_bytes": len(html),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("url")
    ap.add_argument("--html", action="store_true", help="print raw HTML")
    ap.add_argument("--out", help="write raw HTML to file")
    ap.add_argument("--product", action="store_true", help="title/price/stock")
    ap.add_argument("--json", action="store_true", help="JSON result")
    ap.add_argument("--timeout", type=int, default=30)
    args = ap.parse_args()

    try:
        profile, status, body = fetch(args.url, args.timeout)
    except Exception as exc:
        print(f"BLOCKED/ERROR: {exc}", file=sys.stderr)
        return 2

    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(body)

    if status >= 400:
        print(f"HTTP {status} from {args.url}", file=sys.stderr)
        return 1

    facts = product_facts(body) if args.product else {}
    result = {
        "url": args.url,
        "status": status,
        "profile": profile,
        "bytes": len(body),
        **facts,
    }

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.product:
        print("\n".join(f"{k}: {v}" for k, v in result.items()))
    elif args.html:
        print(body)
    else:
        print(to_text(body))
    return 0


if __name__ == "__main__":
    sys.exit(main())
