---
name: page-expansion
description: Use when working on pagination, Load-More and "+" buttons, infinite scroll, accordions, filter chips or checkbox filters, structural_fingerprint, SKIP and same_domain link filtering, the browser-side JS strings in scrap.py, or when a crawl is slow, loops, or misses offers on a page.
---

# Page-expansion engine (`paginate_and_collect_html`)

Runs on every page in both Stage 1 and Stage 2 and returns a list of `(url, html)` snapshots. It is the main cost driver. Order:

0. `_wait_rendered`: network idle, then no visible spinner/skeleton and stable visible text (`render_timeout` 12 s). Also run in each filter tab.
1. `expand_initial`: lazy-scroll up to `scroll_rounds` (8); `click_load_more_until_settled` (CSS selectors in `LOAD_MORE_SELECTORS`,
   then the JS "+" detector `PLUS_BUTTON_JS`) until body text stops growing (`load_more_growth_tolerance` 100 chars, 2 stale rounds,
   `max_load_more_iterations` 40); then accordions (`ACCORDION_SELECTORS`, cap `max_accordion_clicks` 25). Returns whether a load-more
   was clicked.
2. `_paginate_by_url`: increments a page-like query param (`PAGE_PARAM_KEYS`: page, p, pg, pageNo, pageNum, page_number, currentPage;
   `start`/`offset`/`from` were removed, `known-issues` 9) or a `/page/N` path segment, by 1. Stops on HTTP >= 400, duplicate fingerprint or `max_pagination_pages`.
3. If still one page: `_paginate_by_click` (rel=next link, next-arrow selectors, then numbered "current+1" using an active marker). The next-arrow match skips page numbers and "•••"/`jump` items (antd's `before-jump-next` class matched `[class*='next']`, `known-issues` 27). Inside filter views the numbered sweep is skipped when the pages captured already reach the pager's highest number (`have`).
4. If still one page: `_sweep_numbered_pages_fp` (elided pagers such as `1 2 3 … 23` with no active marker; re-discovers visible numbers
   after each click).
5. If still one page and no load-more was clicked: guess `?page=2` (`_first_url_with_page_param`).
6. Unless the URL is strictly LEAF (first returning the tab to the start URL if paging moved or changed it): `_enumerate_filter_views` (button/anchor/tab groups, up to 6 groups; groups inside `header`/`footer`/`[role=banner|contentinfo|menu]`, `dialog`/`[role=dialog|alertdialog]`/`[aria-modal]`,
   and groups where every item is a link to another page, are treated as site navigation and skipped) and
   `_enumerate_checkbox_filters` (sidebar checkboxes; boxes inside header/footer/nav/dialog are ignored, e.g. cookie toggles, and each heading+label is tried once because nested containers repeat groups). Chips and checkboxes run concurrently, each in its own fresh tab (`_chip_view`/`_checkbox_view`; `filter_parallel_tabs` 3 per page, `filter_tabs_total` 6 process-wide via `_get_chip_tab_sem`). Per control: open the start URL, `expand_initial`, click, settle, exhaust
   load-more, then paginate under that state. Cap `max_filter_chips` 60, counted separately in each of the two enumerators. Also `page_expand_budget_s` (240 s from the start of
   `paginate_and_collect_html`; no new chip starts after it), and a view is kept only if it has at least one new text line of 20+ chars outside nav/header/footer (`_is_novel`); `filter_stop_after` (3) clicks in a row
   that change nothing or add nothing new end that group (navigation or click errors do not count). API responses intercepted during chip views are not collected (the chip tabs have no listener).
   Every pager, chip and checkbox click waits for the XHR/fetch requests it starts (`_Requests`): a pager highlight changes the DOM before the new list arrives.
   The numbered sweep gives each page number 3 tries. Popups: clicks (e.g. the "+" buttons on lifestyle.emiratesnbd.com) open card pages in new windows; `_guard_context` closes every page not opened through `_new_tab`
   (146 leaked windows and 25 s navigation timeouts before; 3 left after). All tabs must be created with `_new_tab`. Measured on real pages (2026-12): ADIB's 404 page spent 160 s clicking menu items before, 23 s after; Mashreq tabs (Accounts, Cards, Loans, Transfers)
   are still found as real content views; a synthetic site's redundant category chips were dropped.

Every strategy dedupes on `structural_fingerprint`: an md5 of the text of result-like containers (`main`, `article`, `[class*=deal|offer|card|tile|result|item]`,
`li`, `tr`; 10-800 chars; nav/header/footer removed; all chunks). `settle_after_pagination` polls it until it differs from the
previous fingerprint and is stable for `pagination_stable_polls` (2) polls within `pagination_content_timeout` (6 s). It never clicks.

## Completeness

For pagers, compare captured pages with each pager's last number; line-diffing alone hid missing pages. ADCB (2026-12-24, seed `adcb.com/offers`): all 77 Dining pages and every
other category page in 2 of 2 runs; before the fixes a run got 1 to 213 offer lines.

To check that no offers are lost, compare the default run with an exhaustive one (`filter_stop_after` huge, `_is_novel` patched to True, long `page_expand_budget_s`)
and diff the offer-like lines. The exhaustive run shares change detection and control discovery with the default one, so it cannot reveal content neither of them reaches.

## Link filtering

- `SKIP` regex drops non-page links: `.pdf|.zip|images|video|.exe|.doc|.xls`, `mailto:`, `tel:`, `javascript:`, `/login`, `/signup`,
  `/register`, `/logout`, `/search?`, `/share?`. It is a substring match, so `/registered-merchants` is skipped and `.docx`/`.xlsx` are not.
- `URLCollector.ok` also requires `same_domain` against the first seed's `site_root` (registrable-style root, so sibling subdomains such as `lifestyle.emiratesnbd.com` pass; `known-issues` 8).

## Page snapshot (`build_page_snapshot`)

Removes script/style/noscript/nav, plus `header`/`footer` only when they hold 5 or more links (site chrome; card headers and footers carry titles and validity). Takes the whole `body` text (not `main`/first `article`, `known-issues` 28), capped at `snapshot_text_cap` (500,000 chars; sent to the LLM in 50,000-char chunks, see `extraction-card-attribution`).
Also collects up to 15 headings per level h1-h4, 20 non-logo images and 20 CTA links ("shop now", "redeem", "view details", ...); the extractor prompt
uses the first 30 headings, 20 images and 20 CTA links.

## Gotchas

- A click can navigate the tab away (observed with a `More` button that runs `location.href`; `known-issues` 15). The load-more CSS pass goes back when the
  path changes and skips that label afterwards; the "+" JS path checks `page.url`; accordion clicks do not check. Add that check to any new click strategy.
- The function expects the caller to have navigated already (the workers `goto` first); it reads `page.content()` as snapshot 1.
- After URL paging stops on a duplicate page, the tab is left on the last candidate URL (observed: `...?page=2` with 1 snapshot returned).
- The browser JS lives in Python strings (`PLUS_BUTTON_JS`, `CHECKBOX_FILTERS_JS`, `CHECKBOX_TOGGLE_JS`, `_DISCOVER_FILTERS_JS`, `_PAGER_CONTAINER_JS`
  and inline strings). Test changes against a real page; there are no automated tests for them.
