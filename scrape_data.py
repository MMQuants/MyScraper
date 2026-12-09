import asyncio
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import quote_plus

import pandas as pd
from playwright.sync_api import sync_playwright


town = "Stockholm"

# Keywords that mark a line of card text as a "deal" / promotion
DEAL_KEYWORDS = (
    "deal", "genius", "% off", "discount", "limited-time", "limited time",
    "getaway", "member price", "mobile-only", "mobile only", "early 20",
    "late escape", "last-minute", "last minute", "black friday", "cyber",
    "special offer", "save ", "price drop", "lowest price", "bargain",
)

CURRENCY_AMOUNT = re.compile(r"(?:€|EUR|\$|USD|£|GBP|BGN|лв\.?)\s*([\d][\d,\.]*)", re.I)


def to_number(s):
    """'1,234' -> 1234.0 ; '1.234,50' / '123.50' handled loosely."""
    s = s.strip().rstrip(".,")
    if "," in s and "." in s:
        # whichever comes last is the decimal separator
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        # '1,234' (thousands) vs '12,50' (decimal)
        s = s.replace(",", "") if re.fullmatch(r"\d{1,3}(,\d{3})+", s) else s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def get_star_rating(card):
    """Return (stars, kind). kind = stars / squares / circles (non-hotel ratings)."""
    for testid, kind in (("rating-stars", "stars"),
                         ("rating-squares", "squares"),
                         ("rating-circles", "circles")):
        try:
            loc = card.locator(f'[data-testid="{testid}"]').first
            if loc.count() == 0:
                continue
            label = loc.get_attribute("aria-label") or loc.get_attribute("title") or ""
            m = re.search(r"(\d)", label)
            if m:
                return int(m.group(1)), kind
            n = loc.evaluate(
                "el => el.querySelectorAll('svg').length || el.children.length")
            return (int(n) if n else None), kind
        except Exception:
            continue

    # Fallback: look for "5 stars" / "5-star" in the card's aria-labels
    try:
        labels = card.evaluate(
            "el => Array.from(el.querySelectorAll('[aria-label]'))"
            ".map(e => e.getAttribute('aria-label'))")
        for lab in labels:
            m = re.search(r"(\d)\s*(?:-|\s)?\s*stars?", lab or "", re.I)
            if m:
                return int(m.group(1)), "stars"
    except Exception:
        pass
    return None, None


def parse_breakfast(lines):
    """Return (breakfast_included, breakfast_text)."""
    for l in lines:
        low = l.lower()
        if "breakfast" in low:
            included = ("included" in low or "free breakfast" in low
                        or "breakfast is included" in low)
            paid = bool(CURRENCY_AMOUNT.search(l)) and not included
            if included:
                return True, l
            return (False if paid else None), l
    return None, None


def parse_deals(lines, price_block):
    deal_lines = [l for l in lines if any(k in l.lower() for k in DEAL_KEYWORDS)]
    genius = any("genius" in l.lower() for l in deal_lines)

    # Badge percentage such as "-20%" or "20% off"
    badge_pct = None
    for l in deal_lines + lines:
        m = re.search(r"(?:-|−)\s?(\d{1,2})\s?%|(\d{1,2})\s?%\s*off", l, re.I)
        if m:
            badge_pct = int(m.group(1) or m.group(2))
            break

    # Strikethrough-style pricing: two amounts in the price block -> original vs current
    price_original = price_current = computed_pct = None
    amounts = [to_number(a) for a in CURRENCY_AMOUNT.findall(price_block or "")]
    amounts = [a for a in amounts if a is not None]
    if len(amounts) >= 2:
        price_original, price_current = max(amounts[:2]), min(amounts[:2])
        if price_original > 0 and price_current < price_original:
            computed_pct = round((1 - price_current / price_original) * 100, 1)
    elif len(amounts) == 1:
        price_current = amounts[0]

    has_deal = bool(deal_lines) or badge_pct is not None or computed_pct is not None
    return {
        "has_deal": has_deal,
        "deal_labels": " ; ".join(dict.fromkeys(deal_lines)) or None,
        "genius_deal": genius,
        "deal_badge_pct": badge_pct,
        "price_original": price_original,
        "price_current": price_current,
        "computed_discount_pct": computed_pct,
    }


def _run_scraper(city=town, checkin="2026-12-15", checkout="2026-12-18",
                 adults=2, currency="EUR", max_load_more=5,
                 out_csv="booking_research_data.csv"):
    # Jupyter on Windows uses a Selector event loop, which cannot start
    # subprocesses (Playwright needs one). Switch this thread to Proactor.
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

    url = (
        "https://www.booking.com/searchresults.html?"
        f"ss={quote_plus(city)}&checkin={checkin}&checkout={checkout}"
        f"&group_adults={adults}&no_rooms=1&group_children=0"
        f"&selected_currency={currency}&lang=en-us"
    )
    scraped_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    results = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"),
            locale="en-US",
        )
        page = context.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(4000)

        # Dismiss sign-in popup / cookie banner if present
        for selector in ('[aria-label="Dismiss sign-in info."]',
                         '#onetrust-accept-btn-handler'):
            try:
                btn = page.locator(selector)
                if btn.count() > 0 and btn.first.is_visible():
                    btn.first.click()
                    page.wait_for_timeout(500)
            except Exception:
                pass

        # Scroll and click "Load more results" to get beyond the first ~25
        for _ in range(max_load_more):
            for _ in range(3):
                page.mouse.wheel(0, 3000)
                page.wait_for_timeout(1200)
            try:
                more = page.get_by_role("button", name=re.compile("load more results", re.I))
                if more.count() > 0 and more.first.is_visible():
                    more.first.click()
                    page.wait_for_timeout(2500)
                else:
                    break
            except Exception:
                break

        cards = page.locator('[data-testid="property-card"]').all()
        print(f"Found {len(cards)} property cards")

        for rank, card in enumerate(cards, start=1):
            def get_text(selector):
                try:
                    loc = card.locator(selector).first
                    return loc.inner_text().strip() if loc.count() > 0 else None
                except Exception:
                    return None

            title = get_text('[data-testid="title"]')
            try:
                link_loc = card.locator('[data-testid="title-link"]').first
                prop_url = link_loc.get_attribute("href") if link_loc.count() > 0 else None
            except Exception:
                prop_url = None

            neighborhood = get_text('[data-testid="address"]')
            distance = get_text('[data-testid="distance"]')

            # Review block: parse score and count from its full text
            review_block = get_text('[data-testid="review-score"]') or ""
            score_m = re.search(r"\b(\d{1,2}[.,]\d)\b", review_block)
            count_m = re.search(r"([\d.,\s]+)\s+reviews?", review_block, re.I)
            review_score = score_m.group(1).replace(",", ".") if score_m else None
            review_count = re.sub(r"[^\d]", "", count_m.group(1)) if count_m else None

            room_type = get_text('[data-testid="recommended-units"] h4, '
                                 '[data-testid="recommended-units"] span')
            price = get_text('[data-testid="price-and-discounted-price"]')
            taxes = get_text('[data-testid="taxes-and-charges"]')

            card_text = card.inner_text()
            lines = [ln.strip() for ln in card_text.split("\n") if ln.strip()]
            cancellation = next(
                (l for l in lines if "cancellation" in l.lower() or "prepayment" in l.lower()),
                None)
            urgency = next(
                (l for l in lines if "left at this price" in l.lower()
                 or "only " in l.lower() or "booked" in l.lower()),
                None)

            # ---- NEW: stars, breakfast, deals ----
            stars, rating_kind = get_star_rating(card)
            breakfast_included, breakfast_text = parse_breakfast(lines)
            deals = parse_deals(lines, price)

            results.append({
                "scraped_at_utc": scraped_at,
                "search_city": city,
                "checkin": checkin,
                "checkout": checkout,
                "adults": adults,
                "currency": currency,
                "rank_on_page": rank,
                "property_name": title,
                "star_rating": stars,
                "star_rating_kind": rating_kind,
                "neighborhood": neighborhood,
                "distance": distance,
                "review_score": review_score,
                "review_count": review_count,
                "room_type": room_type,
                "breakfast_included": breakfast_included,
                "breakfast_text": breakfast_text,
                "displayed_price": price,
                "taxes": taxes,
                **deals,
                "cancellation_terms": cancellation,
                "urgency_text": urgency,
                "property_url": prop_url.split("?")[0] if prop_url else None,
                # Kept so any field can be re-parsed later without re-scraping
                "raw_card_text": " | ".join(lines),
            })

        browser.close()

    df = pd.DataFrame(results)
    if not df.empty:
        df = df.drop_duplicates(subset="property_url").reset_index(drop=True)
    df.to_csv(out_csv, index=False, encoding="utf-8-sig")
    print(f"Saved {len(df)} properties to {out_csv}")
    if not df.empty:
        print(f"  with star rating : {df['star_rating'].notna().sum()}")
        print(f"  breakfast info   : {df['breakfast_included'].notna().sum()}")
        print(f"  with a deal      : {int(df['has_deal'].sum())}")
    return df


# ---------------------------------------------------------------
# Option A: run from a terminal  ->  python scrape_booking4.py
# ---------------------------------------------------------------
if __name__ == "__main__":
    _run_scraper(town, "2026-12-15", "2026-12-18", 2)

# ---------------------------------------------------------------
# Option B: run inside Jupyter (paste this in a notebook cell
# after defining/importing _run_scraper)
# ---------------------------------------------------------------
# with ThreadPoolExecutor(max_workers=1) as executor:
#     df = executor.submit(_run_scraper, town, "2026-12-15", "2026-12-18", 2).result()
# df.head()
