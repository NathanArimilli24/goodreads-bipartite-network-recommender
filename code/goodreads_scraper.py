import asyncio, csv, os, random, re
from urllib.parse import urljoin
import pandas as pd
from playwright.async_api import async_playwright

BASE = "https://www.goodreads.com"

# =========================
# CONFIG (edit these only)
# =========================
SHELVES = [
    "https://www.goodreads.com/shelf/show/fiction",
    "https://www.goodreads.com/shelf/show/romance",
    "https://www.goodreads.com/shelf/show/young-adult",
]
TOTAL_BOOKS = 500
REVIEWS_PER_BOOK = 150

OUT_EDGES = "edges_v3.csv"     # resume file
OUT_BOOKS = "books_v3.csv"     # optional (stores book_id/title/url)
USER_DATA_DIR = "gr_user_data" # persistent login
HEADLESS = False


# =========================
# SMALL HELPERS
# =========================
def snooze(a=1.5, b=3.5):
    return asyncio.sleep(random.uniform(a, b))

def book_id(url: str):
    m = re.search(r"/book/show/(\d+)", url)
    return m.group(1) if m else None

def extract_user_ids(html: str):
    return re.findall(r"/user/show/(\d+)", html or "")

def looks_gated(html: str):
    low = (html or "").lower()
    return any(s in low for s in ["captcha", "verify you are a human", "unusual traffic", "robot check", "blocked"])

def append_csv(path, header, rows):
    exists = os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if not exists:
            w.writerow(header)
        w.writerows(rows)

def load_existing(edges_csv):
    """
    returns dict: { book_id -> set(user_id) }
    """
    if not os.path.exists(edges_csv):
        return {}
    df = pd.read_csv(edges_csv)
    if "book_id" not in df.columns or "user_id" not in df.columns:
        return {}
    out = {}
    for bid, grp in df.groupby("book_id"):
        out[str(bid)] = set(grp["user_id"].astype(str).tolist())
    return out


# =========================
# 1) Collect book URLs from shelf (simple)
# =========================
async def collect_books(page, shelf_url, need, max_pages=200):
    urls = []
    seen = set()
    for p in range(1, max_pages + 1):
        u = f"{shelf_url}?page={p}"
        resp = await page.goto(u, wait_until="domcontentloaded")
        html = await page.content()

        if looks_gated(html):
            print(f"\n🚧 GATE on shelf page: {u}\nSolve it, then press ENTER here.\n")
            input()
            resp = await page.goto(u, wait_until="domcontentloaded")
            html = await page.content()

        links = re.findall(r'href="(/book/show/\d+[^"]*)"', html)
        for l in links:
            full = urljoin(BASE, l.split("?")[0])
            if full not in seen:
                seen.add(full)
                urls.append(full)
                if len(urls) >= need:
                    return urls

        print(f"[SHELF] {shelf_url} page={p} got={len(urls)}/{need}")
        await snooze()
    return urls


# =========================
# 2) Go to reviews page (click “More reviews and ratings”)
# =========================
async def go_reviews(page, book_url):
    resp = await page.goto(book_url, wait_until="domcontentloaded")
    html = await page.content()

    if looks_gated(html):
        print(f"\n🚧 GATE on book page: {book_url}\nSolve it, then press ENTER here.\n")
        input()
        await page.goto(book_url, wait_until="domcontentloaded")

    # This is the exact thing you saw in DevTools (anchor/button)
    selectors = [
        "a:has-text('More reviews and ratings')",
        "a[href*='/reviews?reviewFilters=']",
        "a:has-text('Show more reviews')",
        "button:has-text('Show more reviews')",
    ]

    for sel in selectors:
        loc = page.locator(sel)
        if await loc.count() > 0:
            await loc.first.scroll_into_view_if_needed()
            await snooze(0.3, 0.8)
            await loc.first.click()
            await page.wait_for_load_state("domcontentloaded")
            await snooze(0.8, 1.8)
            if "/reviews" in page.url:
                return page.url

    # fallback if click fails:
    bid = book_id(book_url)
    if bid:
        await page.goto(f"{BASE}/book/show/{bid}/reviews?sort=newest", wait_until="domcontentloaded")
        return page.url

    return None


# =========================
# 3) Scrape reviewers by clicking "Show more reviews"
# =========================
async def scrape_reviewers(page, target=150, max_clicks=200):
    got = set()
    stagnant = 0

    for step in range(1, max_clicks + 1):
        html = await page.content()

        if looks_gated(html):
            print(f"\n🚧 GATE on reviews page.\nSolve it, then press ENTER here.\n")
            input()
            html = await page.content()

        before = len(got)
        for uid in extract_user_ids(html):
            got.add(uid)
            if len(got) >= target:
                return list(got)[:target]

        added = len(got) - before
        print(f"[REV] step={step} total={len(got)} +{added}")

        if added == 0:
            stagnant += 1
        else:
            stagnant = 0

        if stagnant >= 10:
            # Usually means Goodreads stopped honoring loadMore
            return list(got)

        # Scroll down then click load more
        try:
            await page.keyboard.press("End")
        except:
            pass
        await snooze(0.5, 1.2)

        loadmore = page.locator("[data-testid='loadMore'], button:has-text('Show more reviews')")
        if await loadmore.count() > 0:
            try:
                await loadmore.first.scroll_into_view_if_needed()
                await snooze(0.2, 0.6)
                await loadmore.first.click()
                await snooze(1.0, 2.0)
            except:
                await snooze(1.0, 2.0)
        else:
            # sometimes it appears only after scroll; keep looping
            await snooze(1.0, 2.0)

    return list(got)


# =========================
# MAIN
# =========================
async def main():
    existing = load_existing(OUT_EDGES)
    print(f"[INFO] Resume: {len(existing)} books already in {OUT_EDGES}")

    # quota split across shelves (guarantees spread)
    per = TOTAL_BOOKS // len(SHELVES)
    rem = TOTAL_BOOKS - per * len(SHELVES)
    quota = [per + (1 if i < rem else 0) for i in range(len(SHELVES))]
    print(f"[INFO] Quotas per shelf: {quota}")

    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            user_data_dir=USER_DATA_DIR,
            headless=HEADLESS,
            viewport={"width": 1280, "height": 720},
            args=["--disable-blink-features=AutomationControlled"],
        )
        page = await context.new_page()

        # collect URLs with quota per shelf
        all_books = []
        for shelf, need in zip(SHELVES, quota):
            print(f"\n=== Collecting {need} from {shelf} ===")
            urls = await collect_books(page, shelf, need)
            all_books.extend(urls)

        # dedupe & cut
        all_books = list(dict.fromkeys(all_books))[:TOTAL_BOOKS]
        print(f"\n[INFO] Total unique books: {len(all_books)}")

        for i, url in enumerate(all_books, 1):
            bid = book_id(url) or url
            have = existing.get(str(bid), set())

            if len(have) >= REVIEWS_PER_BOOK:
                print(f"[SKIP] {i}/{len(all_books)} {bid} already has {len(have)}")
                continue

            print(f"\n[BOOK] {i}/{len(all_books)} {bid}")
            append_csv(OUT_BOOKS, ["book_id", "book_url"], [[bid, url]])

            rurl = await go_reviews(page, url)
            if not rurl:
                print("[WARN] Could not reach reviews page, skipping.")
                continue

            user_ids = await scrape_reviewers(page, target=REVIEWS_PER_BOOK)
            new_ids = [u for u in user_ids if u not in have]

            append_csv(OUT_EDGES, ["book_id", "user_id"], [[bid, uid] for uid in new_ids])
            existing.setdefault(str(bid), set()).update(new_ids)

            print(f"[OK] saved {len(new_ids)} new (total {len(existing[str(bid)])}/{REVIEWS_PER_BOOK})")
            await snooze(6.0, 12.0)

        await context.close()


if __name__ == "__main__":
    asyncio.run(main())