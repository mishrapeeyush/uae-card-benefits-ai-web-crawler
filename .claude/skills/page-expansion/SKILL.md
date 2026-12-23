---
name: page-expansion
description: Use when working on pagination, Load-More and "+" buttons, infinite scroll, accordions, filter chips or checkbox filters, structural_fingerprint, SKIP and same_domain link filtering, the browser-side JS strings in scrap.py, or when a crawl is slow, loops, or misses offers on a page.
---

# Page-expansion engine (`paginate_and_collect_html`)

Runs on every page in both Stage 1 and Stage 2 and returns a list of `(url, html)` snapshots. It is the main cost driver. Order:

1. `expand_initial`: lazy-scroll up to `scroll_rounds` (8); `click_load_more_until_settled` (CSS selectors in `LOAD_MORE_SELECTORS`,
   then the JS "+" detector `PLUS_BUTTON_JS`) until body text stops growing (`load_more_growth_tolerance` 100 chars, 2 stale rounds,
   `max_load_more_iterations` 40); then accordions (`ACCORDION_SELECTORS`, cap `max_accordion_clicks` 25). Returns whether a load-more
   was clicked.
2. `_paginate_by_url`: increments a page-like query param (`PAGE_PARAM_KEYS`: page, p, pg, pageNo, pageNum, page_number, currentPage;
   `start`/`offset`/`from` were removed, `known-issues` 9) or a `/page/N` path segment, by 1. Stops on HTTP >= 400, duplicate fingerprint or `max_pagination_pages`.
3. If still one page: `_paginate_by_click` (rel=next link, next-arrow selectors, then numbered "current+1" using an active marker).
4. If still one page: `_sweep_numbered_pages_fp` (elided pagers such as `1 2 3 … 23` with no active marker; re-discovers visible numbers
   after each click).
5. If still one page and no load-more was clicked: guess `?page=2` (`_first_url_with_page_param`).
6. Unless the URL is strictly LEAF: `_enumerate_filter_views` (button/anchor/tab groups, up to 6 groups; groups inside `header`/`footer`/`[role=banner|contentinfo|menu]`,
   and groups where every item is a link to another page, are treated as site navigation and skipped) and
   `_enumerate_checkbox_filters` (sidebar checkboxes). Chips run concurrently, each in its own fresh tab (`_chip_view`; `filter_parallel_tabs` 3 per page, `filter_tabs_total` 6 process-wide via `_get_chip_tab_sem`). Per chip: open the start URL, `expand_initial`, click, settle, exhaust
   load-more, then paginate under that state. Cap `max_filter_chips` 60, counted separately in each of the two enumerators. Also `page_expand_budget_s` (240 s from the start of
   `paginate_and_collect_html`; no new chip starts after it), and a view is kept only if >= 10% of its text lines are new (`_is_novel`); 3 non-novel views in a row
   end that group. API responses intercepted during chip views are not collected (the chip tabs have no listener). Checkbox enumeration is still sequential on the page's own tab.
   Popups: clicks (e.g. the "+" buttons on lifestyle.emiratesnbd.com) open card pages in new windows; `_guard_context` closes every page not opened through `_new_tab`
   (146 leaked windows and 25 s navigation timeouts before; 3 left after). All tabs must be created with `_new_tab`. Measured on real pages (2026-12): ADIB's 404 page spent 160 s clicking menu items before, 23 s after; Mashreq tabs (Accounts, Cards, Loans, Transfers)
   are still found as real content views; a synthetic site's redundant category chips were dropped.

Every strategy dedupes on `structural_fingerprint`: an md5 of the text of result-like containers (`main`, `article`, `[class*=deal|offer|card|tile|result|item]`,
`li`, `tr`; 10-800 chars; nav/header/footer removed; first 300 chunks). `settle_after_pagination` polls it until it differs from the
previous fingerprint and is stable for `pagination_stable_polls` (2) polls within `pagination_content_timeout` (6 s). It never clicks.

## Link filtering

- `SKIP` regex drops non-page links: `.pdf|.zip|images|video|.exe|.doc|.xls`, `mailto:`, `tel:`, `javascript:`, `/login`, `/signup`,
  `/register`, `/logout`, `/search?`, `/share?`. It is a substring match, so `/registered-merchants` is skipped and `.docx`/`.xlsx` are not.
- `URLCollector.ok` also requires `same_domain` against the first seed's `site_root` (registrable-style root, so sibling subdomains such as `lifestyle.emiratesnbd.com` pass; `known-issues` 8).

## Page snapshot (`build_page_snapshot`)

Removes script/style/noscript/header/footer/nav/aside, then takes text from `main`, else `article`, else `body`, capped at `snapshot_text_cap` (500,000 chars; sent to the LLM in 50,000-char chunks, see `extraction-card-attribution`).
Also collects up to 15 headings per level h1-h4, 20 non-logo images and 20 CTA links ("shop now", "redeem", "view details", ...); the extractor prompt
uses the first 30 headings, 20 images and 20 CTA links.

## Gotchas

- A click can navigate the tab away (observed with a `More` button that runs `location.href`; `known-issues` 15). Only the "+" JS path checks `page.url`
  and goes back. Add that check to any new click strategy.
- The function expects the caller to have navigated already (the workers `goto` first); it reads `page.content()` as snapshot 1.
- After URL paging stops on a duplicate page, the tab is left on the last candidate URL (observed: `...?page=2` with 1 snapshot returned).
- The browser JS lives in Python strings (`PLUS_BUTTON_JS`, `CHECKBOX_FILTERS_JS`, `CHECKBOX_TOGGLE_JS`, `_DISCOVER_FILTERS_JS`, `_PAGER_CONTAINER_JS`
  and inline strings). Test changes against a real page; there are no automated tests for them.
