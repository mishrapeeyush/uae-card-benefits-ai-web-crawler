"""
Unit-style test for PLUS_BUTTON_JS + checkbox enumerator.

Builds a synthetic offers page that mimics the Mashreq patterns:
  - A '+' loader that is a <div cursor:pointer> wrapping an <svg> of two
    perpendicular <line>s (not a <button>) — the case that was failing.
  - A '+' loader that is a <div cursor:pointer> wrapping the literal '+'
    text (no SVG).
  - True-positive standalone <button> with class 'load-more-btn'.
  - False positives that MUST be skipped:
      * 'NEO PLUS NEW' header CTA (anchor, class contains 'neo-plus')
      * close button with class 'close-btn plus-icon'
      * off-site anchor whose text is '+'
      * a 'Filter' button (class contains 'plus', text contains 'filter')
  - A checkbox sidebar with 'Dining' pre-checked and 'Hotel' not — verifies
    the checkbox enumerator can discover and toggle them.
"""
import asyncio
import sys
import tempfile
import os
from pathlib import Path
from playwright.async_api import async_playwright

sys.path.insert(0, ".")
import scrap


PAGE_HTML = r"""<!doctype html>
<html><head><title>Synthetic Test</title>
<style>
  .clickable { cursor: pointer; }
  .hidden-input { position: absolute; opacity: 0; pointer-events: none; }
</style>
</head>
<body>
  <header>
    <a id="neoPlusCta" class="neo-plus-cta" href="/neo-plus">NEO PLUS NEW</a>
  </header>

  <aside>
    <h3>Filter by</h3>
    <div class="filter-group">
      <label><input type="checkbox" id="cb_popular"> Popular Offers</label>
      <label><input type="checkbox" id="cb_special"> Special promotions</label>
    </div>
    <h3>Category</h3>
    <div class="filter-group">
      <label><input type="checkbox" id="cb_all"> All categories</label>
      <label><input type="checkbox" id="cb_dining" checked> Dining</label>
      <label><input type="checkbox" id="cb_ent"> Entertainment</label>
      <label><input type="checkbox" id="cb_hotel"> Hotel</label>
      <label><input type="checkbox" id="cb_shop"> Shopping</label>
    </div>
  </aside>

  <main>
    <h1>Offers</h1>

    <button id="closeBtn" class="close-btn plus-icon" aria-label="Close dialog">×</button>
    <a id="offsiteLink" href="/different-page">+</a>
    <button id="filterBtn" class="plus-icon" aria-label="Open filter dialog">Filter</button>

    <div class="offers-grid">
      <div class="offer-card" data-cat="dining">Offer A</div>
      <div class="offer-card" data-cat="dining">Offer B</div>

      <!-- TP1: div+svg+cursor:pointer (Mashreq pattern) -->
      <div id="plusDivSvg" class="clickable" role="button">
        <svg viewBox="0 0 24 24" width="40" height="40">
          <circle cx="12" cy="12" r="11" fill="#ff6a00" stroke="none"/>
          <line x1="12" y1="5" x2="12" y2="19" stroke="white" stroke-width="2"/>
          <line x1="5" y1="12" x2="19" y2="12" stroke="white" stroke-width="2"/>
        </svg>
      </div>

      <!-- TP2: div with literal "+" text + cursor:pointer -->
      <div id="plusDivText" class="clickable">+</div>

      <!-- TP3: classic button -->
      <button id="loadMoreClass" class="load-more-btn">Load More</button>
    </div>
  </main>

  <script>
    window._clicks = {};
    function track(id, e) {
      window._clicks[id] = (window._clicks[id] || 0) + 1;
      // simulate "load more" — append offers for the real loaders
      if (id === 'plusDivSvg' || id === 'plusDivText' || id === 'loadMoreClass') {
        const grid = document.querySelector('.offers-grid');
        for (let i = 0; i < 3; i++) {
          const c = document.createElement('div');
          c.className = 'offer-card';
          c.dataset.cat = 'dining';
          c.textContent = 'Offer ' + (grid.querySelectorAll('.offer-card').length + 1);
          grid.insertBefore(c, document.getElementById('plusDivSvg'));
        }
      }
      // anchors and filter-button prevent default so we don't navigate
      if (id === 'neoPlusCta' || id === 'offsiteLink') e.preventDefault();
    }
    for (const id of ['neoPlusCta','closeBtn','offsiteLink','filterBtn',
                      'plusDivSvg','plusDivText','loadMoreClass']) {
      const el = document.getElementById(id);
      if (el) el.addEventListener('click', (e) => track(id, e));
    }
  </script>
</body></html>
"""


async def main():
    tmp = Path(tempfile.mkdtemp()) / "offers.html"
    tmp.write_text(PAGE_HTML, encoding="utf-8")
    url = f"file://{tmp}"

    overall_ok = True

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        ctx = await browser.new_context(viewport={"width": 1366, "height": 900})
        page = await ctx.new_page()
        await page.goto(url, wait_until="domcontentloaded")

        offers_before = await page.evaluate(
            "document.querySelectorAll('.offer-card').length"
        )

        # --- TEST 1: plus-button detector ---
        print("=" * 60)
        print("TEST 1: plus-button detector (div+svg / div+text / button)")
        print("=" * 60)
        msgs = []
        await scrap.expand_initial(page, log_fn=lambda s: msgs.append(s))
        for m in msgs:
            print(f"   [expand] {m}")

        clicks = await page.evaluate("window._clicks || {}")
        offers_after = await page.evaluate(
            "document.querySelectorAll('.offer-card').length"
        )

        print(f"\nclicks recorded: {clicks}")
        print(f"offer-cards: {offers_before} -> {offers_after}")

        expected_clicked     = {"plusDivSvg", "plusDivText", "loadMoreClass"}
        expected_not_clicked = {"neoPlusCta", "closeBtn", "offsiteLink", "filterBtn"}

        bad_clicks = expected_not_clicked & set(clicks.keys())
        missed     = expected_clicked - set(clicks.keys())

        ok1 = True
        if bad_clicks:
            print(f"  ✗ FALSE POSITIVES: {sorted(bad_clicks)}")
            ok1 = False
        else:
            print(f"  ✓ no false positives")
        if missed:
            print(f"  ✗ MISSED targets: {sorted(missed)}")
            ok1 = False
        else:
            print(f"  ✓ all real plus/load-more targets clicked")
        if offers_after <= offers_before:
            print(f"  ⚠ grid didn't grow ({offers_before} -> {offers_after})")
            ok1 = False
        else:
            print(f"  ✓ grid grew +{offers_after - offers_before}")
        overall_ok = overall_ok and ok1

        # --- TEST 2: checkbox filter discovery ---
        print("\n" + "=" * 60)
        print("TEST 2: checkbox filter discovery")
        print("=" * 60)
        # Re-load to reset state
        await page.goto(url, wait_until="domcontentloaded")
        groups = await scrap._discover_checkbox_groups(page)
        print(f"discovered {len(groups)} group(s)")
        for g in groups:
            print(f"  - heading={g.get('heading')!r} labels={g.get('labels')}")
            print(f"    checked_initial={g.get('checked_initial')}")

        # We expect at least 2 groups: filter-by (2 boxes) and Category (5)
        ok2 = True
        if len(groups) < 2:
            print(f"  ✗ expected ≥2 groups, got {len(groups)}")
            ok2 = False
        else:
            print(f"  ✓ found ≥2 groups")

        cat_group = next((g for g in groups
                          if any('dining' in (l or '').lower()
                                 for l in g.get('labels', []))), None)
        if not cat_group:
            print("  ✗ couldn't find the Category group")
            ok2 = False
        else:
            print(f"  ✓ Category group found with labels: {cat_group['labels']}")
            # Check that 'Dining' is reported as initially checked
            dining_idx = next((i for i, l in enumerate(cat_group['labels'])
                               if 'dining' in (l or '').lower()), None)
            if dining_idx is not None and cat_group['checked_initial'][dining_idx]:
                print(f"  ✓ 'Dining' correctly reported as pre-checked")
            else:
                print(f"  ✗ 'Dining' pre-checked state wrong: "
                      f"idx={dining_idx} checked={cat_group['checked_initial']}")
                ok2 = False

            # Toggle 'Hotel' on and verify
            hotel_idx = next((i for i, l in enumerate(cat_group['labels'])
                              if 'hotel' in (l or '').lower()), None)
            if hotel_idx is not None:
                toggled = await scrap._toggle_checkbox(page, cat_group['path'], hotel_idx)
                hotel_state = await page.evaluate(
                    "document.getElementById('cb_hotel').checked"
                )
                if toggled and hotel_state:
                    print(f"  ✓ toggling 'Hotel' via label-click worked")
                else:
                    print(f"  ✗ toggling 'Hotel' failed: toggled={toggled} checked={hotel_state}")
                    ok2 = False
        overall_ok = overall_ok and ok2

        print("\nVERDICT:", "PASS ✅" if overall_ok else "FAIL ❌")

        await browser.close()
        try: os.remove(tmp)
        except Exception: pass

    sys.exit(0 if overall_ok else 1)


if __name__ == "__main__":
    asyncio.run(main())
