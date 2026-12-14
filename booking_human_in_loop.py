"""
Human-in-the-loop capture of Booking.com search results.

YOU drive the browser (solve any check, accept cookies, sort/filter, click
"Load more results", scroll). The script only READS the page you are looking at
when you tell it to. Run from an Anaconda Prompt, NOT inside Jupyter:

    python booking_human_in_loop.py

Setup (once):  pip install playwright pandas   then   playwright install chromium
"""
import os
import re
from datetime import datetime, timezone

import pandas as pd
from playwright.sync_api import sync_playwright

# ----------------------------- CONFIG -----------------------------
START_URL = (
    "https://www.booking.com/searchresults.html"
    "?ss=Varna%2C+Bulgaria&checkin=2026-12-15&checkout=2026-12-16"
    "&group_adults=2&no_rooms=1&group_children=0"
    "&selected_currency=EUR&lang=en-us"
)
OUT_CSV = "booking_human_in_loop.csv"
PROFILE_DIR = "booking_profile"   # keeps cookies so you solve checks less often
# -------------------------------------------------------------------

EXTRACT_JS = """
() => Array.from(document.querySelectorAll('[data-testid="property-card"]')).map((c, i) => {
  const t = (s) => { const e = c.querySelector(s); return e ? e.innerText.trim() : null; };
  const a = c.querySelector('[data-testid="title-link"]');
  return {
    rank_on_page: i + 1,
    title: t('[data-testid="title"]'),
    address: t('[data-testid="address"]'),
    distance: t('[data-testid="distance"]'),
    review_block: t('[data-testid="review-score"]'),
    units_block: t('[data-testid="recommended-units"]'),
    price_block: t('[data-testid="price-and-discounted-price"]'),
    taxes_block: t('[data-testid="taxes-and-charges"]'),
    href: a ? a.href : null,
    card_text: c.innerText
  };
})
"""


def first_line(text):
    if not text:
        return None
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    return lines[0] if lines else None


def parse_card(raw, meta):
    review = raw.get("review_block") or ""
    score_m = re.search(r"\b(\d{1,2}[.,]\d)\b", review)
    count_m = re.search(r"([\d.,\s]+)\s+reviews?", review, re.I)
    lines = [l.strip() for l in (raw.get("card_text") or "").split("\n") if l.strip()]

    cancellation = next(
        (l for l in lines if "cancellation" in l.lower() or "prepayment" in l.lower()), None)
    urgency = next(
        (l for l in lines
         if any(k in l.lower() for k in
                ("left at this price", "only ", "booked", "in demand", "last booked", "rooms left"))),
        None)

    url = raw.get("href")
    return {
        **meta,
        "rank_on_page": raw.get("rank_on_page"),
        "property_name": raw.get("title"),
        "neighborhood": raw.get("address"),
        "distance": raw.get("distance"),
        "review_score": score_m.group(1).replace(",", ".") if score_m else None,
        "review_count": re.sub(r"[^\d]", "", count_m.group(1)) if count_m else None,
        "room_type": first_line(raw.get("units_block")),
        "displayed_price": raw.get("price_block"),
        "taxes": raw.get("taxes_block"),
        "cancellation_terms": cancellation,
        "urgency_text": urgency,
        "property_url": url.split("?")[0] if url else None,
        # Raw text kept so you can re-parse later if a selector/regex was wrong
        "raw_card_text": " | ".join(lines),
    }


def save(rows):
    df = pd.DataFrame(rows)
    write_header = not os.path.exists(OUT_CSV)
    df.to_csv(OUT_CSV, mode="a", header=write_header, index=False, encoding="utf-8-sig")


def main():
    seen = set()
    if os.path.exists(OUT_CSV):
        old = pd.read_csv(OUT_CSV)
        seen = set(old["property_url"].dropna())
        print(f"Existing file found with {len(old)} rows; duplicates will be skipped.")

    capture_no = 0
    with sync_playwright() as p:
        try:
            ctx = p.chromium.launch_persistent_context(
                PROFILE_DIR, channel="chrome", headless=False, viewport=None, locale="en-US")
        except Exception:
            print("Installed Google Chrome not found, using Playwright Chromium instead.")
            ctx = p.chromium.launch_persistent_context(
                PROFILE_DIR, headless=False, viewport=None, locale="en-US")

        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(START_URL, wait_until="domcontentloaded", timeout=60000)

        print("\n=== HUMAN-IN-THE-LOOP MODE ===")
        print("In the browser: solve any check, accept cookies, set sort/filters,")
        print("scroll and click 'Load more results' yourself until you are happy.")
        print("Then come back here:")
        print("   [Enter]  capture the cards currently on the page")
        print("   q        quit\n")

        while True:
            cmd = input("Command (Enter = capture, q = quit): ").strip().lower()
            if cmd == "q":
                break
            try:
                raw_cards = page.evaluate(EXTRACT_JS)
            except Exception as e:
                print(f"Could not read the page ({e}). Is the browser window still open?")
                break

            if not raw_cards:
                print("0 property cards on this page. Check the browser: is it a results page "
                      "(not a challenge)? Then try again.")
                continue

            capture_no += 1
            meta = {
                "captured_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "capture_no": capture_no,
                "page_url": page.url,
            }
            rows = []
            for raw in raw_cards:
                row = parse_card(raw, meta)
                key = row["property_url"]
                if key and key in seen:
                    continue
                if key:
                    seen.add(key)
                rows.append(row)

            if rows:
                save(rows)
            print(f"Cards on page: {len(raw_cards)} | new rows saved: {len(rows)} | "
                  f"total unique in session/file: {len(seen)}")

        ctx.close()

    print(f"Done. Data in {OUT_CSV}")


if __name__ == "__main__":
    main()
