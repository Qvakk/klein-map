"""
KleinMap backend – uses Playwright (real browser) to scrape Kleinanzeigen,
then geocodes locations via Nominatim (OpenStreetMap).

Usage:
    pip install -r requirements.txt
    playwright install chromium
    python server.py
Then open  http://localhost:5000
"""

import json
import logging
import re
import time

import requests
from bs4 import BeautifulSoup
from flask import Flask, Response, jsonify, request, send_file, stream_with_context
from flask_cors import CORS
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
log = logging.getLogger("kleinmap")

app = Flask(__name__)
CORS(app)

NOMINATIM_HEADERS = {"User-Agent": "KleinMap/1.0 (open-source viewer)"}
_geocache: dict[str, tuple[float | None, float | None]] = {}


# ── Geocoding ─────────────────────────────────────────────────────────────────
def normalise_location(raw: str) -> str:
    part = re.split(r"[·|,]", raw)[0].strip()
    part = re.sub(r"\b\d{5}\b", "", part).strip()
    return part


def geocode(location_raw: str) -> tuple[float | None, float | None]:
    city = normalise_location(location_raw)
    if not city:
        return None, None
    key = city.lower()
    if key in _geocache:
        return _geocache[key]
    try:
        resp = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": f"{city}, Germany", "format": "json", "limit": 1, "countrycodes": "de"},
            headers=NOMINATIM_HEADERS,
            timeout=6,
        )
        resp.raise_for_status()
        data = resp.json()
        if data:
            lat, lng = float(data[0]["lat"]), float(data[0]["lon"])
            _geocache[key] = (lat, lng)
            time.sleep(1.1)  # Nominatim rate limit: 1 req/s
            return lat, lng
    except Exception as exc:
        log.warning("Geocode error for '%s': %s", city, exc)
    _geocache[key] = (None, None)
    return None, None


# ── HTML parser helpers ─────────────────────────────────────────────────────────
def _text(el) -> str:
    return el.get_text(strip=True) if el else ""


BASE_URL = "https://www.kleinanzeigen.de"


def parse_article(article) -> dict | None:
    # ── title ──────────────────────────────────────────────────────────────
    title_el = article.select_one("a.ellipsis") or article.select_one("h2 a")
    if not title_el:
        return None
    title = _text(title_el)
    if not title:
        return None

    # ── price ──────────────────────────────────────────────────────────────
    price = _text(article.select_one(".aditem-main--middle--price-shipping--price"))

    # ── location ───────────────────────────────────────────────────────────
    # Format: "59063 Hamm" — strip leading postal code
    location_raw = _text(article.select_one(".aditem-main--top--left"))
    location = re.sub(r"^\d{4,5}\s*", "", location_raw).strip()

    # ── date ───────────────────────────────────────────────────────────────
    date_str = _text(article.select_one(".aditem-main--top--right"))

    # ── image ──────────────────────────────────────────────────────────────
    # Use srcset thumbnail (35.AUTO) and upgrade to a larger size (59.AUTO)
    image = ""
    img = article.select_one(".aditem-image img")
    if img:
        raw = img.get("src") or img.get("srcset", "").split()[0]
        if raw and "placeholder" not in raw and raw != "#":
            # Upgrade tiny $_2.AUTO thumbnail to larger $_59.AUTO crop
            image = re.sub(r"\$_\d+\.AUTO", "$_59.AUTO", raw)
            if image.startswith("//"):
                image = "https:" + image

    # ── link ───────────────────────────────────────────────────────────────
    href = article.get("data-href", "")
    if not href:
        a = article.select_one("a[href*='/s-anzeige/']")
        href = a.get("href", "") if a else ""
    link = (BASE_URL + href) if href.startswith("/") else href

    # ── description ────────────────────────────────────────────────────────
    description = _text(article.select_one(".aditem-main--middle--description"))

    return {
        "title": title,
        "price": price,
        "location": location,
        "date": date_str,
        "image": image,
        "link": link,
        "description": description,
    }


# ── Playwright scraper ────────────────────────────────────────────────────────
LISTING_SEL = "article.aditem, article[data-adid]"


def scrape_kleinanzeigen(query: str, max_results: int = 25) -> list[dict]:
    # URL format confirmed from live page: https://www.kleinanzeigen.de/s-ecoflow/k0
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", query.strip()).strip("-").lower()
    url = f"https://www.kleinanzeigen.de/s-{slug}/k0"
    log.info("Playwright fetching: %s", url)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, args=["--no-sandbox"])
        ctx = browser.new_context(
            locale="de-DE",
            viewport={"width": 1366, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
        )
        page = ctx.new_page()

        # Navigate directly to search — consent banner loads as overlay,
        # articles render beneath it (confirmed from live HTML inspection)
        page.goto(url, wait_until="domcontentloaded", timeout=30_000)

        # Wait for article elements
        try:
            page.wait_for_selector(LISTING_SEL, timeout=15_000)
        except PWTimeout:
            log.warning("Listing selector timed out, parsing whatever loaded")

        # Scroll halfway to ensure lazy images are resolved
        page.evaluate("window.scrollTo(0, document.body.scrollHeight / 2)")
        page.wait_for_timeout(800)

        html = page.content()
        browser.close()

    log.info("HTML size: %d bytes", len(html))
    soup = BeautifulSoup(html, "lxml")
    articles = soup.select("article.aditem") or soup.select("article[data-adid]")
    log.info("Articles found: %d", len(articles))

    items = []
    for art in articles[:max_results]:
        try:
            item = parse_article(art)
            if item:
                items.append(item)
        except Exception as exc:
            log.debug("parse error: %s", exc)

    return items


# ── Routes ────────────────────────────────────────────────────────────────────
@app.route("/")
def root():
    return send_file("index.html")


@app.route("/api/search-stream")
def api_search_stream():
    """SSE endpoint: streams each item as it is geocoded so the UI updates progressively."""
    query = request.args.get("q", "").strip()
    if not query:
        return jsonify({"error": "Missing query parameter 'q'"}), 400

    def generate():
        try:
            items = scrape_kleinanzeigen(query)
        except Exception as exc:
            log.error("Scrape error: %s", exc, exc_info=True)
            yield f"data: {json.dumps({'type': 'error', 'error': str(exc)})}\n\n"
            return

        yield f"data: {json.dumps({'type': 'total', 'total': len(items)})}\n\n"

        for item in items:
            lat, lng = geocode(item.get("location", ""))
            item["lat"] = lat
            item["lng"] = lng
            yield f"data: {json.dumps({'type': 'item', 'item': item})}\n\n"

        yield f"data: {json.dumps({'type': 'done'})}\n\n"

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/api/search")
def api_search():
    query = request.args.get("q", "").strip()
    if not query:
        return jsonify({"results": [], "error": "Missing query parameter 'q'"}), 400

    try:
        items = scrape_kleinanzeigen(query)
    except Exception as exc:
        log.error("Scrape error: %s", exc, exc_info=True)
        return jsonify({"results": [], "error": str(exc)}), 500

    for item in items:
        lat, lng = geocode(item.get("location", ""))
        item["lat"] = lat
        item["lng"] = lng

    return jsonify({"results": items, "count": len(items)})


if __name__ == "__main__":
    print(f"[KleinMap] running on http://localhost:5000")
    app.run(host="127.0.0.1", port=5000, debug=False, threaded=False)
