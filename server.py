import os
import re
import json
import threading
import traceback
from urllib.parse import quote_plus
from http.server import HTTPServer, SimpleHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

import requests
from bs4 import BeautifulSoup

# ── HTTP headers that mimic a real Chrome browser ──────────────────────────
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,ko;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Cache-Control": "max-age=0",
}

TIMEOUT = 15  # seconds per request


# ── Agoda ───────────────────────────────────────────────────────────────────

def scrape_agoda(city: str) -> dict:
    """Return {'hotels': [...], 'error': str|None, 'source_url': str}"""
    url = (
        f"https://www.agoda.com/search"
        f"?city={quote_plus(city)}&adults=2&rooms=1&checkIn=&checkOut="
    )
    try:
        resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True)
        resp.raise_for_status()
    except Exception as exc:
        return {"hotels": [], "error": str(exc), "source_url": url}

    hotels = []

    # ── Try to extract embedded JSON from <script> tags ──────────────────
    try:
        soup = BeautifulSoup(resp.text, "lxml")
        for script in soup.find_all("script"):
            text = script.string or ""
            # Agoda often stores results as window.__INITIAL_STATE__ or similar
            for pattern in [
                r'window\.__INITIAL_STATE__\s*=\s*(\{.+?\});',
                r'"HotelList"\s*:\s*(\[.+?\])',
                r'"hotels"\s*:\s*(\[.+?\])',
            ]:
                m = re.search(pattern, text, re.DOTALL)
                if m:
                    try:
                        data = json.loads(m.group(1))
                        # Navigate the data tree looking for hotel list
                        hotels = _extract_agoda_from_json(data)
                        if hotels:
                            return {"hotels": hotels[:20], "error": None, "source_url": url}
                    except Exception:
                        pass
    except Exception:
        pass

    # ── Fall back to HTML CSS-selector parsing ────────────────────────────
    try:
        soup = BeautifulSoup(resp.text, "lxml")
        cards = (
            soup.select("[data-selenium='hotel-item']")
            or soup.select(".PropertyCard")
            or soup.select(".hotel-list-container li")
            or soup.select("[class*='PropertyCard']")
            or soup.select("[class*='hotel-item']")
        )
        for card in cards[:20]:
            hotel = _parse_agoda_card(card, url)
            if hotel:
                hotels.append(hotel)
    except Exception as exc:
        if not hotels:
            return {"hotels": [], "error": f"파싱 오류: {exc}", "source_url": url}

    if not hotels:
        return {
            "hotels": [],
            "error": "Agoda에서 결과를 가져오지 못했습니다. (봇 차단 또는 HTML 구조 변경)",
            "source_url": url,
        }
    return {"hotels": hotels, "error": None, "source_url": url}


def _extract_agoda_from_json(data, depth=0):
    """Recursively walk the JSON tree looking for hotel arrays."""
    if depth > 8:
        return []
    if isinstance(data, list):
        hotels = []
        for item in data:
            if isinstance(item, dict):
                h = _try_agoda_item(item)
                if h:
                    hotels.append(h)
        if hotels:
            return hotels
        # recurse into list items
        for item in data:
            result = _extract_agoda_from_json(item, depth + 1)
            if result:
                return result
    elif isinstance(data, dict):
        for key in ("hotels", "HotelList", "hotelList", "results", "data", "items"):
            if key in data:
                result = _extract_agoda_from_json(data[key], depth + 1)
                if result:
                    return result
        for val in data.values():
            if isinstance(val, (dict, list)):
                result = _extract_agoda_from_json(val, depth + 1)
                if result:
                    return result
    return []


def _try_agoda_item(item: dict):
    name = (
        item.get("hotelName") or item.get("HotelName") or item.get("name") or item.get("Name")
    )
    if not name:
        return None
    price_raw = (
        item.get("displayPrice") or item.get("price") or item.get("Price")
        or item.get("lowestPrice") or item.get("LowestPrice") or ""
    )
    rating = (
        item.get("reviewScore") or item.get("ReviewScore") or item.get("rating") or ""
    )
    review_count = item.get("reviewCount") or item.get("ReviewCount") or ""
    image = item.get("hotelImage") or item.get("imageUrl") or item.get("image") or ""
    hotel_id = item.get("hotelId") or item.get("HotelId") or item.get("id") or ""
    link = f"https://www.agoda.com/hotel/{hotel_id}" if hotel_id else "https://www.agoda.com"
    return {
        "name": str(name),
        "price": str(price_raw) if price_raw else "가격 미제공",
        "rating": str(rating) if rating else "-",
        "review_count": str(review_count),
        "image": str(image),
        "url": link,
    }


def _parse_agoda_card(card, base_url: str):
    try:
        name_el = (
            card.select_one("[data-selenium='hotel-name']")
            or card.select_one(".hotel-name")
            or card.select_one("[class*='hotel-name']")
            or card.select_one("h3")
            or card.select_one("h2")
        )
        name = name_el.get_text(strip=True) if name_el else None
        if not name:
            return None

        price_el = (
            card.select_one("[data-selenium='display-price']")
            or card.select_one(".price-info")
            or card.select_one("[class*='price']")
        )
        price = price_el.get_text(strip=True) if price_el else "가격 미제공"

        rating_el = (
            card.select_one("[data-selenium='review-score']")
            or card.select_one(".review-score")
            or card.select_one("[class*='review-score']")
        )
        rating = rating_el.get_text(strip=True) if rating_el else "-"

        img_el = card.select_one("img")
        image = ""
        if img_el:
            image = img_el.get("src") or img_el.get("data-src") or ""

        link_el = card.select_one("a[href]")
        href = link_el["href"] if link_el else ""
        if href and not href.startswith("http"):
            href = "https://www.agoda.com" + href

        return {
            "name": name,
            "price": price,
            "rating": rating,
            "review_count": "",
            "image": image,
            "url": href or "https://www.agoda.com",
        }
    except Exception:
        return None


# ── Trip.com ────────────────────────────────────────────────────────────────

def scrape_tripcom(city: str) -> dict:
    """Return {'hotels': [...], 'error': str|None, 'source_url': str}"""
    url = f"https://www.trip.com/hotels/list/?city={quote_plus(city)}&adult=2&rooms=1"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True)
        resp.raise_for_status()
    except Exception as exc:
        return {"hotels": [], "error": str(exc), "source_url": url}

    hotels = []

    # ── Try embedded JSON ─────────────────────────────────────────────────
    try:
        soup = BeautifulSoup(resp.text, "lxml")
        for script in soup.find_all("script"):
            text = script.string or ""
            for pattern in [
                r'window\.__TRIP_STATE__\s*=\s*(\{.+?\});',
                r'window\.__INITIAL_STATE__\s*=\s*(\{.+?\});',
                r'"hotelList"\s*:\s*(\[.+?\])',
                r'"hotels"\s*:\s*(\[.+?\])',
                r'"HotelList"\s*:\s*(\[.+?\])',
            ]:
                m = re.search(pattern, text, re.DOTALL)
                if m:
                    try:
                        data = json.loads(m.group(1))
                        hotels = _extract_tripcom_from_json(data)
                        if hotels:
                            return {"hotels": hotels[:20], "error": None, "source_url": url}
                    except Exception:
                        pass
    except Exception:
        pass

    # ── Fall back to HTML parsing ─────────────────────────────────────────
    try:
        soup = BeautifulSoup(resp.text, "lxml")
        cards = (
            soup.select(".hotel-item")
            or soup.select("[class*='hotel-item']")
            or soup.select("[class*='HotelCard']")
            or soup.select("[class*='hotel-card']")
            or soup.select("li[class*='hotel']")
        )
        for card in cards[:20]:
            hotel = _parse_tripcom_card(card, url)
            if hotel:
                hotels.append(hotel)
    except Exception as exc:
        if not hotels:
            return {"hotels": [], "error": f"파싱 오류: {exc}", "source_url": url}

    if not hotels:
        return {
            "hotels": [],
            "error": "Trip.com에서 결과를 가져오지 못했습니다. (봇 차단 또는 HTML 구조 변경)",
            "source_url": url,
        }
    return {"hotels": hotels, "error": None, "source_url": url}


def _extract_tripcom_from_json(data, depth=0):
    if depth > 8:
        return []
    if isinstance(data, list):
        hotels = []
        for item in data:
            if isinstance(item, dict):
                h = _try_tripcom_item(item)
                if h:
                    hotels.append(h)
        if hotels:
            return hotels
        for item in data:
            result = _extract_tripcom_from_json(item, depth + 1)
            if result:
                return result
    elif isinstance(data, dict):
        for key in ("hotelList", "hotels", "HotelList", "results", "data", "items", "list"):
            if key in data:
                result = _extract_tripcom_from_json(data[key], depth + 1)
                if result:
                    return result
        for val in data.values():
            if isinstance(val, (dict, list)):
                result = _extract_tripcom_from_json(val, depth + 1)
                if result:
                    return result
    return []


def _try_tripcom_item(item: dict):
    name = item.get("hotelName") or item.get("name") or item.get("HotelName")
    if not name:
        return None
    price_raw = (
        item.get("displayPrice") or item.get("price") or item.get("lowestPrice")
        or item.get("Price") or ""
    )
    rating = item.get("starRating") or item.get("rating") or item.get("Score") or ""
    review_count = item.get("commentCount") or item.get("reviewCount") or ""
    image = item.get("mainImage") or item.get("imageUrl") or item.get("image") or ""
    hotel_id = item.get("hotelId") or item.get("id") or ""
    link = f"https://www.trip.com/hotels/detail/?hotelId={hotel_id}" if hotel_id else "https://www.trip.com/hotels/"
    return {
        "name": str(name),
        "price": str(price_raw) if price_raw else "가격 미제공",
        "rating": str(rating) if rating else "-",
        "review_count": str(review_count),
        "image": str(image),
        "url": link,
    }


def _parse_tripcom_card(card, base_url: str):
    try:
        name_el = (
            card.select_one(".hotel-name")
            or card.select_one("[class*='hotel-name']")
            or card.select_one("[class*='HotelName']")
            or card.select_one("h3")
            or card.select_one("h2")
        )
        name = name_el.get_text(strip=True) if name_el else None
        if not name:
            return None

        price_el = (
            card.select_one("[class*='price']")
            or card.select_one("[class*='Price']")
        )
        price = price_el.get_text(strip=True) if price_el else "가격 미제공"

        rating_el = (
            card.select_one("[class*='star']")
            or card.select_one("[class*='rating']")
            or card.select_one("[class*='score']")
        )
        rating = rating_el.get_text(strip=True) if rating_el else "-"

        img_el = card.select_one("img")
        image = ""
        if img_el:
            image = img_el.get("src") or img_el.get("data-src") or ""

        link_el = card.select_one("a[href]")
        href = link_el["href"] if link_el else ""
        if href and not href.startswith("http"):
            href = "https://www.trip.com" + href

        return {
            "name": name,
            "price": price,
            "rating": rating,
            "review_count": "",
            "image": image,
            "url": href or "https://www.trip.com/hotels/",
        }
    except Exception:
        return None


# ── HTTP Server ─────────────────────────────────────────────────────────────

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=BASE_DIR, **kwargs)

    def do_GET(self):
        parsed = urlparse(self.path)

        if parsed.path == "/api/search":
            params = parse_qs(parsed.query)
            city = (params.get("query") or params.get("city") or [""])[0].strip()
            if not city:
                self._json(400, {"error": "검색어(query)를 입력해 주세요."})
                return
            self._handle_search(city)
            return

        # Static files (index.html, etc.)
        super().do_GET()

    def _handle_search(self, city: str):
        results = {"agoda": {}, "tripcom": {}}

        def fetch_agoda():
            try:
                results["agoda"] = scrape_agoda(city)
            except Exception as exc:
                results["agoda"] = {"hotels": [], "error": str(exc), "source_url": ""}

        def fetch_tripcom():
            try:
                results["tripcom"] = scrape_tripcom(city)
            except Exception as exc:
                results["tripcom"] = {"hotels": [], "error": str(exc), "source_url": ""}

        t1 = threading.Thread(target=fetch_agoda)
        t2 = threading.Thread(target=fetch_tripcom)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self._json(200, results)

    def _json(self, code: int, data: dict):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        print(f"[{self.address_string()}] {fmt % args}")


def main():
    port = int(os.environ.get("PORT", 5000))
    server = HTTPServer(("0.0.0.0", port), Handler)
    print(f"서버 시작: http://localhost:{port}")
    print("Ctrl+C 로 종료")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n서버 종료")
        server.server_close()


if __name__ == "__main__":
    main()
