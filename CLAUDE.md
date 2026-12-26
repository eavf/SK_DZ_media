# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

SK_DZ_media is a Flask web application that monitors Algerian news coverage of Slovakia-Algeria relations, and since 2027 also Tunisia, Niger, Mauritania and Senegal (one app and DB, articles separated by country). It fetches news via SerpAPI (Google News), extracts article content, stores it in MySQL, and provides a dashboard for reviewing and labeling articles.

## Commands

### Development

```bash
# Install dependencies
pip install -r requirements.txt
pip install -r requirements-dev.txt

# Run Flask dev server (uses .env for config)
python app.py

# Run via Docker
docker-compose up --build
```

### Tests

```bash
# Run all tests
pytest

# Run a single test file
pytest tests/test_config.py

# Run a single test
pytest tests/test_search_flow.py::TestDomainExtraction::test_extract_domain
```

### Data Pipeline (CLI scripts)

```bash
# Step 1: Search for news articles and save to bundle/
python search_flow_news.py

# Step 2: Extract article content from bundle and ingest into DB
python ingest_to_dz_news_reworked.py

# Step 3: Bulk-extract articles still missing content_text
python extract_bulk.py [--limit N] [--dry-run]
```

### Other scripts

```bash
python search_mfa_gov.py [--when 30d]          # Scrape MFA Algeria press releases (no SerpAPI)
python search_mfa_sites.py [--when 30d] [--country tn|ne|mr|sn]  # Same for the ministries of Tunisia, Niger, Mauritania, Senegal and their embassies covering Slovakia (no SerpAPI)
python refetch_article.py --article-id <id> [--keep-duplicates]  # Re-fetch and re-extract a single article (UI passes --keep-duplicates: duplicates are only reported)
python fix_serp_dates.py [--apply]             # Fix relative SerpAPI dates (dry-run by default)
python fix_html_dates.py [--domain D] [--apply]  # Re-fetch articles whose page date is >30 days older than the search date and repair template dates (dry-run by default)
python classify_existing.py [--no-text] [--apply] [--limit N]  # Backfill AI sport classification (dry-run by default; --no-text = articles that could not be fetched, by title and URL)
python source_relink.py [--apply]              # Relink google.com/goto articles to their real domain + remove URL duplicates (dry-run by default)
python translate_missing.py [--apply] [--limit N]  # Translate AR articles that have content_text but no content_text_fr (dry-run by default)
python normalize_url_scheme.py [--apply]        # Recompute stored url/final_url canonical+hash after canonicalization change http→https (dry-run by default)
python backfill_run_bundles.py [--apply]        # Fill run folder into runs.bundle_filename for old ingests (matches by article url_hash + time; dry-run by default)
python eval_ai_relevance.py export.csv [--limit N] [--model M]  # Measure LLM (NVIDIA API) agreement with manual SK–DZ relevance labels from /export/csv (export with `&text=1` adds `deleted` + `text` columns; the model gets the start of the text + windows around Slovak mentions, otherwise title+snippet; labels with note 'auto:' skipped); no DB, answers cached in <csv>.ai_<model>.csv
python ai_relevance.py [--apply] [--limit N]   # Backfill AI relevance suggestions for older unlabeled articles (dry-run by default; ~10–25 s/article)
python scheduler.py                            # Daily pipeline at SCHEDULE_TIME (default 04:30, TZ) + email notification
python setup_db.py                             # One-time DB init + first admin user
python create_admin.py [--role user|power|admin]
```

## Architecture

### Data Flow

```
SerpAPI (Google News)            MFA Algeria (Next.js JSON)
    ↓ search_flow_news.py            ↓ search_mfa_gov.py
bundle/*.json  (intermediate JSON files)
    ↓ extract_articles_reworked.py
ExtractionResult objects   (fetches URLs, extracts text via trafilatura)
    ↓ ingest_to_dz_news_reworked.py
MySQL database             (articles + sources tables)
    ↓ extract_bulk.py      (fills missing content_text, filters irrelevant)
    ↓ app.py (Flask)
Web dashboard              (browse, label, translate, export)
```

`scheduler.py` (container `dz-scheduler`) runs search → ingest → extract_bulk daily at `SCHEDULE_TIME` (`HH:MM` in `TZ`, default 04:30; was 15:00 until 11/2026) and emails a summary (`SMTP_*`, `NOTIFY_TO`). The email lists only articles passing `_EMAIL_FILTER_SQL`; below the counts, `fetch_breakdown()` / `_email_bucket()` say why the rest is missing (AI sport, duplicate, commercial, unreadable PDF/URL, irrelevant, deleted without Slovak context, text not fetched). Each article line carries the AI relevance suggestion (`digest.py`, needs migration 004). PDF articles (whole newspaper issues) are shown as `PDF <domain>[: title]` — Google's title is dropped when garbled by multi-column reading (`text_filters.is_garbled_title`) — with the text around the first Slovak mention instead of the snippet (`slovak_excerpt`). Language comes from `text_filters.detect_language()` (lowercased before langdetect: ALL-CAPS titles were detected as `de`); Tamazight (`ber`, `is_tamazight()`: `/tamazight-*` section in the URL, Tifinagh, or share of ɣ ɛ ḍ ṭ… letters; langdetect returned `et`/`id`) is translated by `translate_tamazight.py`, not by the Arabic backend (`translation_source()`); its forms of Slovakia (`TAMAZIGHT_SLOVAK_TERMS`) are added to the terms of the Slovak-context check, /browse filter, chart and highlighting by `slovak_context_terms()`; the search uses whole words (`TAMAZIGHT_QUERY_TERMS`) in Q2 only (`build_query()`, after the main Slovak terms, before the names) because Google truncates long queries; `lang_detected` comes from the stored text (`text_filters.text_language()`; NULL for texts under 100 letters and mojibake robot-check pages, then `language` guessed from the title applies), older articles are filled by `scheduler.backfill_text_language()` in each run. `app.LANG_SQL` = the language used by the `/browse` filter `lang` and by the per-country language overview on `/stats` (`build_language_stats()`: the country of the switcher, all countries side by side for `all`; `build_error_stats()` does the same for fetch errors with counts per language). Logs are in `logs/` on the server (`/volume1/docker/dz_news/logs/dznews.<script>.log`); the scheduler itself logs to stdout (`docker logs dz-scheduler`).

### Key Modules

- **config/config.py** — Central `Settings` dataclass loaded from `.env`. Two init modes: `init_context()` for Flask app factory, `init_cli()` for standalone scripts. All other modules import from here.
- **search_flow_news.py** — Builds SerpAPI queries with a multi-query fallback strategy (preferred domains → broad .dz search → fallback). Outputs JSON bundles to `./bundle/`. Uses SerpAPI engine `google_news` (`GOOGLE_NEWS_ENGINE`, `SERP_ENGINE` is ignored): engine `google` with `tbm=nws` rejects `site:` since 12 Oct 2026. The time window goes into the query as `when:Nd`, `-inurl:` is stripped, results are normalized to the old format (`source` name, `date` = `iso_date`, `stories` flattened) and results outside the window are dropped (Google ignores `when:` for multi-`site:` queries); `num` caps the result count. Transient SerpAPI errors ("We couldn't get valid results … try again later", `is_transient_serp_error()`) are retried `SERP_RETRIES` (2) times after `SERP_RETRY_DELAY` (60 s) with `no_cache=true`; remaining SerpAPI errors are logged as ERROR and stay in the bundle; `scheduler.serpapi_errors()` puts them into the daily email (subject `⚠ chyba SerpAPI`).
- **countries.py** — Countries of the monitoring (`config/countries.json`: code, name, TLD, known media `domains`, `media` + `search_terms` for the queries, `terms` for matching) and the country of an article, without AI. **The publishing medium decides**, mentions of other countries in the text do not. Order (`decide()`, stored as `article_countries.basis`): `manual` (set in the article detail, never overwritten) → `source` (`sources.country` set on /sources, else config domains, else TLD; exactly one country) → `copy` (foreign medium republished an article of a domestic medium that is in the DB — shingle comparison `text_filters.is_copy()`, 60 days, works in both arrival orders, PDFs excluded) → `topic` (foreign medium's own article: countries within 300 chars of a Slovak mention; found by Q1–Q3 → always also `dz`) → `query` (no text or real domain yet; `google.com/goto`). Nothing found = unassigned ("Nezaradené"), never deleted. `assign_many()` is called after ingest, after each fetch (`extract_bulk`, `refetch_article`) and after pasted content. Needs migration 006 (`countries_ready()`); without it everything behaves as before. Articles from before the migration are `dz` / `legacy`.
- **Other countries in the search** (`search_other_countries()` in `search_flow_news.py`): 2 SerpAPI queries per run for all of them together (free plan 250/month): `q4_<code>` = 4 selected media of one country, `q5_<code>` = Slovakia + another country without `site:`. Countries rotate daily (`countries_of_day()`), each is searched every 2nd day, the 7-day window covers the gap. Google News silently truncates long queries (12/2026: with 24 `site:` first, the Slovak terms were cut off and only the French word "or" = gold was left), so Slovak terms go first and `MAX_*` limits the members. Broad `site:.tn` returns mostly shops and ads. `skip_domains` (sport sites) are dropped before ingest. An error does not stop the run, it goes to the daily email. `--only-dz` skips these queries.
- **Arabic edition (`q2_ar`, `search_arabic()`)** — Google News returns only the edition given by `hl`; with `hl=fr` Arabic articles were missing completely (15 Nov – 26 Dec 2026, unnoticed). So every run has one more search: `build_query_arabic()` = `site:.dz` + at most 8 Arabic terms (from `search_terms.json` + `ARABIC_EXTRA_TERMS`; Slovakia first, politicians last) with `hl=ar`; results naming Slovakia go first, max `ARABIC_NUM` (40). Skipped when the run itself uses `hl=ar`; an error goes to the daily email. Tunisia and Mauritania (`ARABIC_COUNTRIES`) alternate French/Arabic edition in Q4/Q5 without extra searches (`edition_of_day()`, each edition every 8th day, hence window 14d). Quota (250/month): 5 searches/day, 6 with Q3; `quota_shortage()` reads the account (free) and skips Q4/Q5 when the rest is needed for Algeria until renewal. The daily email has counts per language (`scheduler.language_report()`, from the run bundles) and warns (subject `⚠ chýba arabčina`) when French or Arabic is missing in 2 runs in a row.
- **Q2 exclusions** — `Q2_EXCLUDED_SITES` go into the query as `-site:` (tidjara.dz, a company directory, filled all 20 results from 23 Dec 2026 and pushed other sites out); `blocklist_domains` (`url_cleanup.json`, `text_filters.is_blocked_domain()`) only filters returned results, before the cut to `--num`; `*.x.dz` = subdomains only, `blocklist_exceptions` win. `*.mfa.gov.dz` + exception `embbratislava.mfa.gov.dz`: only the ministry itself and the embassy in Bratislava are wanted, other embassies repeat the ministry's press releases. The dedicated ministry search covers 7 days (`MFA_WHEN`). A saved Q2 preset replaces the whole query incl. the exclusions. `scheduler.flooding_sites()` warns in the daily email when one site makes up more than half of the raw Q2/Q2_AR results (≥ 10 results; preferred domains and blocklist exceptions are not reported). Muted sources are not excluded in the query: they did not appear in Q2 in 39 runs and every `-site:` makes the query longer.
- **search_mfa_gov.py** — press releases of the Algerian ministry (`mfa.gov.dz`, Next.js JSON). The full text exists only in the Arabic version; FR/EN usually have just the title (119 of 120 releases, 12/2026). `scrape_mfa()` therefore reads the French and the Arabic list of each page (joined by `link`; the Arabic one contains the full text) and looks for Slovakia in both; if the Arabic list fails, only titles are checked (warning in the log). The bundle keeps the French URL and title. `article_data()` (called by `virtual_page()`) (also for releases, announcements and activities on `emb*.mfa.gov.dz`, same system) gives extraction the text of the page, or the Arabic text when the page has none — trafilatura used to store the site menu (articles from before 26 Dec 2026; re-fetch repairs them). Such an article has a French title and Arabic text: `translation_source()` translates it when either language is `ar`, `needs_translation()` skips titles/snippets without Arabic letters.
- **search_mfa_sites.py** — ministries of foreign affairs of the other 4 countries + their embassies covering Slovakia (12/2026: Tunisia – Budapest, no website found; Niger and Mauritania – Berlin; Senegal – Warsaw). Same principle as `search_mfa_gov.py`: each site is read directly, no SerpAPI; every daily run checks all 7 sites (`scan_sites(MFA_WHEN)` in `search_flow_news.py`, skipped by `--only-dz`), results go to the bundle as `mfa_<code>`, site status to `run.mfa_sites` → line in the daily email (`scheduler.official_sites_report()`, unreachable sites listed, subject unchanged). One reader per site (`SITES`): `diplomatie.gov.tn` is an empty React page, data come from its public JSON API `back.diplomatie.gov.tn` (category 6 = news, plus posts the ministry tagged with country 197 = Slovakia; category 7 announcements are not read: job competitions with scans inside 12 MB JSON, transfers got stuck); `diplomatie.gouv.ne` RSS (no news since 8/2024); `diplomatie.gov.mr` Drupal list without dates; `diplomatie.gouv.sn` Drupal list with dates (returned HTTP 500 on 26 Dec 2026; the parser was checked on archived pages). Slovakia is searched in the full text. Undated posts count as new from the day first seen (`bundle/mfa_sites_seen.json`, also prevents fetching them again). Embassy sites have all news on one page: `slovak_passages()` cuts out the paragraphs around each mention, URL = page + `?sprava=<key>`. `virtual_page()` (called at the start of `resolve_and_fetch()`) builds HTML for such URLs, for Tunisian articles and for releases of the Algerian ministry and embassies (`resolve_and_fetch(virtual=False)` = the real page), so extraction, refetch and API `/page` work. Commercial words are ignored on these sites (`is_official_site()`: "promotion des relations") and ingest does not merge their items by title (many are just "Communiqué" / "بيان"; `has_repeated_titles()`, also `mfa.gov.dz` and `embbratislava.mfa.gov.dz` — Google gives the embassy's posts the site name as title, so until 12/2026 only one post per run was stored). JSON responses are decoded as UTF-8 in `_fetch()` (charset guessing on large responses took minutes).
- **Q1 (preferred domains)** — `build_query_preferred()`: 4 Slovak terms first + 4 preferred domains, groups rotate daily (12 domains = every 3rd day). The old form with all 12 `site:` first returned no Slovak articles (12/2026). A saved Q1 preset overrides it; `check_query_length()` warns when a query has more than `MAX_MEDIA` sites.
- **Country in the UI** — switcher under the top menu on `/`, `/browse`, `/stats` (`COUNTRY_PAGES`, parameter `c` = code | `all` | `none`, remembered in the session, default `dz`); exports take `c` without changing the selection and apply the same filters as the list (incl. `ai`, `run`/`rstate`, `state`, publication date `pub_from`/`pub_to`); bars of the `/stats` chart (one per day/week of the period, `build_sk_timeline()`) link to `/browse` with that date range and must use the same conditions; a run list (`run=`) ignores the country so that counts match Process. Daily email: one email, sections per country. API: `country=` (default `dz`, so clients that do not send it see only Algeria as before), articles (list and detail) carry `countries`; the MCP server passes `country` through.
- **`/stats` numbers** — the cards count only non-deleted articles seen in the period (`last_seen_at`; "Z toho nových" = `first_seen_at`); deleted ones are listed below by reason (`REMOVED_REASON_SQL`; deletion for missing Slovak context has no note, so it cannot be told apart from manual deletion). The chart goes by publication date. "Z toho kópie" under the chart = the same text under another URL among the chart's articles (`build_copy_stats()`, `api.group_copies()`); reprints on other sites are deliberately kept as separate articles. `group_copies()` ignores stored ministry menus (`is_site_menu()`).
- **extract_articles_reworked.py** — Fetches URLs, extracts content via trafilatura, detects language/dates/topics, returns `ExtractionResult` dataclasses. Handles dedup by URL canonicalization: `canonicalize_url()` (the single definition, also imported by ingest) forces `https`, strips `www.`, tracking params (`url_cleanup.json`) and trailing slash; it is a dedup key only, fetching uses `url`/`final_url`. Changing its rules requires recomputing stored hashes (`normalize_url_scheme.py`). Fetch timeout is `FETCH_TIMEOUT` (15 s connect / 60 s read). University repositories on DSpace 7 return an empty Angular page (`<title>DSpace</title>`) for file links; `is_dspace_shell()` detects it and `dspace_content_url()` fetches the file via the REST API (`/server/api/core/bitstreams/<uuid>/content`, or `search/byItemHandle` for old `/bitstream/handle/…` URLs); `final_url` stays the original link. On HTTP 403 (bot protection such as Akamai/Cloudflare that fingerprints `requests`) it retries via `curl_cffi` impersonating Chrome; its errors are re-raised as `requests.HTTPError`. Relay: `FETCH_RELAY_PROXY` (HTTP proxy — tinyproxy on a device in Algeria reached over VPN, e.g. `http://<relay-ip>:8888`; setup in DEPLOYMENT.md) — domains in `FETCH_RELAY_DOMAINS` (aps.dz, elmoudjahid.dz; unreachable from SK) are fetched through it first (when the proxy is unreachable — connection error, VPN down — they are tried directly; a direct 403/451 is then stored as `NETWORK_UNREACHABLE`, which is retried, not as a permanent 403), other URLs fall back to it on timeout, connection error or 403/451 (`RELAY_TIMEOUT` 10/90 s, lossy DZ→SK link); if the relay is down or also blocked, the original error is raised. Applies to everything using `resolve_and_fetch` (extract_bulk, refetch, API `/page`, MCP `fetch_article_page`).
- **Publication date** (`extract_articles_reworked.py`, used by `extract_bulk` and `refetch_article`) — `html_published_date()` reads page metadata with trafilatura `extensive=False`; the default mode guesses from any text and stored template dates (aps.dz: 2024-03-04 from the menu JSON, one3.news: 2013-01-01). aps.dz has its own regex: only the displayed article's `publish_date` is followed by `fulltext` (UTC → day in Algiers). `<meta itemprop="copyrightYear">` is dropped when it produced 1 January (sarih.dz: the library turned the year into 2026-01-01 and stopped looking at `<time datetime>`). `UNRELIABLE_DATE_DOMAINS` (elmoudjahid.dz, casbahtribune.dz) ignores the page date. `choose_published()`: page date newer than the search date → search date (`published_conf='search'`), older → page date (`absolute`), none → search date.
- **ingest_to_dz_news_reworked.py** — Maps `ExtractionResult` → MySQL. Handles source upserts and dedup: by `url_hash` against the DB, by (domain, normalized title) only within one bundle. Each article is upserted in its own savepoint — a DB error skips that article (logged as ERROR) instead of aborting the whole ingest. `url_canonical`/`final_url_canonical` are stored truncated to 1024 chars (`fit_canonical()`, column size; `google.com/goto` links can exceed it), hashes are computed from the full canonical URL. `gsessionid` (changes on every Google search) is in `drop_query_keys`. `content_hash` dedup happens after extraction (`mark_content_duplicate`).
- **extract_bulk.py** — Extracts articles where `content_text IS NULL`. Articles without Slovak context are soft-deleted, commercial content gets `relevance=0` (words from `title_bad_words` searched in title + snippet only — the full text gave false positives like "à tout prix"), failures are stored in `fetch_error`. Transient errors (timeout, network, 429, 5xx, `ROBOT_CHECK` = reCAPTCHA page served with status 200, `is_robot_check()`; it used to be stored as the article text) are retried after `RETRY_AFTER_DAYS` and `--retry-blocked` retries 403/timeouts, but only for articles first seen within `RETRY_MAX_AGE_DAYS` (30) — older ones count as failed and are retried only manually (refetch). URLs matching `bad_path_markers` (`url_cleanup.json`, e.g. `/match-results/`, `/tag/`) that become visible only after a `google.com/goto` redirect get `relevance=0` + note `auto: URL (<marker>)` like at ingest (`find_bad_path_marker()` in `extract_articles_reworked.py`, shared with ingest), status `bad_url` — text is stored, AI and translation skipped. Unreadable PDFs (`PDF_EXTRACTION_EMPTY` = scan, `PDF_LEGACY_ENCODING` = old QuarkXPress AXt Arabic fonts; `UNREADABLE_PDF_ERRORS`) are soft-deleted with `relevance=0` and note `auto: PDF bez textu (…)` unless manually labeled — OCR was tested (tesseract ara) and judged not worth it (11/2026).
- **classify_ai.py** — AI check "is this sports news?" via NVIDIA API (build.nvidia.com, OpenAI-compatible, `NVIDIA_API_KEY`, `NVIDIA_MODEL`). Called from `extract_bulk.py` (before translation) and `refetch_article.py`. Sports articles get `ai_label='sport'`, soft delete, `relevance=0`, note `auto: sport (AI) – <reason>`. Tamazight articles are translated first and both the sport check and the relevance suggestion read the French translation (the model took an APS article about the intergovernmental committee for football, 12/2026); without a translation they wait. Each article is classified once (`ai_checked_at`); articles with manual `relevance` are never touched; API failures leave the article unclassified for a later retry. Rows are never hard-deleted so `url_hash` dedup prevents re-ingest. Articles whose text could not be fetched are judged by title, URL and snippet at the end of each `extract_bulk` run (`classify_without_text()`, 30 per run, newest first; note `auto: sport (AI, bez textu) – …`): until 12/2026 they skipped every filter and stayed in /browse. Those naming Slovakia in title/snippet are left alone; `ai_label='other'` with `ai_checked_at` NULL = judged without text, so the text is still judged if a later fetch succeeds. Browse filter `del=ai` shows AI-excluded articles.
- **ai_relevance.py** — AI *suggestion* whether an article is relevant to Slovakia / SK–DZ relations (LLM via NVIDIA API, same `NVIDIA_API_KEY`; `AI_RELEVANCE_MODEL`, default `nvidia/nemotron-3.5-super-vl-120b-a12b`). Called from `extract_bulk.py` after the sport check (plus a small backfill batch per run, `AI_RELEVANCE_BATCH`, default 20) and from `refetch_article.py`. Stores `ai_relevance` (1/0), `ai_relevance_conf`, `ai_relevance_reason`, `ai_relevance_at` (migration `004_ai_relevance.sql`); it never changes `relevance` or `deleted_at` — the user decides. Only active, manually unlabeled articles with text, assessed once; domains in `AI_RELEVANCE_SKIP_DOMAINS` (default none since 26 Dec 2026, was `mfa.gov.dz`) are skipped, and so are releases of the Algerian ministry and embassies stored with the site menu instead of text (`has_menu_instead_of_text()`) until they are re-fetched. The model gets title, snippet and a text excerpt (start + windows around Slovak mentions, `text_excerpt()`); rules in `SYSTEM_PROMPT` follow the user's labeling (sport, ads, pages without content, Algerian diaspora elections → not relevant). Without the migration the step is silently skipped and the UI shows nothing. Browse filter `ai=1|0|none`, pills in the list, row in article detail. Measured with `eval_ai_relevance.py` (shares the prompt): 88 % agreement with manual labels outside mfa.gov.dz (12/2026, 120 articles; 94 % without 8 older labels that contradict the prompt rules; the previous model had 95 % in 11/2026).
- **source_relink.py** — SerpAPI sometimes returns only a `google.com/goto?url=…` redirect, so ingest files the article under `google.com`. After fetch, `relink_source()` (called from `extract_bulk.py` and `refetch_article.py`) moves the article to the domain of `final_url` (on HTTP errors `final_url` is taken from the error response). After every fetch, `mark_url_duplicate()` (also called from both) looks for another active article with the same URL in any `url_hash`/`final_url_hash` combination (so a direct link arriving after a `goto` one is caught too; a `final_url` that is a homepage, language root or listing page — category, tag, rubrique, archive, page — is ignored, `LISTING_RE`). The newer one is soft-deleted with note `auto: duplikát #<id>`; manually labeled articles are kept. `mark_content_duplicate()` (after successful extraction in `extract_bulk.py`, before AI classification/translation, and in `refetch_article.py`) catches the same article under a different URL (AMP, other category): same `content_hash` on the same domain, text ≥ 500 chars (`MIN_DUP_TEXT_CHARS`, shorter texts are usually failed extraction) and the first 40 chars of the normalized title equal (`titles_match`, `TITLE_PREFIX_CHARS` — failed extraction can return the same site menu for different articles, e.g. alaraby.co.uk); note `auto: duplikát #<id> (text)`. Manual actions in the UI (fetch button, pasted content via `set_content` — `content_hash` is `SHA2(…,256)` like everywhere else) never auto-delete: `find_possible_duplicates()` only flashes a warning and the article detail shows a "Možné duplikáty" box (URL, text, similar title on the same domain; deleted ones included). Automatic title matching is deliberately not used (recurring titles like embassy homepages, generic PDF titles). `python source_relink.py [--apply]` backfills old articles: resolves missing `final_url` of active `google.com` articles from Google's `Location` header (target site is not fetched), relinks them and removes URL and text duplicates; the dry-run runs everything in one transaction and rolls back.
- **translate.py** — AR→FR translation with four backends: `local` (MarianMT service at `TRANSLATOR_URL`), `deepl`, `azure`, `nvidia` (LLM via build.nvidia.com, `NVIDIA_TRANSLATE_MODEL`, default `nvidia/nemotron-3.5-super-vl-120b-a12b` with reasoning disabled; long texts are split into ~3000-char chunks). The backend chosen in the admin UI is stored in `config/translator_backend` (gitignored) and overrides `TRANSLATOR_BACKEND` from `.env`.
- **translate_tamazight.py** — approximate Tamazight → French translation by an LLM (NVIDIA API, `TAMAZIGHT_TRANSLATE_MODEL`, default `qwen/qwen4-35b-a3b`, ~1 min per article) with a glossary of APS official phrases (`config/tamazight_glossary.json`: `lat`, `ar`, `fr`; read on every call). All three APS scripts: Tifinagh is transliterated to Latin first, Arabic script has its own glossary column. Weekdays and months are replaced in code (`fill_dates()`; the model confused them). `content_text_fr` starts with a note; `missing_names()` (Latin/Tifinagh only) lists names absent from the translation, a sign of invented content outside diplomatic topics. Failed ones are retried by `extract_bulk.translate_pending_tamazight()`. Tested 12/2026: Azure, DeepL and Google Cloud lack the language, NLLB-200 was unusable, the default Nemotron added sentences.
- **app.py** — Flask app with ~53 routes. Uses SQLAlchemy `text()` queries directly (no ORM models). Filter state is built as SQL fragments via helper functions. Route groups:
  - browse / stats / export (CSV, Word), errors
  - article detail, label, edit, fetch, translate, set_content, delete/undelete
  - search (SerpAPI, MFA) and process (ingest, extract_bulk as background jobs, `/process/job/<id>`); the Process run table joins `bundle/runs/<run>/news_bundle.json` with `runs.bundle_filename` (`run_XXX/news_bundle.json`, written by ingest via `bundle_label()`) and shows per run: ingest count/time, new, extracted, errors, pending, removed articles; each number links to `/browse?run=<run_dir>&rstate=<new|extracted|errors|pending|removed>` (filter in `build_filters`, same definitions as the stats)
  - sources (create, note, avoid/unavoid), users
  - `/admin/queries`, `/admin/search-terms`, `/admin/maintenance` (translator backend, fix-dates, DB backup/restore)
- **service_status.py** — State of external services for the dashboard panel "Externé služby" (`GET /services/status`, logged-in users only, loaded by JS after the page; `?refresh=1` = check now, at most once per `MIN_REFRESH` 60 s). Checks real use in parallel within `CHECK_DEADLINE` (25 s): SerpAPI account (does not consume searches), each AI model (short prompt, empty answer = failure; the same model is checked once), active translator (one word), DeepL usage if a key is set, SMTP login (no mail sent), relay. Statuses `ok|warn|bad|off`; the relay and the unused DeepL are at most `warn`. Result cached for `CACHE_TTL` (30 min) in `bundle/service_status.json` (shared by gunicorn workers) with `last_ok` and `since`. Error texts are our own — `requests` exceptions contain URLs with keys, never display them. Checks run when somebody opens the dashboard and after every daily run: `scheduler.service_problems()` puts `problems()` into the daily email (subject `⚠ výpadok služby`).
- **task_status.py** — live state of search / ingest / text download in the dashboard boxes "Hľadať" and "Spracovať" (`GET /tasks/status`, role `power`, polled by JS every 4 s while something runs, otherwise 30 s). The scripts themselves write it (`start()` → `progress()` → `finish()`) to `bundle/task_<search|ingest|extract>.json`, so runs from the web and from `dz-scheduler` (env `TASK_TRIGGER`) are both covered. "Running" = the process holds a lock on `bundle/task_<name>.lock`, released by the kernel even after a crash or container restart; started, not finished and no lock = failed. A write error never stops the script; `--dry-run` is not recorded.
- **ai_fallback.py** — Backup LLM providers for the sport check and the relevance suggestion. `with_fallback()` (called from `classify_ai._call_ai()` and `ai_relevance._assess_counted()`) sends the same prompt to the backups when the NVIDIA model fails in any way (HTTP error, 429, timeout, empty or invalid answer): first `AI_FALLBACK_*`, then `AI_FALLBACK2_*`, each with its models in order; if all fail, the original error is raised and the article waits for the next run. After 2 consecutive failures NVIDIA is skipped for 15 min. Groq (`gsk_…`) and OpenRouter (`sk-or-…`) are recognised by the key (address and default models in `KNOWN`); another OpenAI-compatible provider needs `_BASE_URL` and `_MODELS`. Own request cap `…_DAILY_LIMIT` (Groq default 75, 0 = do not use): rolling 24 h, all models and retries together, counted before sending in `bundle/ai_usage.json` under a file lock (shared by web and scheduler, separate on each machine); a broken or unwritable counter blocks the provider instead of exceeding the cap. Calls to Groq are at least 10 s apart (`GROQ_INTERVAL`; free limits per model: 10 requests and 8000 tokens per minute, 100 requests and 200,000 tokens per day), others 3.2 s. On its own 429 a provider is retried once after `Retry-After` (≤ 30 s), except OpenRouter, whose free models are mostly overloaded for everybody and failed attempts use up the 50/day quota. The status check only verifies the key and that the models are still offered (no question asked), so an overloaded model still shows as ok. `eval_ai_relevance.py` and NVIDIA translation do not use the backups. Tests blank these variables in `conftest.py` (`app.py` loads `.env`).
- **api.py** — Read-only JSON API blueprint (`/api`) for AI agents. Auth: `API_KEYS` from `.env` (comma-separated) via `Authorization: Bearer <key>` or `X-API-Key`; without keys the API returns 503. Endpoints: `GET /api/articles` (period `from`/`to`, default last 7 days, `date_field=found|published`, filters `relevance`, `topic` (computed from `topics.json` keywords), `lang`, `source`, `has_text`, `include_text`, `limit`/`offset`), `GET /api/articles/<id>` (full text), `GET /api/articles/<id>/page` (fetches the original page live via `resolve_and_fetch` → trafilatura text, else whole visible page text `html2txt`, or PDF Slovak pages; read-only, nothing stored; list items carry `fetch_error` when text is missing; copies — the same text under another URL, e.g. updated versions on radioalgerie.dz, which exact `content_hash` dedup misses — are merged by `group_copies()`: 5-word shingles, ≥ 80 % of the shorter text contained in the longer, texts ≥ 150 shingles, PDFs excluded (whole newspaper issues); the longest version stays with the others in `copies`, `copies_merged` in the response, `copies=1` disables), `GET /api/meta`, `GET /api/openapi.json` (public). Deleted articles are never returned.
- **mcp_server.py** — MCP server (`mcp` SDK 2.x, `requirements-mcp.txt`, installed in the image) exposing tools `list_articles`, `get_article`, `fetch_article_page` (fallback when Claude's own web fetch of `url` fails), `get_filters` over the REST API (`list_articles` returns copies merged, `include_copies` to list them), `zadanie_prehladu` (returns the overview brief so a short chat message like "prehľad 14 dní" is enough; the server instructions tell Claude to call it first), and prompt `prehlad_sk_dz` (args `dni`, `zameranie`, `krajina`; `build_overview_prompt()` — what counts as relevant, search the web too with terms from `config/search_terms.json` + `sources.json` for Algeria and `config/countries.json` for the others, fixed output sections incl. articles missing from the DB). Country: `list_articles(country=)` and `krajina` in the overview (code, name or `all` = one section per country, `pick_countries()`; unknown → error); default is Algeria only, so older chats behave as before. Two modes: stdio on the AI client's machine (`DZ_API_URL` + `DZ_API_KEY`), or remote `--http` in container `dz-mcp` (streamable HTTP, stateless, `127.0.0.1:5090`, behind a DSM HTTPS reverse proxy) for claude.ai custom connectors. `TokenAuth` ASGI wrapper accepts `/mcp/<key>` (claude.ai cannot send headers) or `/mcp` with `Authorization: Bearer`; keys `MCP_TOKENS`, default `API_KEYS`; anything else → 404; `/health` → ok; uvicorn access log is off (it would log the key). Setup steps in `DEPLOYMENT.md`.
- **account_requests.py** — people without an account ask for one at `/register` (public; link on the login page); any admin approves (chooses the role) or rejects on `/users` (`/account-request/<id>/approve|reject`), pending count is in the top bar. The applicant chooses username and password in the form, only the hash is stored and moved to `users` on approval, so no password is ever sent. Rejection deletes the row with all personal data; deleting the user deletes the approved request (FK cascade), which holds the name and organization shown on `/users`; the e-mail is copied to `users.email`, which an admin can edit for any account (`/user/<id>/email`). The e-mail is required for new accounts (web form, request, `create_admin.py`) and cannot be cleared; accounts from before the migration have NULL and work normally, `/users` shows how many are missing. Abuse limits are global (`MAX_PENDING` 20, `MAX_PER_HOUR` 5; the client IP is unknown behind the proxy) plus a honeypot field; usernames are restricted (`USERNAME_RE`) because they appear in inline `confirm()`. E-mails via `mailer.py`: new request → `NOTIFY_TO` (no link: the Host header of an anonymous request can be forged), approval → applicant, rejection → only when the admin ticks it. Needs migration 007 (`requests_ready()`); without it `/register` is 404 and the link hidden. The session cookie is `SameSite=Lax` (no CSRF tokens in the app).
- **digest.py** — layout of the daily e-mail for both the full version (`NOTIFY_TO`, with alerts on top and "Technický súhrn" at the end) and subscribers: `Digest` → `subject()`, `render_text()`, `render_html()` (multipart/alternative; inline styles and tables because of Outlook/Gmail; everything from articles is escaped, only http(s) links). The title is the link, `google.com/goto` is replaced by `final_url`, articles rated irrelevant by AI go last in their country, greyed. `PUBLIC_URL` in `.env` = address of the web app, needed for the links to account settings and the article record (the scheduler has no request to take it from); empty = no such links. The AI reason stays in English on purpose: asked for Slovak, the model kept its decisions but wrote embarrassing mistakes ("smiešna komisia" for commission mixte, 12/2026). A rendering error falls back to a plain list.
- **subscriptions.py** — any logged-in user can switch on the daily article overview for their own account ("Môj účet" = `/account/password`, `POST /account/daily-email`, column `users.daily_email`, migration 008; an admin can switch it for anybody on `/users`, `POST /user/<id>/daily-email`; address = `users.email`, editable only by an admin). `scheduler.send_subscribers()` runs after the full e-mail to `NOTIFY_TO`: one separate message per subscriber (they do not see each other), the same articles without technical warnings (`digest.py`); nothing is sent when there are no articles or the pipeline failed; addresses in `NOTIFY_TO` are skipped.
- **Roles** — hierarchy `user < power < admin` (`User.has_role()`), decorators `user_required`, `power_required`, `admin_required`. Nothing is public except the login page and the account request form `/register`: `require_login()` (before_request, `_PUBLIC_ENDPOINTS`) also covers new routes without a decorator; `/api` has its own keys. `user` reads, re-fetches and translates single articles; search, process, labeling and exports need `power`. Templates hide what the role cannot do with `can('power')`. `safe_next()` allows only local paths after login. Passwords: every logged-in user changes their own at `/account/password` (current password required, min. `MIN_PASSWORD_LEN` 8 chars); admin on `/users` can force a change (`/user/<id>/force-password`, column `users.must_change_password`) or set a temporary password (`/user/<id>/reset-password`, also forces the change); new users get the force flag by default. `enforce_password_change()` (before_request) redirects a forced user to `/account/password` (only logout allowed; `/api` untouched). Columns come from migration `005_user_password_change.sql` (`password_columns_ready()`); without it only own password change works. "Môj účet" and (admin) "Používatelia" are in the top bar.

### Configuration

All config comes from `.env` (loaded via python-dotenv). Key variables:
- `SERPAPI_KEY` — Required for news search
- `DB_HOST/PORT/NAME/USER/PASS` — MySQL connection
- `PREFERRED_DOMAINS` — CSV of prioritized Algerian news domains
- `FLASK_PORT`, `FLASK_SECRET_KEY`
- `SERP_HL/GL/NUM/WHEN` — SerpAPI search defaults (`SERP_ENGINE` is ignored by `search_flow_news.py`, which always uses `google_news`)
- `TRANSLATOR_BACKEND`, `TRANSLATOR_URL`, `DEEPL_API_KEY`, `AZURE_TRANSLATOR_KEY/REGION`, `NVIDIA_TRANSLATE_MODEL` — translation
- `SCHEDULE_TIME` — daily scheduler run (`HH:MM`, default 04:30)
- `SMTP_HOST/PORT/USER/PASS`, `NOTIFY_TO` — scheduler email notifications; `PUBLIC_URL` — web address for links in them
- `NVIDIA_API_KEY`, `NVIDIA_MODEL`, `AI_CLASSIFY_ENABLED`, `AI_CLASSIFY_DELAY` — AI sport classification (disabled without key)
- `AI_RELEVANCE_ENABLED`, `AI_RELEVANCE_MODEL`, `AI_RELEVANCE_SKIP_DOMAINS`, `AI_RELEVANCE_BATCH` — AI relevance suggestion (defaults work without setting them)
- `AI_FALLBACK_API_KEY`, `AI_FALLBACK2_API_KEY` (optionally `…_BASE_URL`, `…_MODELS`, `…_DAILY_LIMIT`) — 1st and 2nd free backup for AI when NVIDIA fails (Groq, OpenRouter; empty key = off)
- `API_KEYS` — keys for the read-only `/api` (empty = API disabled)
- `MCP_TOKENS`, `MCP_PORT` — remote MCP server keys (default `API_KEYS`) and port (5090)
- `FETCH_RELAY_PROXY`, `FETCH_RELAY_DOMAINS` — fetch relay via an HTTP proxy in Algeria (empty proxy = off)
- `EXTRACT_MAX`, `EXTRACT_ONLY_MISSING`, `LOG_FILE/LEVEL/PREFIX`
- There is .env.local file, where are put variables for development PC and server 
- See `.env.example` for the full list.

Static config files in `config/`:
- `sources.json` — Preferred domain list
- `ranking.json` — Per-domain quality scores
- `countries.json` — Monitored countries: media, terms, sport sites to skip (`countries.py`)
- `topics.json` — Keyword lists (French/English/Arabic) for politics, economy, security
- `url_cleanup.json` — Query params stripped from URLs before dedup
- `queries.json`, `search_terms.json` — Search query presets and terms (editable via `/admin/queries`, `/admin/search-terms`)

`deploy.sh` is not tracked in git (server-specific); the template is `deploy.sh.example`. See `DEPLOYMENT.md`.

### Test Setup

`tests/conftest.py` injects a fake `Settings` object into `config._CACHED` **before** other modules are imported, preventing any real filesystem or DB access. Tests use `pytest-mock` for mocking HTTP calls and SerpAPI.

### Database

MySQL with utf8mb4 (MariaDB 11.4). Every connection sets `time_zone` to the process' UTC offset (`TZ`, `Africa/Algiers`) in `get_db_engine()`, so `NOW()` matches run folder names (MariaDB on Synology runs in CET/CEST; rows written before 11/2026 in summer are 1 h ahead). Main tables: `articles`, `sources`, `runs`, `run_articles`, `article_countries`, `users`. Schema and migrations live in `migrations/` (`000_init_schema.sql`, `001_add_users.sql`, `002_user_roles.sql`, `003_ai_classification.sql`, `004_ai_relevance.sql`, `005_user_password_change.sql`, `006_countries.sql`, `007_account_requests.sql`, `008_daily_email.sql`). The app uses soft-delete (`deleted_at` timestamp) and domain muting (`sources.is_avoided`).

#### Table: `articles`

```sql
CREATE TABLE `articles` (
  `id`                   bigint(20) NOT NULL AUTO_INCREMENT,
  `source_id`            int(11) NOT NULL,                          -- FK → sources.id
  `url`                  text NOT NULL,
  `final_url`            text DEFAULT NULL,
  `final_url_canonical`  varchar(1024) DEFAULT NULL,
  `final_url_hash`       char(64) DEFAULT NULL,
  `url_canonical`        varchar(1024) NOT NULL,
  `url_hash`             char(64) NOT NULL,                         -- UNIQUE, dedup key
  `title`                text DEFAULT NULL,
  `normalized_title`     text DEFAULT NULL,
  `title_hash`           char(64) DEFAULT NULL,
  `published_at_text`    varchar(64) DEFAULT NULL,
  `published_at_real`    datetime DEFAULT NULL,
  `published_conf`       varchar(12) DEFAULT NULL,
  `snippet`              text DEFAULT NULL,
  `language`             varchar(10) DEFAULT NULL,
  `lang_detected`        varchar(10) DEFAULT NULL,
  `extraction_ok`        tinyint(1) NOT NULL DEFAULT 0,
  `source_label`         varchar(255) DEFAULT NULL,
  `first_seen_at`        datetime NOT NULL DEFAULT current_timestamp(),
  `last_seen_at`         datetime NOT NULL DEFAULT current_timestamp(),
  `fetched_at`           datetime DEFAULT NULL,
  `http_status`          int(11) DEFAULT NULL,
  `fetch_error`          text DEFAULT NULL,
  `content_text`         mediumtext DEFAULT NULL,
  `content_hash`         char(64) DEFAULT NULL,
  `ingestion_engine`     varchar(30) DEFAULT NULL,
  `ingestion_query_id`   varchar(10) DEFAULT NULL,
  `ingestion_rank`       int(11) DEFAULT NULL,
  `relevance`            tinyint(4) DEFAULT NULL,                   -- labeling: NULL/0/1/2
  `relevance_note`       varchar(255) DEFAULT NULL,
  `deleted_at`           datetime DEFAULT NULL,                     -- soft delete
  `content_text_fr`      longtext DEFAULT NULL,
  `snippet_fr`           text DEFAULT NULL,
  `ai_label`             varchar(20) DEFAULT NULL,                  -- AI classification: 'sport' | 'other' | NULL
  `ai_checked_at`        datetime DEFAULT NULL,                     -- when classified (once per article)
  `ai_relevance`         tinyint(4) DEFAULT NULL,                   -- AI suggestion 1/0 (migration 004, never changes relevance)
  `ai_relevance_conf`    tinyint(4) DEFAULT NULL,                   -- model confidence 0–100
  `ai_relevance_reason`  varchar(255) DEFAULT NULL,
  `ai_relevance_at`      datetime DEFAULT NULL                      -- when assessed (once per article)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;
```

#### Table: `article_countries` (migration 006)

`article_id` (FK, ON DELETE CASCADE), `country` (`dz`/`tn`/`ne`/`mr`/`sn`), `basis`; PK (`article_id`, `country`). `sources.country` = manually set country of the medium (NULL = automatic).

#### Table: `account_requests` (migration 007)

`id`, `username` (UNIQUE), `password_hash` (NULL after approval), `full_name`, `email`, `organization`, `reason`, `created_at`, `user_id` (NULL = pending; FK → users, ON DELETE CASCADE), `decided_at`, `decided_by`.

#### Table: `users`

`id`, `username` (UNIQUE), `password_hash`, `role` (`user`/`power`/`admin`, CHECK constraint), `created_at`, `must_change_password` (tinyint, default 0), `password_changed_at` (migration 005), `email` (migration 007), `daily_email` (migration 008).

### Docker

`docker-compose.yml` defines three containers from image `eavfeavf/dz-news`, both with `network_mode: host` to reach a Synology-hosted MySQL instance:
- `dz-app` — runs as a non-root user on port 5088 via gunicorn (2 workers, 4 threads)
- `dz-scheduler` — runs `python scheduler.py`
- `dz-mcp` — runs `python mcp_server.py --http` (remote MCP server, no DB access, calls the API of `dz-app`)

`entrypoint.sh` waits until MariaDB accepts connections before starting the main command.
