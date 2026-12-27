# DZ News Monitor

> **Language / Jazyk / Langue:** [English](#english) · [Slovenčina](#slovenčina) · [Français](#français)

![Docker Image](https://img.shields.io/docker/v/eavfeavf/dz-news?label=Docker%20Hub&logo=docker)
![Python](https://img.shields.io/badge/Python-3.12-blue?logo=python)
![Flask](https://img.shields.io/badge/Flask-3.x-lightgrey?logo=flask)
![MariaDB](https://img.shields.io/badge/MariaDB-11.4-blue?logo=mariadb)
![License](https://img.shields.io/badge/license-MIT-green)

---

## English

### About

**DZ News Monitor** is a Flask web application that tracks Algerian media coverage of Slovakia–Algeria relations. It automatically searches for relevant news articles, extracts their content, and presents them in a review dashboard where articles can be labeled for relevance and exported for analysis.

![Dashboard](docs/dashboard.png)

![Article list](docs/browse.png)

![Statistics](docs/stats.png)

*The user interface is in Slovak.*

### Features

- Automated daily news search via **SerpAPI** (Google News)
- Direct scraping of **MFA Algeria** press releases (no SerpAPI required)
- Full-text extraction via **trafilatura** (HTML) and **pymupdf** (PDF)
- Language detection at search time via **langdetect** (title + snippet), refined by trafilatura during extraction
- Arabic → French translation via a **configurable backend** — choose between local [MarianMT](https://huggingface.co/Helsinki-NLP) service, **DeepL API**, **Azure Cognitive Translator**, or an **LLM via build.nvidia.com** via `TRANSLATOR_BACKEND`; `title` + `snippet` translated automatically (pipeline + backfill); `content_text` translated only during fresh extraction or manually via the article detail page
- Relevance labeling (single article or all selected ones in Browse) and soft-delete workflow
- **AI sports filter** — sports news is detected by an LLM (NVIDIA API, build.nvidia.com) and automatically excluded
- **AI relevance suggestion** — an LLM suggests whether an article concerns Slovakia / Slovak–Algerian relations; it never changes the user's label
- Export to **Word** and **CSV**
- Scheduled pipeline with a daily **email summary** (new and re-seen articles, AI suggestion, reasons why articles were filtered out, SerpAPI errors)
- **Authentication** — login required, three roles: `user`, `power`, `admin` (session-based, `users` table in DB)
- **Read-only API and MCP server** — access to the articles for AI assistants such as Claude (API key required)
- Dockerized deployment

### Architecture

```
SerpAPI (Google News)  +  MFA Algeria (mfa.gov.dz)
    ↓  search_flow_news.py       — search, save JSON bundles, detect language (langdetect)
    ↓  search_mfa_gov.py         — scrape MFA press releases (integrated or standalone)
bundle/news_bundle_*.json
    ↓  ingest_to_dz_news_reworked.py  — parse & insert into DB (with language field)
MySQL / MariaDB
    ↓  extract_bulk.py           — fetch URLs, extract text, refine lang_detected, translate AR→FR
    ↓  app.py (Flask)
Web dashboard                    — browse, label, export
    ↓  api.py                    — read-only JSON API (/api)
    ↓  mcp_server.py             — MCP server for AI assistants
```

A `scheduler.py` daemon runs the full pipeline daily at `SCHEDULE_TIME` (default 04:30) and sends an email summary: new articles with titles, snippets and the AI relevance suggestion, articles without downloaded text that mention Slovakia, re-seen articles, and the number of filtered-out articles by reason. SerpAPI errors are flagged in the subject.

### Requirements

- Python 3.12+
- MySQL / MariaDB
- [SerpAPI](https://serpapi.com/) key
- Translation backend (one of, optional):
  - Local MarianMT service (`TRANSLATOR_BACKEND=local`, default)
  - [DeepL API](https://www.deepl.com/pro-api) key (`TRANSLATOR_BACKEND=deepl`)
  - [Azure Cognitive Translator](https://azure.microsoft.com/en-us/products/ai-services/translator) key (`TRANSLATOR_BACKEND=azure`)
  - [NVIDIA build.nvidia.com](https://build.nvidia.com/) key (`TRANSLATOR_BACKEND=nvidia`, same `NVIDIA_API_KEY` as the sports filter)
- `langdetect` (installed via `requirements.txt`)
- Docker (for containerized deployment)

### Installation

```bash
git clone https://github.com/eavf/SK_DZ_media.git
cd SK_DZ_media

python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Copy `.env.example` to `.env` and fill in your credentials:

```bash
cp .env.example .env
```

### Configuration

Key `.env` variables:

| Variable | Description |
|---|---|
| `SERPAPI_KEY` | SerpAPI key for Google News search |
| `DB_HOST / DB_PORT / DB_NAME / DB_USER / DB_PASS` | MySQL connection |
| `TRANSLATOR_BACKEND` | Translation backend: `local` (default), `deepl`, `azure`, or `nvidia` |
| `TRANSLATOR_URL` | URL of the local MarianMT service (required when `TRANSLATOR_BACKEND=local`) |
| `DEEPL_API_KEY` | DeepL API key (required when `TRANSLATOR_BACKEND=deepl`) |
| `AZURE_TRANSLATOR_KEY` | Azure Cognitive Translator key (required when `TRANSLATOR_BACKEND=azure`) |
| `AZURE_TRANSLATOR_REGION` | Azure region (default: `westeurope`) |
| `FLASK_SECRET_KEY` | Flask session secret |
| `FLASK_PORT` | Web server port (default: `5088`) |
| `SMTP_HOST / SMTP_USER / SMTP_PASS / NOTIFY_TO` | Email notifications (optional) |
| `PUBLIC_URL` | Public address of the web app for links in the daily e-mail (account settings, article record); empty = no links |
| `NVIDIA_API_KEY` | NVIDIA API key for the AI sports filter and the AI relevance suggestion (optional — both are disabled without it) |
| `NVIDIA_MODEL` | LLM model (default: `nvidia/nemotron-3.5-super-vl-120b-a12b`) |
| `NVIDIA_TRANSLATE_MODEL` | LLM model for `TRANSLATOR_BACKEND=nvidia` (default: `nvidia/nemotron-3.5-super-vl-120b-a12b`) |
| `AI_CLASSIFY_ENABLED / AI_CLASSIFY_DELAY` | Turn the AI filter off (`0`) / min. seconds between API calls (default `1.5`) |
| `AI_RELEVANCE_ENABLED / AI_RELEVANCE_MODEL` | Turn the relevance suggestion off (`0`) / LLM model (default `nvidia/nemotron-3.5-super-vl-120b-a12b`) |
| `AI_RELEVANCE_SKIP_DOMAINS / AI_RELEVANCE_BATCH` | Domains that are not assessed (default none) / older articles assessed per run (default `20`) |
| `AI_FALLBACK_API_KEY / AI_FALLBACK2_API_KEY` | 1st / 2nd free backup when the NVIDIA model fails: [Groq](https://console.groq.com/keys) or [OpenRouter](https://openrouter.ai/keys) key (empty = off); other providers also need `…_BASE_URL` and `…_MODELS`. `AI_FALLBACK_DAILY_LIMIT`: max. requests per 24 h (Groq default `75`) |
| `SCHEDULE_TIME` | Time of the daily run, `HH:MM` in the `TZ` time zone (default `04:30`) |
| `API_KEYS` | Comma-separated keys for the read-only API (empty = API disabled) |
| `MCP_TOKENS / MCP_PORT` | Keys for the remote MCP server (default: `API_KEYS`) / port (default `5090`) |
| `FETCH_RELAY_PROXY / FETCH_RELAY_DOMAINS` | Optional HTTP proxy for sites that block access from abroad (empty = off) / domains always fetched through it |

Static config files in `config/`:

| File | Purpose |
|---|---|
| `sources.json` | Preferred Algerian news domains |
| `ranking.json` | Per-domain quality scores |
| `topics.json` | Keyword lists (FR / EN / AR) for topic detection |
| `search_terms.json` | SerpAPI query terms |
| `url_cleanup.json` | Query params stripped from URLs before dedup |

### Usage

**Run the data pipeline manually:**

```bash
# Step 1 – search for articles (SerpAPI + MFA Algeria combined)
python search_flow_news.py

# Step 1b – scrape MFA Algeria press releases only (standalone)
python search_mfa_gov.py --when 30d

# Step 2 – ingest into database
python ingest_to_dz_news_reworked.py

# Step 3 – extract full text (+ AI sports filter + translate Arabic)
python extract_bulk.py
```

**Start the web dashboard:**

```bash
python app.py
# → http://localhost:5088
```

**Run the scheduler (daily automation):**

```bash
python scheduler.py
```

### Search query configuration

`search_flow_news.py` accepts four parameters that control each search run:

| Parameter | Default | Description |
|---|---|---|
| `--hl` | `fr` | Result language passed to SerpAPI (e.g. `fr`, `ar`, `en`) |
| `--gl` | `dz` | Search country passed to SerpAPI (e.g. `dz`, `fr`) |
| `--num` | `20` | Maximum results per query |
| `--when` | `7d` | Time window: `1d`, `7d`, `30d`, `2h`, etc. |

**Manual run from the web UI** (`/search`): all four parameters are editable in the form before each run. Leaving a field empty uses the default.

**Scheduled run** (`scheduler.py`): always uses the default values above — the scheduler passes no arguments to the script.

#### Query strategy (Q1 / Q2 / Q3)

Each run executes up to three SerpAPI queries:

| Query | Scope | Trigger |
|---|---|---|
| Q1 | Slovakia terms + 4 preferred domains, the groups rotate daily | Always |
| Q2 | Broad Algerian web (`site:.dz`) + Slovakia terms | Always |
| Q3 | Global fallback — Slovakia terms + Algeria terms, no `site:` restriction | Only if Q1+Q2 return too few results or no preferred-domain articles |

**How query strings are assembled:**

- **Q1:** `(Slovaquie OR slovaque OR …) (site:aps.dz OR site:algerie360.com OR …)`
- **Q2:** `site:.dz (Slovaquie OR Slovak OR …)`
- **Q3:** `(Slovaquie OR Slovak OR …) (Algérie OR Algeria OR …)`

Multi-word Algeria terms are automatically quoted (e.g. `"El Mouradia"`). Before sending, the script appends the time window (`when:7d`) and removes any `-inurl:` operators, which the `google_news` engine does not support. Unwanted URLs (search, tag and listing pages) are discarded from the results instead.

**Effect of the `gl` parameter on each query:**

- **Q1** — minimal impact. Results are already fixed to specific domains by the `site:` list.
- **Q2** — partial. `site:.dz` already restricts to Algerian domains; `gl=dz` may affect ranking within those results.
- **Q3** — most significant. With no `site:` restriction, `gl=dz` acts as a soft geographic filter: Google returns results as seen from Algeria, naturally prioritising Algerian and Francophone sources. Changing to `gl=fr` shifts the mix toward French sources; `gl=sk` would surface Slovak websites — neither is the intended behaviour.

#### Query length limits

Google News silently truncates long queries (measured 12/2026: after roughly 10 terms and `site:` operators together). With all 12 preferred domains first, the Slovak terms were cut off and Q1 returned articles about gold (the French word "or" left from `OR`). The generated Q1 therefore puts 4 Slovak terms first and uses 4 preferred domains per day; the groups rotate and the 7-day window covers the gap.

The script logs a warning when a query has more than 4 `site:` operators or 1 500 characters, and an error at 2 048 characters. In your own preset (**Admin → Queries**) use at most 4 domains and put the Slovak terms first.


#### Configuring queries and search terms

- **Search terms** (Slovakia / Algeria keyword lists) — edit via **Admin → Search Terms** (`/admin/search-terms`) or directly in `config/search_terms.json`. Changes take effect immediately without restart.
- **Query presets** — save custom query strings and switch between them via **Admin → Queries** (`/admin/queries`). The active preset overrides the auto-generated query for Q1, Q2, or Q3 independently. Setting a preset back to `default` restores dynamic generation from the current search terms.

### Authentication

The app uses session-based authentication; without logging in only the login page is available (the API and MCP use their own keys):

| Role | Access |
|---|---|
| `user` | Browse articles, article detail, stats; re-fetch and translate a single article |
| `power` | + Run pipeline (search, ingest, extract), label, delete and restore, export, paste article text, exclude domains |
| `admin` | + Edit article records, manage sources, queries, search terms and users, maintenance |

Roles are hierarchical — each level includes everything below it.

**Login attempts** are limited: after 5 wrong passwords in a row the username is locked for 15 minutes, even for the correct password. A browser that has already logged in to the account has its own counter, so a stranger guessing the password does not lock out the real user. A new password set by an admin on `/users` unlocks the account at once; deleting `bundle/login_attempts.json` unlocks everybody.

**Initial setup** (run once on a new server):

```bash
python setup_db.py
```

This script creates the database, all tables, and prompts you to create the first admin account interactively.

The base schema does not include the columns from migrations `004_ai_relevance.sql` (AI relevance suggestion), `005_user_password_change.sql` (forced password change) and `006_countries.sql` (article countries). On a new installation, run these files as well.

To add more users afterwards:

```bash
python create_admin.py                 # admin (default)
python create_admin.py --role power    # power user
python create_admin.py --role user     # regular user
```

> **Existing installations:** `migrations/000_init_schema.sql` and the migration files `001`–`006` remain available for manual use or upgrading older deployments. Run a migration before deploying the code that needs it.

### Article date resolution

Each article stores three date-related fields:

| DB field | Description |
|---|---|
| `published_at_text` | Raw date string as returned by SerpAPI (e.g. `"Il y a 5 jours"`, `"2025-12-09"`) |
| `published_at_real` | Parsed datetime used for sorting and display |
| `published_conf` | Confidence label: `search` (from SerpAPI) or `absolute` (from HTML extraction) |

**Processing pipeline:**

```
SerpAPI date field
    ↓ search_flow_news._parse_serp_date()
    │
    ├─ absolute date (e.g. "2025-12-09")
    │       → stored as published_at in bundle JSON
    │       → ingest sets published_at_real, published_conf = 'search'
    │
    └─ relative date (e.g. "yesterday", "il y a 3 jours")
            → NOT stored in bundle — too unreliable for re-surfaced articles
            → published_at_real stays NULL until extraction

HTML extraction (trafilatura via extract_bulk.py / refetch_article.py)
    → reads <meta property="article:published_time"> and similar tags
    → overwrites published_at_real, sets published_conf = 'absolute'
```

**Why relative SerpAPI dates are not used:** Google News can re-surface old articles in new searches. A date like `"yesterday"` is then computed relative to the search time, not the article's true publication date — resulting in values that are months off. Only absolute date strings from SerpAPI are trusted at ingest time; all others are resolved later from the article HTML.

**Maintenance:** `fix_serp_dates.py` can be used to reset any `published_at_real` values that were ingested from relative SerpAPI dates (detects them by matching the raw `published_at_text` against relative-date patterns).

**Page date vs. search date** (`choose_published()`): the page date wins when it is older than the search date (Google often finds articles later); a newer one is usually "last modified", so the search date is kept. Without a page date the search date stays. The page date is read only from metadata, never guessed from arbitrary text. aps.dz has its own rule (its pages also carry menu dates such as 2024-03-04) and for elmoudjahid.dz the page date is ignored. `python fix_html_dates.py [--domain aps.dz] [--apply]` repairs older articles that got a template date (dry-run by default, prints old → new).

**Data check** (`data_checks.py`): the daily e-mail to `NOTIFY_TO` lists articles found in the last 7 days whose page date is more than 30 days older than the search date (usually a date from the site template) and articles judged neither by a person nor by AI. `python data_checks.py --days 90` prints them for a longer period; nothing is changed.

### PDF extraction

When a search result links directly to a PDF (detected by `Content-Type: application/pdf` or a `.pdf` URL), the extractor uses **pymupdf** instead of trafilatura.

**Page-level SK filtering:** Only pages containing at least one configured Slovakia search term are extracted and stored. This keeps `content_text` focused on relevant content instead of storing the full newspaper issue.

**Legacy Arabic encoding detection:** Many Algerian Arabic-language newspapers distribute PDF editions using old proprietary font encodings (AXT and similar). The extracted text appears as garbled Latin characters (`÷õGFô`, `ZƒGJ«ªÉ'`). The extractor detects this automatically and sets `fetch_error = PDF_LEGACY_ENCODING` without storing the garbled content.

| `fetch_error` value | Meaning |
|---|---|
| `PDF_EXTRACTION_EMPTY` | pymupdf returned no text (e.g. image-only PDF) |
| `PDF_LEGACY_ENCODING` | Garbled legacy Arabic font encoding — content not stored |

### MFA Algeria scraper

`search_mfa_gov.py` scrapes press releases directly from the Algerian Ministry of Foreign Affairs website (`mfa.gov.dz`) without using SerpAPI.

**How it works:** The MFA site is built with Next.js. The scraper fetches the `buildId` from the page source and then paginates through the `/_next/data/{buildId}/...` JSON endpoint, filtering results by the configured Slovakia search terms. The ministry publishes the full text only in Arabic (the French and English versions usually have just a title), so Slovakia is searched in the French title and in the Arabic title and full text. The article keeps the French title and URL; the stored text is the Arabic one, translated into French like any other Arabic article.

**Integration:** `search_flow_news.py` calls the scraper automatically and merges its results into the standard bundle alongside SerpAPI results. The domain `mfa.gov.dz` is excluded from SerpAPI queries to avoid duplicates.

**Standalone use:**

```bash
python search_mfa_gov.py --when 30d   # last 30 days (default)
python search_mfa_gov.py --when 7d    # last 7 days
```

Results are saved to a dedicated `mfa_<timestamp>` run directory inside `bundle/runs/` in the same format as `search_flow_news.py`, and can be ingested with the standard `ingest_to_dz_news_reworked.py`.

### Ministries and embassies of the other countries

`search_mfa_sites.py` does the same for the foreign ministries of Tunisia, Niger, Mauritania and Senegal and for their embassies covering Slovakia (Berlin for Niger and Mauritania, Warsaw for Senegal; no website was found for the Tunisian embassy in Budapest). It runs in every daily search, without SerpAPI, and looks for Slovakia in the full text. Unreachable sites are listed in the daily email.

```bash
python search_mfa_sites.py --when 30d               # all sites
python search_mfa_sites.py --when 90d --country tn  # one country
```

**SSL note:** `mfa.gov.dz` uses an unverifiable SSL certificate. The scraper bypasses verification (`verify=False`) and suppresses the resulting warnings — this is expected and intentional.

### AI sports filter

After a successful extraction, `extract_bulk.py` (and `refetch_article.py`) sends the title and the first 2000 characters of the article to an LLM via the **NVIDIA API** (build.nvidia.com, OpenAI-compatible) and asks whether the article is sports news. The check runs after the cheap keyword filters and **before translation**, so no translation credits are spent on sports articles.

- **Sport** = match reports, results, rankings, qualifications, competitions, athletes, transfers.
- **Not sport** = politics, diplomacy, economy, statements of ministers about sports policy or hosting events, sports diplomacy, articles mentioning sport only in passing.

**What happens to a sports article:** soft delete (`deleted_at`), `relevance = 0`, `relevance_note = "auto: sport (AI) – <reason>"`, `ai_label = 'sport'`. The row is **not** hard-deleted — the `url_hash` dedup keeps it from being re-ingested and re-classified when the same URL shows up in a later search.

**Safety rules:**
- each article is classified only once (`ai_checked_at`); articles with a manually set `relevance` are never touched;
- an article whose text could not be fetched is judged by its title, URL and snippet (note `auto: sport (AI, bez textu) – …`), unless title or snippet mentions Slovakia; if the text is fetched later, the text is judged;
- if the API fails, the article stays unclassified and is retried on the next run — an API outage never excludes anything;
- on rate limit (HTTP 429) or after 3 consecutive failures (30 s timeout per call) the AI check stops for the current run, so the pipeline never waits on an unavailable API;
- without `NVIDIA_API_KEY` the filter is disabled and the pipeline behaves as before.

**Review in the dashboard:** `/browse` → button **"Vyradené AI"** (or filter *Deleted* → *len vyradené AI*) lists the excluded articles with a purple **šport (AI)** badge; the reason is in the tooltip. A false positive is restored with the standard undelete.

**Backfill existing articles:**

```bash
python classify_existing.py --limit 20            # dry-run: calls the AI, prints results, writes nothing
python classify_existing.py --apply --limit 500   # writes results
```

The free tier allows ~40 requests/minute; `AI_CLASSIFY_DELAY=1.5` keeps the backfill within that limit. Requires migration `migrations/003_ai_classification.sql` (columns `ai_label`, `ai_checked_at`).

### AI relevance suggestion

After the sports filter, `ai_relevance.py` asks an LLM (NVIDIA API) whether the article concerns Slovakia or Slovak–Algerian relations. It stores the suggestion, a confidence level (0–100) and a short reason.

- It is **only a suggestion**: `relevance` and `deleted_at` never change, the user decides.
- Each article is assessed once. Only active, unlabeled articles with text are assessed.
- `mfa.gov.dz` is skipped, because the text extracted there is mostly site navigation.
- Measured with `eval_ai_relevance.py` in December 2026 (current model, balanced sample of 120 articles outside `mfa.gov.dz`): 88% agreement with manual labels; 94% without the 8 articles whose older label contradicts the prompt rules (diaspora elections, sport). The previous model reached 95% in November 2026.

Requires migration `migrations/004_ai_relevance.sql`; without it the step is skipped. Older articles can be assessed with `python ai_relevance.py --apply --limit N` (dry-run without `--apply`).

### API and MCP server

The read-only API is enabled by setting `API_KEYS`. Send the key as `Authorization: Bearer <key>` or `X-API-Key: <key>`.

| Endpoint | Description |
|---|---|
| `GET /api/articles` | Articles for a period (default last 7 days), filters: relevance, topic, language, source |
| `GET /api/articles/<id>` | Article detail with full text |
| `GET /api/articles/<id>/page` | Fetches the original page now, stores nothing |
| `GET /api/meta` | Available filter values |
| `GET /api/openapi.json` | OpenAPI 3 description (no key required) |

`mcp_server.py` makes the same data available to AI assistants over the Model Context Protocol, either locally (stdio) or remotely (`--http`, container `dz-mcp`). Setup is described in [DEPLOYMENT.md](DEPLOYMENT.md).

### Database backup and restore

The admin maintenance page (`/admin/maintenance`) provides a browser-based backup and restore interface. It requires `mysqldump` and `mysql` to be available on the server.

**Backup** — downloads a full `mysqldump` of the database as a `.sql` file (filename includes timestamp).

**Restore** — uploads a `.sql` dump file. Before importing, the application automatically runs `migrations/000_init_schema.sql` (uses `CREATE TABLE IF NOT EXISTS`) to ensure all tables exist. This means restore works on a completely empty database as well.

> **Note:** restore is destructive — existing rows may be overwritten. A confirmation dialog is shown before proceeding.

### Docker

```bash
docker compose up --build
```

`docker-compose.yml` defines three containers: `dz-app` (web application), `dz-scheduler` (daily run) and `dz-mcp` (MCP server).

The image is also available on Docker Hub:

```bash
docker pull eavfeavf/dz-news:latest
```

### License

[MIT](LICENSE). Dependencies have their own licenses; notably, PyMuPDF (PDF extraction) is licensed under the AGPL-3.0.

---

## Slovenčina

### O projekte

**DZ News Monitor** je Flask webová aplikácia na sledovanie alžírskych mediálnych správ o vzťahoch Slovensko–Alžírsko. Automaticky vyhľadáva relevantné články, extrahuje ich obsah a zobrazuje ich v prehľadovom dashboarde, kde ich možno označiť podľa relevancie a exportovať na analýzu.

![Dashboard](docs/dashboard.png)

![Zoznam článkov](docs/browse.png)

![Štatistiky](docs/stats.png)

### Funkcie

- Automatické denné vyhľadávanie cez **SerpAPI** (Google News)
- Priame prehľadávanie press releases **MFA Alžírsko** (bez SerpAPI)
- Extrakcia plného textu cez **trafilatura** (HTML) a **pymupdf** (PDF)
- Detekcia jazyka pri vyhľadávaní cez **langdetect** (title + snippet), upresnená trafilaturou pri extrakcii
- Preklad arabčiny do francúzštiny cez **konfigurovateľný backend** — výber medzi lokálnou službou [MarianMT](https://huggingface.co/Helsinki-NLP), **DeepL API**, **Azure Cognitive Translator** alebo **LLM cez build.nvidia.com** cez `TRANSLATOR_BACKEND`; `title` + `snippet` sa prekladajú automaticky (pipeline + backfill); `content_text` iba pri čerstvej extrakcii alebo manuálne cez stránku článku
- Označovanie relevancie (jednotlivo alebo naraz pre označené články v Browse) a soft-delete workflow
- **AI filter športu** — športové spravodajstvo rozpozná LLM (NVIDIA API, build.nvidia.com) a automaticky ho vyradí
- **AI návrh relevancie** — LLM navrhne, či sa článok týka Slovenska alebo slovensko-alžírskych vzťahov; označenie používateľa nikdy nemení
- Export do **Word** a **CSV**
- Automatická pipeline s denným **e-mailovým súhrnom** (nové a znovu videné články, AI návrh, dôvody vyradenia článkov, chyby SerpAPI)
- **Autentifikácia** — prístup len po prihlásení, tri roly: `user`, `power`, `admin` (session-based, tabuľka `users` v DB)
- **API len na čítanie a MCP server** — prístup k článkom pre AI asistentov, napríklad Claude (vyžaduje API kľúč)
- Dockerizované nasadenie

### Architektúra

```
SerpAPI (Google News)  +  MFA Alžírsko (mfa.gov.dz)
    ↓  search_flow_news.py       — vyhľadávanie, uloženie JSON súborov, detekcia jazyka (langdetect)
    ↓  search_mfa_gov.py         — scraping MFA press releases (integrovaný alebo samostatný)
bundle/news_bundle_*.json
    ↓  ingest_to_dz_news_reworked.py  — spracovanie a vloženie do DB (vrátane poľa language)
MySQL / MariaDB
    ↓  extract_bulk.py           — stiahnutie URL, extrakcia textu, upresnenie lang_detected, preklad AR→FR
    ↓  app.py (Flask)
Webový dashboard                 — prehľad, označovanie, export
    ↓  api.py                    — JSON API len na čítanie (/api)
    ↓  mcp_server.py             — MCP server pre AI asistentov
```

`scheduler.py` spúšťa celú pipeline denne o `SCHEDULE_TIME` (predvolene 04:30) a posiela e-mailový súhrn: nové články s titulkom, snippetom a AI návrhom relevancie, články bez stiahnutého textu, ktoré spomínajú Slovensko, znovu videné články a počty vyradených článkov podľa dôvodu. Na chyby SerpAPI upozorní v predmete.

### Požiadavky

- Python 3.12+
- MySQL / MariaDB
- Kľúč [SerpAPI](https://serpapi.com/)
- Prekladový backend (jeden z, voliteľné):
  - Lokálna MarianMT služba (`TRANSLATOR_BACKEND=local`, default)
  - Kľúč [DeepL API](https://www.deepl.com/pro-api) (`TRANSLATOR_BACKEND=deepl`)
  - Kľúč [Azure Cognitive Translator](https://azure.microsoft.com/en-us/products/ai-services/translator) (`TRANSLATOR_BACKEND=azure`)
  - Kľúč [NVIDIA build.nvidia.com](https://build.nvidia.com/) (`TRANSLATOR_BACKEND=nvidia`, rovnaký `NVIDIA_API_KEY` ako filter športu)
- `langdetect` (inštaluje sa cez `requirements.txt`)
- Docker (pre kontajnerizované nasadenie)

### Inštalácia

```bash
git clone https://github.com/eavf/SK_DZ_media.git
cd SK_DZ_media

python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Skopíruj `.env.example` do `.env` a vyplň prístupové údaje:

```bash
cp .env.example .env
```

### Konfigurácia

Kľúčové premenné v `.env`:

| Premenná | Popis |
|---|---|
| `SERPAPI_KEY` | Kľúč SerpAPI pre Google News |
| `DB_HOST / DB_PORT / DB_NAME / DB_USER / DB_PASS` | MySQL pripojenie |
| `TRANSLATOR_BACKEND` | Prekladový backend: `local` (default), `deepl`, `azure` alebo `nvidia` |
| `TRANSLATOR_URL` | URL lokálnej MarianMT služby (vyžadované pri `TRANSLATOR_BACKEND=local`) |
| `DEEPL_API_KEY` | Kľúč DeepL (vyžadované pri `TRANSLATOR_BACKEND=deepl`) |
| `AZURE_TRANSLATOR_KEY` | Kľúč Azure Cognitive Translator (vyžadované pri `TRANSLATOR_BACKEND=azure`) |
| `AZURE_TRANSLATOR_REGION` | Azure región (default: `westeurope`) |
| `FLASK_SECRET_KEY` | Secret pre Flask session |
| `FLASK_PORT` | Port webservera (default: `5088`) |
| `SMTP_HOST / SMTP_USER / SMTP_PASS / NOTIFY_TO` | Emailové notifikácie (voliteľné) |
| `PUBLIC_URL` | Verejná adresa webu pre odkazy v dennom e-maile (nastavenia účtu, záznam článku); prázdne = bez odkazov |
| `NVIDIA_API_KEY` | NVIDIA API kľúč pre AI filter športu a AI návrh relevancie (voliteľné — bez neho sú vypnuté) |
| `NVIDIA_MODEL` | LLM model (default: `nvidia/nemotron-3.5-super-vl-120b-a12b`) |
| `NVIDIA_TRANSLATE_MODEL` | LLM model pre `TRANSLATOR_BACKEND=nvidia` (default: `nvidia/nemotron-3.5-super-vl-120b-a12b`) |
| `AI_CLASSIFY_ENABLED / AI_CLASSIFY_DELAY` | Vypnutie AI filtra (`0`) / min. sekúnd medzi volaniami API (default `1.5`) |
| `AI_RELEVANCE_ENABLED / AI_RELEVANCE_MODEL` | Vypnutie návrhu relevancie (`0`) / LLM model (default `nvidia/nemotron-3.5-super-vl-120b-a12b`) |
| `AI_RELEVANCE_SKIP_DOMAINS / AI_RELEVANCE_BATCH` | Domény bez posudzovania (default žiadne) / počet starších článkov posúdených za beh (default `20`) |
| `AI_FALLBACK_API_KEY / AI_FALLBACK2_API_KEY` | 1. / 2. bezplatná záloha pri výpadku modelu NVIDIA: kľúč [Groq](https://console.groq.com/keys) alebo [OpenRouter](https://openrouter.ai/keys) (prázdne = vypnuté); iný poskytovateľ potrebuje aj `…_BASE_URL` a `…_MODELS`. `AI_FALLBACK_DAILY_LIMIT`: najviac dotazov za 24 h (Groq default `75`) |
| `SCHEDULE_TIME` | Čas denného behu, `HH:MM` v časovom pásme `TZ` (default `04:30`) |
| `API_KEYS` | Kľúče pre API len na čítanie, oddelené čiarkou (prázdne = API vypnuté) |
| `MCP_TOKENS / MCP_PORT` | Kľúče vzdialeného MCP servera (default: `API_KEYS`) / port (default `5090`) |
| `FETCH_RELAY_PROXY / FETCH_RELAY_DOMAINS` | Voliteľná HTTP proxy pre weby, ktoré blokujú prístup zo zahraničia (prázdne = vypnuté) / domény sťahované vždy cez ňu |

Statické konfiguračné súbory v `config/`:

| Súbor | Účel |
|---|---|
| `sources.json` | Preferované alžírske spravodajské domény |
| `ranking.json` | Skóre kvality domén |
| `topics.json` | Kľúčové slová (FR / EN / AR) na určenie témy |
| `search_terms.json` | Vyhľadávacie termíny pre SerpAPI |
| `url_cleanup.json` | Parametre odstraňované z URL pred deduplikáciou |

### Použitie

**Manuálne spustenie pipeline:**

```bash
# Krok 1 – vyhľadanie článkov (SerpAPI + MFA Alžírsko spolu)
python search_flow_news.py

# Krok 1b – len MFA Alžírsko press releases (samostatný režim)
python search_mfa_gov.py --when 30d

# Krok 2 – ingest do databázy
python ingest_to_dz_news_reworked.py

# Krok 3 – extrakcia textu (+ AI filter športu + preklad arabčiny)
python extract_bulk.py
```

**Spustenie webového dashboardu:**

```bash
python app.py
# → http://localhost:5088
```

**Spustenie schedulera (denná automatizácia):**

```bash
python scheduler.py
```

### Konfigurácia vyhľadávacích dopytov

`search_flow_news.py` prijíma štyri parametre, ktoré riadia každé vyhľadávanie:

| Parameter | Default | Popis |
|---|---|---|
| `--hl` | `fr` | Jazyk výsledkov pre SerpAPI (napr. `fr`, `ar`, `en`) |
| `--gl` | `dz` | Krajina vyhľadávania pre SerpAPI (napr. `dz`, `fr`) |
| `--num` | `20` | Maximálny počet výsledkov na dopyt |
| `--when` | `7d` | Časové okno: `1d`, `7d`, `30d`, `2h` atď. |

**Manuálne spustenie cez web UI** (`/search`): všetky štyri parametre sú editovateľné vo formulári pred každým spustením. Prázdne pole použije default.

**Automatické spustenie** (`scheduler.py`): vždy používa vyššie uvedené defaulty — scheduler neodovzdáva skriptu žiadne argumenty.

#### Stratégia dopytov (Q1 / Q2 / Q3)

Každý beh vykonáva až tri SerpAPI dopyty:

| Dopyt | Rozsah | Spustenie |
|---|---|---|
| Q1 | Slovenské termíny + 4 preferované domény, skupiny sa denne striedajú | Vždy |
| Q2 | Široký alžírsky web (`site:.dz`) + slovenské termíny | Vždy |
| Q3 | Globálny fallback — slovenské termíny + alžírske termíny, bez obmedzenia `site:` | Len ak Q1+Q2 vrátia málo výsledkov alebo žiadne z preferovaných domén |

**Skladba query reťazcov:**

- **Q1:** `(Slovaquie OR slovaque OR …) (site:aps.dz OR site:algerie360.com OR …)`
- **Q2:** `site:.dz (Slovaquie OR Slovak OR …)`
- **Q3:** `(Slovaquie OR Slovak OR …) (Algérie OR Algeria OR …)`

Viacslovné alžírske termíny sa automaticky dávajú do úvodzoviek (napr. `"El Mouradia"`). Pred odoslaním skript pridá časové okno (`when:7d`) a odstráni operátory `-inurl:`, ktoré engine `google_news` nepodporuje. Nežiaduce URL (stránky vyhľadávania, tagov a výpisov) sa namiesto toho vyradia z výsledkov.

**Vplyv parametra `gl` na jednotlivé dopyty:**

- **Q1** — minimálny. Výsledky sú fixované na konkrétne domény cez `site:` zoznam.
- **Q2** — čiastočný. `site:.dz` už obmedzuje na alžírske domény; `gl=dz` môže ovplyvniť zoradenie výsledkov v ich rámci.
- **Q3** — **najvýraznejší**. Bez `site:` obmedzenia `gl=dz` funguje ako soft geografický filter: Google vracia výsledky akoby používateľ hľadal z Alžírska, čím prirodzene uprednostňuje alžírske a frankofónne zdroje. Zmena na `gl=fr` posunie mix smerom k francúzskym zdrojom; `gl=sk` by vracal slovenské weby — žiadna z týchto alternatív nie je žiaduca.

#### Limity dĺžky query

Google News dlhý dopyt potichu odreže (merané 12/2026: asi po 10 výrazoch a operátoroch `site:` spolu). Keď bolo na začiatku všetkých 12 preferovaných domén, slovenské termíny vypadli a Q1 vracal články o zlate (z `OR` ostalo francúzske „or“). Generovaný Q1 preto dáva 4 slovenské termíny na začiatok a používa 4 preferované domény denne; skupiny sa striedajú a medzeru pokryje okno 7 dní.

Skript zaloguje varovanie, keď má dopyt viac ako 4 operátory `site:` alebo 1 500 znakov, a chybu pri 2 048 znakoch. Vo vlastnom presete (**Admin → Queries**) použite najviac 4 domény a slovenské termíny dajte na začiatok.


#### Nastavenie dopytov a vyhľadávacích termínov

- **Vyhľadávacie termíny** (zoznamy kľúčových slov pre Slovensko / Alžírsko) — upraviť cez **Admin → Search Terms** (`/admin/search-terms`) alebo priamo v `config/search_terms.json`. Zmeny sa prejavia okamžite bez reštartu.
- **Presety dopytov** — uložiť vlastné query reťazce a prepínať medzi nimi cez **Admin → Queries** (`/admin/queries`). Aktívny preset nahradí automaticky generovaný dopyt pre Q1, Q2 alebo Q3 nezávisle. Nastavením presetu späť na `default` sa obnoví dynamické generovanie z aktuálnych termínov.

### Autentifikácia

Aplikácia používa session-based autentifikáciu; bez prihlásenia je dostupná len prihlasovacia stránka (API a MCP majú vlastné kľúče):

| Rola | Prístup |
|---|---|
| `user` | Prehliadanie článkov, detail článku, štatistiky; opätovné stiahnutie a preklad článku |
| `power` | + Spúšťanie pipeline (search, ingest, extrakcia), označovanie, mazanie a obnova, export, vloženie textu článku, vylúčenie domén |
| `admin` | + Úprava záznamov článkov, správa zdrojov, dopytov, vyhľadávacích termínov a používateľov, údržba |

Roly sú hierarchické — každá úroveň zahŕňa všetko z nižších úrovní.

**Pokusy o prihlásenie** sú obmedzené: po 5 zlých heslách za sebou je meno na 15 minút zablokované, aj pre správne heslo. Prehliadač, z ktorého sa už niekto do účtu prihlásil, má vlastné počítadlo, takže cudzí človek hádaním hesla nezamkne skutočného používateľa. Nové heslo od admina na `/users` účet hneď odblokuje; zmazaním `bundle/login_attempts.json` sa odblokujú všetci.

**Prvotné nastavenie** (spustiť raz na novom serveri):

```bash
python setup_db.py
```

Skript vytvorí databázu, všetky tabuľky a interaktívne vytvorí prvého admin používateľa.

Základná schéma neobsahuje stĺpce z migrácií `004_ai_relevance.sql` (AI návrh relevancie), `005_user_password_change.sql` (vynútená zmena hesla) a `006_countries.sql` (krajiny článkov). Pri novej inštalácii spustite aj tieto súbory.

Pre pridanie ďalších používateľov:

```bash
python create_admin.py                 # admin (default)
python create_admin.py --role power    # power user
python create_admin.py --role user     # bežný používateľ
```

> **Existujúce inštalácie:** `migrations/000_init_schema.sql` a migrácie `001`–`006` sú naďalej k dispozícii na manuálne použitie alebo upgrade starších nasadení. Migráciu spustite pred nasadením kódu, ktorý ju potrebuje.

### Určovanie dátumu článku

Každý článok uchováva tri dátumové polia:

| Pole v DB | Popis |
|---|---|
| `published_at_text` | Surový reťazec dátumu z SerpAPI (napr. `"Il y a 5 jours"`, `"2025-12-09"`) |
| `published_at_real` | Sparsovaný datetime používaný na zoradenie a zobrazenie |
| `published_conf` | Dôveryhodnosť: `search` (zo SerpAPI) alebo `absolute` (z HTML extrakcie) |

**Procesný postup:**

```
Pole date zo SerpAPI
    ↓ search_flow_news._parse_serp_date()
    │
    ├─ absolútny dátum (napr. "2025-12-09")
    │       → uložený ako published_at v bundle JSON
    │       → ingest nastaví published_at_real, published_conf = 'search'
    │
    └─ relatívny dátum (napr. "yesterday", "il y a 3 jours")
            → NEULOŽENÝ do bundle — nespoľahlivý pre re-surfované staré články
            → published_at_real ostáva NULL až do extrakcie

HTML extrakcia (trafilatura cez extract_bulk.py / refetch_article.py)
    → číta <meta property="article:published_time"> a podobné tagy
    → prepíše published_at_real, nastaví published_conf = 'absolute'
```

**Prečo sa relatívne dátumy zo SerpAPI nepoužívajú:** Google News môže staré články znovu zaradiť do výsledkov vyhľadávania. Dátum ako `"yesterday"` sa potom vypočíta relatívne od času searchu, nie od skutočného dátumu publikovania — výsledok je o mesiace nesprávny. Pri ingeste sa preto dôveruje iba absolútnym reťazcom; ostatné sa doplnia neskôr z HTML článku.

**Údržba:** `fix_serp_dates.py` resetuje prípadné `published_at_real` hodnoty, ktoré boli nastavené z relatívnych dátumov SerpAPI (detekuje ich podľa vzoru v `published_at_text`).

**Dátum zo stránky a z vyhľadávania** (`choose_published()`): dátum zo stránky platí, ak je starší než dátum z vyhľadávania (Google článok často nájde neskôr); novší býva „naposledy upravené“, vtedy platí vyhľadávanie. Ak stránka dátum nemá, ostáva dátum z vyhľadávania. Dátum sa číta len z metadát, neháda sa z ľubovoľného textu. aps.dz má vlastné pravidlo (stránka obsahuje aj dátumy menu, napr. 4. 3. 2024) a pri elmoudjahid.dz sa dátum zo stránky ignoruje. `python fix_html_dates.py [--domain aps.dz] [--apply]` opraví staršie články s dátumom zo šablóny (predvolene dry-run, vypíše starý → nový dátum).

**Kontrola údajov** (`data_checks.py`): denný e-mail pre `NOTIFY_TO` upozorní na články nájdené za posledných 7 dní, ktorých dátum zo stránky je o vyše 30 dní starší než dátum z vyhľadávania (býva to dátum zo šablóny webu), a na články, ktoré neposúdil človek ani AI. `python data_checks.py --days 90` ich vypíše za dlhšie obdobie, nič nemení.

### Extrakcia PDF

Ak výsledok vyhľadávania odkazuje priamo na PDF (detekcia podľa `Content-Type: application/pdf` alebo prípony `.pdf`), extraktor použije **pymupdf** namiesto trafilatura.

**Filtrovanie stránok podľa SK termínov:** Ukladajú sa len stránky, ktoré obsahujú aspoň jeden nakonfigurovaný slovenský vyhľadávací termín. Vďaka tomu `content_text` obsahuje iba relevantnú časť namiesto celého čísla novín.

**Detekcia starého arabského kódovania:** Mnohé alžírske arabské noviny distribuujú PDF vydania so starými proprietárnymi kódovaniami fontov (AXT a pod.). Extrahovaný text sa zobrazí ako nezmyselné Latin znaky (`÷õGFô`, `ZƒGJ«ªÉ'`). Extraktor to automaticky detekuje a nastaví `fetch_error = PDF_LEGACY_ENCODING` bez uloženia obsahu.

| Hodnota `fetch_error` | Význam |
|---|---|
| `PDF_EXTRACTION_EMPTY` | pymupdf nevrátil žiadny text (napr. PDF tvorené len obrázkami) |
| `PDF_LEGACY_ENCODING` | Staré arabské kódovanie fontov — obsah sa neuloží |

### MFA Alžírsko scraper

`search_mfa_gov.py` prehľadáva press releases priamo z webu Ministerstva zahraničných vecí Alžírska (`mfa.gov.dz`) bez SerpAPI.

**Ako to funguje:** Web MFA je postavený na Next.js. Skript načíta `buildId` zo zdrojového kódu stránky a potom stránkuje cez endpoint `/_next/data/{buildId}/...`, pričom filtruje výsledky podľa nakonfigurovaných slovenských termínov. Ministerstvo zverejňuje celý text len po arabsky (francúzska a anglická verzia majú zvyčajne iba titulok), preto sa Slovensko hľadá vo francúzskom titulku aj v arabskom titulku a celom texte. Článok má francúzsky titulok a adresu, uloží sa arabský text a preloží sa do francúzštiny ako ostatné arabské články.

**Integrácia:** `search_flow_news.py` volá scraper automaticky a zlúči jeho výsledky do štandardného bundle spolu s výsledkami SerpAPI. Doména `mfa.gov.dz` je vylúčená z SerpAPI dopytov, aby nedochádzalo k duplikátom.

**Samostatné spustenie:**

```bash
python search_mfa_gov.py --when 30d   # posledných 30 dní (default)
python search_mfa_gov.py --when 7d    # posledných 7 dní
```

Výsledky sa uložia do dedikovaného adresára `mfa_<timestamp>` v `bundle/runs/` v rovnakom formáte ako `search_flow_news.py` a možno ich ingestovať štandardným `ingest_to_dz_news_reworked.py`.

### Ministerstvá a veľvyslanectvá ostatných krajín

`search_mfa_sites.py` robí to isté pre ministerstvá zahraničných vecí Tuniska, Nigeru, Mauritánie a Senegalu a pre ich veľvyslanectvá príslušné pre SR (Niger a Mauritánia – Berlín, Senegal – Varšava; web tuniského veľvyslanectva v Budapešti sa nenašiel). Beží pri každom dennom vyhľadávaní, bez SerpAPI, a Slovensko hľadá v celom texte správ. Nedostupné weby uvedie denný e-mail.

```bash
python search_mfa_sites.py --when 30d               # všetky weby
python search_mfa_sites.py --when 90d --country tn  # jedna krajina
```

**Poznámka k SSL:** `mfa.gov.dz` používa neoveriteľný SSL certifikát. Skript obchádza overenie (`verify=False`) a potláča príslušné varovania — je to zámerné.

### AI filter športu

Po úspešnej extrakcii `extract_bulk.py` (aj `refetch_article.py`) pošle nadpis a prvých 2000 znakov článku do LLM cez **NVIDIA API** (build.nvidia.com, OpenAI-kompatibilné) s otázkou, či ide o športové spravodajstvo. Kontrola beží po lacných filtroch kľúčových slov a **pred prekladom**, takže sa na športové články neminú kredity prekladača.

- **Šport** = reportáže zo zápasov, výsledky, rebríčky, kvalifikácie, súťaže, športovci, prestupy.
- **Nie šport** = politika, diplomacia, ekonomika, vyjadrenia ministrov o športovej politike či hosťovaní podujatí, športová diplomacia, články so športom len okrajovo.

**Čo sa stane so športovým článkom:** soft delete (`deleted_at`), `relevance = 0`, `relevance_note = "auto: sport (AI) – <dôvod>"`, `ai_label = 'sport'`. Riadok sa **nemaže** natvrdo — dedup cez `url_hash` zabráni tomu, aby sa pri ďalšom searchi ingestoval a klasifikoval znova.

**Bezpečnostné pravidlá:**
- každý článok sa klasifikuje len raz (`ai_checked_at`); články s ručne nastavenou `relevance` AI nikdy nemení;
- článok, ktorý sa nepodarilo stiahnuť, sa posúdi podľa titulku, URL a snippetu (poznámka `auto: sport (AI, bez textu) – …`), ak titulok ani snippet nespomína Slovensko; keď sa text neskôr stiahne, posúdi sa text;
- ak API zlyhá, článok ostane neklasifikovaný a skúsi sa pri ďalšom behu — výpadok API nikdy nič nevyradí;
- pri rate limite (HTTP 429) alebo po 3 zlyhaniach za sebou (timeout 30 s na volanie) sa AI kontrola v danom behu zastaví, pipeline teda nečaká na nedostupné API;
- bez `NVIDIA_API_KEY` je filter vypnutý a pipeline beží ako doteraz.

**Kontrola v dashboarde:** `/browse` → tlačidlo **„Vyradené AI“** (alebo filter *Zmazané* → *len vyradené AI*) zobrazí vyradené články s fialovým štítkom **šport (AI)**; dôvod je v tooltipe. Omyl sa vráti štandardným undelete.

**Spätná klasifikácia existujúcich článkov:**

```bash
python classify_existing.py --limit 20            # dry-run: zavolá AI, vypíše výsledky, nič nezapíše
python classify_existing.py --apply --limit 500   # zapíše výsledky
```

Free tier povoľuje ~40 požiadaviek/minútu; `AI_CLASSIFY_DELAY=1.5` drží spätnú klasifikáciu v limite. Vyžaduje migráciu `migrations/003_ai_classification.sql` (stĺpce `ai_label`, `ai_checked_at`).

### AI návrh relevancie

Po filtri športu sa `ai_relevance.py` opýta LLM (NVIDIA API), či sa článok týka Slovenska alebo slovensko-alžírskych vzťahov. Uloží návrh, mieru istoty (0–100) a krátke zdôvodnenie.

- Je to **len návrh**: `relevance` ani `deleted_at` sa nikdy nemenia, rozhoduje používateľ.
- Každý článok sa posudzuje raz. Posudzujú sa len aktívne, neoznačené články s textom.
- `mfa.gov.dz` sa preskakuje, lebo extrahovaný text je tam väčšinou menu webu.
- Meranie cez `eval_ai_relevance.py` v decembri 2026 (súčasný model, vyvážená vzorka 120 článkov mimo `mfa.gov.dz`): 88 % zhoda s ručným označením; 94 % bez 8 článkov, ktorých staršie označenie odporuje pravidlám zadania (voľby diaspóry, šport). Predošlý model mal v novembri 2026 zhodu 95 %.

Vyžaduje migráciu `migrations/004_ai_relevance.sql`; bez nej sa krok preskočí. Staršie články posúdi `python ai_relevance.py --apply --limit N` (bez `--apply` len skúšobný beh).

### API a MCP server

API len na čítanie sa zapne nastavením `API_KEYS`. Kľúč sa posiela ako `Authorization: Bearer <kľúč>` alebo `X-API-Key: <kľúč>`.

| Endpoint | Popis |
|---|---|
| `GET /api/articles` | Články za obdobie (default posledných 7 dní), filtre: relevancia, téma, jazyk, zdroj |
| `GET /api/articles/<id>` | Detail článku s plným textom |
| `GET /api/articles/<id>/page` | Stiahne pôvodnú stránku teraz, nič neukladá |
| `GET /api/meta` | Dostupné hodnoty filtrov |
| `GET /api/openapi.json` | Popis OpenAPI 3 (bez kľúča) |

`mcp_server.py` sprístupní tie isté dáta AI asistentom cez Model Context Protocol, lokálne (stdio) alebo vzdialene (`--http`, kontajner `dz-mcp`). Nastavenie opisuje [DEPLOYMENT.md](DEPLOYMENT.md).

### Záloha a obnova databázy

Stránka správy (`/admin/maintenance`) poskytuje zálohu a obnovu priamo z prehliadača. Vyžaduje prítomnosť `mysqldump` a `mysql` na serveri.

**Záloha** — stiahne úplný `mysqldump` databázy ako `.sql` súbor (názov obsahuje časovú pečiatku).

**Obnova** — nahrá `.sql` dump. Pred importom aplikácia automaticky spustí `migrations/000_init_schema.sql` (`CREATE TABLE IF NOT EXISTS`), čím zabezpečí existenciu všetkých tabuliek. Obnova teda funguje aj na úplne prázdnej databáze.

> **Pozor:** obnova je deštruktívna — existujúce záznamy môžu byť prepísané. Pred spustením sa zobrazí potvrdzovací dialóg.

### Docker

```bash
docker compose up --build
```

`docker-compose.yml` definuje tri kontajnery: `dz-app` (webová aplikácia), `dz-scheduler` (denný beh) a `dz-mcp` (MCP server).

Image je dostupný aj na Docker Hub:

```bash
docker pull eavfeavf/dz-news:latest
```

### Licencia

[MIT](LICENSE). Závislosti majú vlastné licencie; PyMuPDF (extrakcia PDF) je pod licenciou AGPL-3.0.

---

## Français

### À propos

**DZ News Monitor** est une application web Flask qui surveille la couverture médiatique algérienne des relations Slovaquie–Algérie. Elle recherche automatiquement les articles pertinents, en extrait le contenu et les présente dans un tableau de bord de révision permettant de les étiqueter par pertinence et de les exporter pour analyse.

![Tableau de bord](docs/dashboard.png)

![Liste des articles](docs/browse.png)

![Statistiques](docs/stats.png)

*L'interface utilisateur est en slovaque.*

### Fonctionnalités

- Recherche automatique quotidienne via **SerpAPI** (Google Actualités)
- Collecte directe des communiqués de presse du **MAE Algérie** (sans SerpAPI)
- Extraction du texte intégral via **trafilatura** (HTML) et **pymupdf** (PDF)
- Détection de la langue dès la recherche via **langdetect** (titre + extrait), affinée par trafilatura à l'extraction
- Traduction arabe → français via un **backend configurable** — choix entre service local [MarianMT](https://huggingface.co/Helsinki-NLP), **API DeepL**, **Azure Cognitive Translator** ou un **LLM via build.nvidia.com** via `TRANSLATOR_BACKEND` ; `title` + `snippet` traduits automatiquement (pipeline + remplissage) ; `content_text` uniquement lors d'une extraction fraîche ou manuellement via la page de détail
- Étiquetage de pertinence (un article ou tous les articles cochés dans Browse) et workflow de suppression douce
- **Filtre IA du sport** — l'actualité sportive est détectée par un LLM (API NVIDIA, build.nvidia.com) et exclue automatiquement
- **Suggestion de pertinence par IA** — un LLM suggère si un article concerne la Slovaquie ou les relations slovaco-algériennes ; il ne modifie jamais l'étiquette de l'utilisateur
- Export en **Word** et **CSV**
- Pipeline planifié avec un **résumé quotidien par e-mail** (articles nouveaux et revus, suggestion de l'IA, motifs d'exclusion des articles, erreurs SerpAPI)
- **Authentification** — accès après connexion uniquement, trois rôles : `user`, `power`, `admin` (session Flask, table `users` en base)
- **API en lecture seule et serveur MCP** — accès aux articles pour les assistants IA comme Claude (clé API requise)
- Déploiement dockerisé

### Architecture

```
SerpAPI (Google Actualités)  +  MAE Algérie (mfa.gov.dz)
    ↓  search_flow_news.py       — recherche, bundles JSON, détection langue (langdetect)
    ↓  search_mfa_gov.py         — collecte MAE (intégré ou autonome)
bundle/news_bundle_*.json
    ↓  ingest_to_dz_news_reworked.py  — traitement et insertion en base (champ language inclus)
MySQL / MariaDB
    ↓  extract_bulk.py           — récupération des URL, extraction, affinage lang_detected, traduction AR→FR
    ↓  app.py (Flask)
Tableau de bord web              — navigation, étiquetage, export
    ↓  api.py                    — API JSON en lecture seule (/api)
    ↓  mcp_server.py             — serveur MCP pour assistants IA
```

Le démon `scheduler.py` exécute le pipeline chaque jour à `SCHEDULE_TIME` (04:30 par défaut) et envoie un résumé par e-mail : nouveaux articles avec titre, extrait et suggestion de pertinence de l'IA, articles sans texte téléchargé qui mentionnent la Slovaquie, articles revus et nombre d'articles exclus par motif. Les erreurs SerpAPI sont signalées dans l'objet.

### Prérequis

- Python 3.12+
- MySQL / MariaDB
- Clé [SerpAPI](https://serpapi.com/)
- Backend de traduction (un parmi, optionnel) :
  - Service local MarianMT (`TRANSLATOR_BACKEND=local`, défaut)
  - Clé [API DeepL](https://www.deepl.com/pro-api) (`TRANSLATOR_BACKEND=deepl`)
  - Clé [Azure Cognitive Translator](https://azure.microsoft.com/fr-fr/products/ai-services/translator) (`TRANSLATOR_BACKEND=azure`)
  - Clé [NVIDIA build.nvidia.com](https://build.nvidia.com/) (`TRANSLATOR_BACKEND=nvidia`, même `NVIDIA_API_KEY` que le filtre sport)
- `langdetect` (installé via `requirements.txt`)
- Docker (pour le déploiement conteneurisé)

### Installation

```bash
git clone https://github.com/eavf/SK_DZ_media.git
cd SK_DZ_media

python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Copiez `.env.example` en `.env` et renseignez vos identifiants :

```bash
cp .env.example .env
```

### Configuration

Variables clés dans `.env` :

| Variable | Description |
|---|---|
| `SERPAPI_KEY` | Clé SerpAPI pour Google Actualités |
| `DB_HOST / DB_PORT / DB_NAME / DB_USER / DB_PASS` | Connexion MySQL |
| `TRANSLATOR_BACKEND` | Backend de traduction : `local` (défaut), `deepl`, `azure` ou `nvidia` |
| `TRANSLATOR_URL` | URL du service local MarianMT (requis si `TRANSLATOR_BACKEND=local`) |
| `DEEPL_API_KEY` | Clé DeepL (requis si `TRANSLATOR_BACKEND=deepl`) |
| `AZURE_TRANSLATOR_KEY` | Clé Azure Cognitive Translator (requis si `TRANSLATOR_BACKEND=azure`) |
| `AZURE_TRANSLATOR_REGION` | Région Azure (défaut : `westeurope`) |
| `FLASK_SECRET_KEY` | Secret de session Flask |
| `FLASK_PORT` | Port du serveur web (défaut : `5088`) |
| `SMTP_HOST / SMTP_USER / SMTP_PASS / NOTIFY_TO` | Notifications e-mail (optionnel) |
| `PUBLIC_URL` | Adresse publique du site pour les liens du courriel quotidien (compte, fiche d’article) ; vide = sans liens |
| `NVIDIA_API_KEY` | Clé API NVIDIA pour le filtre IA du sport et la suggestion de pertinence (optionnel — désactivés sans elle) |
| `NVIDIA_MODEL` | Modèle LLM (par défaut : `nvidia/nemotron-3.5-super-vl-120b-a12b`) |
| `NVIDIA_TRANSLATE_MODEL` | Modèle LLM pour `TRANSLATOR_BACKEND=nvidia` (par défaut : `nvidia/nemotron-3.5-super-vl-120b-a12b`) |
| `AI_CLASSIFY_ENABLED / AI_CLASSIFY_DELAY` | Désactiver le filtre IA (`0`) / secondes min. entre appels API (par défaut `1.5`) |
| `AI_RELEVANCE_ENABLED / AI_RELEVANCE_MODEL` | Désactiver la suggestion de pertinence (`0`) / modèle LLM (par défaut `nvidia/nemotron-3.5-super-vl-120b-a12b`) |
| `AI_RELEVANCE_SKIP_DOMAINS / AI_RELEVANCE_BATCH` | Domaines non évalués (par défaut aucun) / anciens articles évalués par exécution (par défaut `20`) |
| `AI_FALLBACK_API_KEY / AI_FALLBACK2_API_KEY` | 1er / 2e secours gratuit si le modèle NVIDIA échoue : clé [Groq](https://console.groq.com/keys) ou [OpenRouter](https://openrouter.ai/keys) (vide = désactivé) ; un autre fournisseur nécessite aussi `…_BASE_URL` et `…_MODELS`. `AI_FALLBACK_DAILY_LIMIT` : max. de requêtes par 24 h (Groq par défaut `75`) |
| `SCHEDULE_TIME` | Heure de l'exécution quotidienne, `HH:MM` dans le fuseau `TZ` (par défaut `04:30`) |
| `API_KEYS` | Clés de l'API en lecture seule, séparées par des virgules (vide = API désactivée) |
| `MCP_TOKENS / MCP_PORT` | Clés du serveur MCP distant (par défaut : `API_KEYS`) / port (par défaut `5090`) |
| `FETCH_RELAY_PROXY / FETCH_RELAY_DOMAINS` | Proxy HTTP optionnel pour les sites qui bloquent l'accès depuis l'étranger (vide = désactivé) / domaines toujours téléchargés par ce proxy |

Fichiers de configuration statiques dans `config/` :

| Fichier | Rôle |
|---|---|
| `sources.json` | Domaines d'actualité algériens préférés |
| `ranking.json` | Scores de qualité par domaine |
| `topics.json` | Mots-clés (FR / EN / AR) pour la détection des thèmes |
| `search_terms.json` | Termes de recherche SerpAPI |
| `url_cleanup.json` | Paramètres retirés des URL avant la déduplication |

### Utilisation

**Exécution manuelle du pipeline :**

```bash
# Étape 1 – recherche des articles (SerpAPI + MAE Algérie combinés)
python search_flow_news.py

# Étape 1b – collecte MAE Algérie uniquement (mode autonome)
python search_mfa_gov.py --when 30d

# Étape 2 – ingestion en base de données
python ingest_to_dz_news_reworked.py

# Étape 3 – extraction du texte (+ filtre IA du sport + traduction de l'arabe)
python extract_bulk.py
```

**Démarrage du tableau de bord web :**

```bash
python app.py
# → http://localhost:5088
```

**Démarrage du planificateur (automatisation quotidienne) :**

```bash
python scheduler.py
```

### Configuration des requêtes de recherche

`search_flow_news.py` accepte quatre paramètres qui contrôlent chaque exécution de recherche :

| Paramètre | Défaut | Description |
|---|---|---|
| `--hl` | `fr` | Langue des résultats transmise à SerpAPI (ex. `fr`, `ar`, `en`) |
| `--gl` | `dz` | Pays de recherche transmis à SerpAPI (ex. `dz`, `fr`) |
| `--num` | `20` | Nombre maximum de résultats par requête |
| `--when` | `7d` | Fenêtre temporelle : `1d`, `7d`, `30d`, `2h`, etc. |

**Exécution manuelle depuis l'interface web** (`/search`) : les quatre paramètres sont modifiables dans le formulaire avant chaque exécution. Laisser un champ vide utilise la valeur par défaut.

**Exécution planifiée** (`scheduler.py`) : utilise toujours les valeurs par défaut ci-dessus — le planificateur ne transmet aucun argument au script.

#### Stratégie des requêtes (Q1 / Q2 / Q3)

Chaque exécution lance jusqu'à trois requêtes SerpAPI :

| Requête | Périmètre | Déclenchement |
|---|---|---|
| Q1 | Termes Slovaquie + 4 domaines préférés, les groupes alternent chaque jour | Toujours |
| Q2 | Web algérien large (`site:.dz`) + termes Slovaquie | Toujours |
| Q3 | Repli global — termes Slovaquie + termes Algérie, sans restriction `site:` | Uniquement si Q1+Q2 retournent trop peu de résultats ou aucun article de domaine préféré |

**Composition des chaînes de requête :**

- **Q1 :** `(Slovaquie OR slovaque OR …) (site:aps.dz OR site:algerie360.com OR …)`
- **Q2 :** `site:.dz (Slovaquie OR Slovak OR …)`
- **Q3 :** `(Slovaquie OR Slovak OR …) (Algérie OR Algeria OR …)`

Les termes algériens composés de plusieurs mots sont automatiquement mis entre guillemets (ex. `"El Mouradia"`). Avant l'envoi, le script ajoute la fenêtre temporelle (`when:7d`) et retire les opérateurs `-inurl:`, que le moteur `google_news` ne prend pas en charge. Les URL indésirables (pages de recherche, de tags et de listes) sont écartées des résultats.

**Effet du paramètre `gl` sur chaque requête :**

- **Q1** — impact minimal. Les résultats sont déjà fixés à des domaines spécifiques par la liste `site:`.
- **Q2** — partiel. `site:.dz` restreint déjà aux domaines algériens ; `gl=dz` peut influencer le classement au sein de ces résultats.
- **Q3** — **le plus significatif**. Sans restriction `site:`, `gl=dz` joue le rôle de filtre géographique doux : Google retourne les résultats comme si l'utilisateur cherchait depuis l'Algérie, favorisant naturellement les sources algériennes et francophones. Passer à `gl=fr` déplace le mix vers les sources françaises ; `gl=sk` ferait remonter des sites slovaques — aucune de ces alternatives n'est souhaitable.

#### Limites de longueur des requêtes

Google News tronque silencieusement les requêtes longues (mesuré en 12/2026 : après environ 10 termes et opérateurs `site:` au total). Avec les 12 domaines préférés en tête, les termes slovaques étaient coupés et Q1 renvoyait des articles sur l'or (le mot « or » issu de `OR`). La requête Q1 générée place donc 4 termes slovaques en premier et utilise 4 domaines préférés par jour ; les groupes alternent et la fenêtre de 7 jours couvre l'intervalle.

Le script émet un avertissement au-delà de 4 opérateurs `site:` ou de 1 500 caractères, et une erreur à 2 048 caractères. Dans votre propre préréglage (**Admin → Queries**), utilisez au plus 4 domaines et placez les termes slovaques en premier.


#### Configuration des requêtes et des termes de recherche

- **Termes de recherche** (listes de mots-clés Slovaquie / Algérie) — à modifier via **Admin → Search Terms** (`/admin/search-terms`) ou directement dans `config/search_terms.json`. Les modifications prennent effet immédiatement sans redémarrage.
- **Préréglages de requêtes** — enregistrez des chaînes de requête personnalisées et basculez entre elles via **Admin → Queries** (`/admin/queries`). Le préréglage actif remplace la requête générée automatiquement pour Q1, Q2 ou Q3 indépendamment. Remettre un préréglage sur `default` restaure la génération dynamique à partir des termes de recherche courants.

### Authentification

L'application utilise une authentification par session ; sans connexion, seule la page de connexion est accessible (l'API et le MCP ont leurs propres clés) :

| Rôle | Accès |
|---|---|
| `user` | Navigation des articles, détail article, statistiques ; nouveau téléchargement et traduction d'un article |
| `power` | + Exécuter le pipeline (recherche, ingestion, extraction), étiquetage, suppression et restauration, export, saisie du texte d'un article, exclusion de domaines |
| `admin` | + Modification des enregistrements, gestion des sources, des requêtes, des termes de recherche et des utilisateurs, maintenance |

Les rôles sont hiérarchiques — chaque niveau inclut tout ce qui est en dessous.

**Les tentatives de connexion** sont limitées : après 5 mots de passe erronés de suite, le nom est bloqué pendant 15 minutes, même avec le bon mot de passe. Un navigateur déjà connecté une fois au compte a son propre compteur ; un inconnu qui devine le mot de passe ne bloque donc pas le véritable utilisateur. Un nouveau mot de passe défini par un admin sur `/users` débloque le compte aussitôt ; la suppression de `bundle/login_attempts.json` débloque tout le monde.

**Configuration initiale** (à exécuter une fois sur un nouveau serveur) :

```bash
python setup_db.py
```

Ce script crée la base de données, toutes les tables et vous invite à créer le premier compte administrateur de manière interactive.

Le schéma de base ne contient pas les colonnes des migrations `004_ai_relevance.sql` (suggestion de pertinence par IA) et `005_user_password_change.sql` (changement de mot de passe imposé). Pour une nouvelle installation, exécutez aussi ces deux fichiers.

Pour ajouter d'autres utilisateurs ensuite :

```bash
python create_admin.py                 # admin (défaut)
python create_admin.py --role power    # power user
python create_admin.py --role user     # utilisateur standard
```

> **Installations existantes :** `migrations/000_init_schema.sql` et les migrations `001`–`005` restent disponibles pour une utilisation manuelle ou la mise à niveau d'anciens déploiements. Exécutez une migration avant de déployer le code qui en a besoin.

### Résolution de la date des articles

Chaque article stocke trois champs liés à la date :

| Champ DB | Description |
|---|---|
| `published_at_text` | Chaîne brute renvoyée par SerpAPI (ex. `"Il y a 5 jours"`, `"2025-12-09"`) |
| `published_at_real` | Datetime analysé utilisé pour le tri et l'affichage |
| `published_conf` | Niveau de confiance : `search` (SerpAPI) ou `absolute` (extraction HTML) |

**Pipeline de traitement :**

```
Champ date de SerpAPI
    ↓ search_flow_news._parse_serp_date()
    │
    ├─ date absolue (ex. "2025-12-09")
    │       → stockée comme published_at dans le bundle JSON
    │       → l'ingestion définit published_at_real, published_conf = 'search'
    │
    └─ date relative (ex. "yesterday", "il y a 3 jours")
            → NON stockée dans le bundle — trop peu fiable pour les anciens articles re-surfacés
            → published_at_real reste NULL jusqu'à l'extraction

Extraction HTML (trafilatura via extract_bulk.py / refetch_article.py)
    → lit <meta property="article:published_time"> et balises similaires
    → écrase published_at_real, définit published_conf = 'absolute'
```

**Pourquoi les dates relatives de SerpAPI ne sont pas utilisées :** Google News peut remettre en avant d'anciens articles dans de nouvelles recherches. Une date comme `"yesterday"` est alors calculée par rapport à l'heure de la recherche, et non à la date de publication réelle — ce qui peut donner un résultat décalé de plusieurs mois. Seules les chaînes de dates absolues de SerpAPI sont fiables à l'ingestion ; les autres sont résolues ultérieurement depuis le HTML de l'article.

**Maintenance :** `fix_serp_dates.py` réinitialise les valeurs `published_at_real` éventuellement définies à partir de dates relatives SerpAPI (détectées par correspondance de motif dans `published_at_text`).

**Date de la page et date de recherche** (`choose_published()`) : la date de la page l'emporte si elle est antérieure à celle de la recherche (Google trouve souvent les articles plus tard) ; une date postérieure est en général celle de la dernière modification, on garde alors celle de la recherche. Sans date dans la page, la date de recherche est conservée. La date est lue uniquement dans les métadonnées, jamais devinée dans le texte. aps.dz a sa propre règle (la page contient aussi des dates de menu, p. ex. 2024-03-04) et la date de page d'elmoudjahid.dz est ignorée. `python fix_html_dates.py [--domain aps.dz] [--apply]` corrige les anciens articles datés par le modèle du site (dry-run par défaut, affiche ancienne → nouvelle date).

**Contrôle des données** (`data_checks.py`) : l'e-mail quotidien envoyé à `NOTIFY_TO` signale les articles trouvés au cours des 7 derniers jours dont la date de page précède de plus de 30 jours celle de la recherche (il s'agit souvent d'une date du modèle du site), ainsi que les articles que ni une personne ni l'IA n'a évalués. `python data_checks.py --days 90` les affiche pour une période plus longue, sans rien modifier.

### Extraction PDF

Lorsqu'un résultat de recherche pointe directement vers un PDF (détecté par `Content-Type: application/pdf` ou l'extension `.pdf`), l'extracteur utilise **pymupdf** à la place de trafilatura.

**Filtrage des pages par termes SK :** Seules les pages contenant au moins un terme de recherche Slovaquie configuré sont extraites et stockées. Cela permet de conserver dans `content_text` uniquement le contenu pertinent plutôt que l'intégralité du numéro du journal.

**Détection de l'encodage arabe hérité :** De nombreux journaux algériens en langue arabe distribuent leurs éditions PDF avec d'anciens encodages de polices propriétaires (AXT et similaires). Le texte extrait apparaît sous forme de caractères latins illisibles (`÷õGFô`, `ZƒGJ«ªÉ'`). L'extracteur détecte cela automatiquement et définit `fetch_error = PDF_LEGACY_ENCODING` sans stocker le contenu illisible.

| Valeur de `fetch_error` | Signification |
|---|---|
| `PDF_EXTRACTION_EMPTY` | pymupdf n'a retourné aucun texte (ex. PDF composé uniquement d'images) |
| `PDF_LEGACY_ENCODING` | Encodage de police arabe hérité — le contenu n'est pas stocké |

### Collecteur MAE Algérie

`search_mfa_gov.py` collecte les communiqués de presse directement depuis le site du Ministère algérien des Affaires étrangères (`mfa.gov.dz`), sans SerpAPI.

**Fonctionnement :** Le site MAE est développé avec Next.js. Le script récupère le `buildId` depuis le code source de la page, puis pagine à travers l'endpoint `/_next/data/{buildId}/...`, en filtrant les résultats selon les termes de recherche Slovaquie configurés. Le ministère ne publie le texte intégral qu'en arabe (les versions française et anglaise n'ont en général qu'un titre) ; la Slovaquie est donc recherchée dans le titre français ainsi que dans le titre et le texte intégral arabes. L'article garde le titre et l'URL français ; le texte enregistré est le texte arabe, traduit en français comme les autres articles arabes.

**Intégration :** `search_flow_news.py` appelle le collecteur automatiquement et fusionne ses résultats dans le bundle standard avec ceux de SerpAPI. Le domaine `mfa.gov.dz` est exclu des requêtes SerpAPI pour éviter les doublons.

**Utilisation autonome :**

```bash
python search_mfa_gov.py --when 30d   # 30 derniers jours (défaut)
python search_mfa_gov.py --when 7d    # 7 derniers jours
```

Les résultats sont sauvegardés dans un répertoire dédié `mfa_<timestamp>` sous `bundle/runs/`, au même format que `search_flow_news.py`, et peuvent être ingérés avec `ingest_to_dz_news_reworked.py`.

### Ministères et ambassades des autres pays

`search_mfa_sites.py` fait de même pour les ministères des Affaires étrangères de la Tunisie, du Niger, de la Mauritanie et du Sénégal, et pour leurs ambassades compétentes pour la Slovaquie (Berlin pour le Niger et la Mauritanie, Varsovie pour le Sénégal ; aucun site trouvé pour l'ambassade de Tunisie à Budapest). Il s'exécute à chaque recherche quotidienne, sans SerpAPI, et cherche la Slovaquie dans le texte intégral. Les sites inaccessibles sont signalés dans l'e-mail quotidien.

```bash
python search_mfa_sites.py --when 30d               # tous les sites
python search_mfa_sites.py --when 90d --country tn  # un seul pays
```

**Note SSL :** `mfa.gov.dz` utilise un certificat SSL non vérifiable. Le script contourne la vérification (`verify=False`) et supprime les avertissements correspondants — c'est intentionnel.

### Filtre IA du sport

Après une extraction réussie, `extract_bulk.py` (et `refetch_article.py`) envoie le titre et les 2000 premiers caractères de l'article à un LLM via l'**API NVIDIA** (build.nvidia.com, compatible OpenAI) pour savoir s'il s'agit d'actualité sportive. Le contrôle s'exécute après les filtres par mots-clés et **avant la traduction**, afin de ne pas consommer de crédits de traduction pour les articles sportifs.

- **Sport** = comptes rendus de matchs, résultats, classements, qualifications, compétitions, athlètes, transferts.
- **Pas sport** = politique, diplomatie, économie, déclarations de ministres sur la politique sportive ou l'accueil d'événements, diplomatie sportive, articles ne mentionnant le sport qu'en passant.

**Sort d'un article sportif :** suppression douce (`deleted_at`), `relevance = 0`, `relevance_note = "auto: sport (AI) – <raison>"`, `ai_label = 'sport'`. La ligne n'est **pas** supprimée physiquement — la déduplication par `url_hash` empêche sa réingestion et sa reclassification lorsque la même URL réapparaît.

**Règles de sécurité :**
- chaque article n'est classé qu'une seule fois (`ai_checked_at`) ; les articles dont la `relevance` a été fixée manuellement ne sont jamais modifiés ;
- un article dont le texte n'a pas pu être téléchargé est jugé d'après son titre, son URL et son extrait (note `auto: sport (AI, bez textu) – …`), sauf si le titre ou l'extrait mentionne la Slovaquie ; si le texte est obtenu plus tard, c'est lui qui est jugé ;
- en cas d'échec de l'API, l'article reste non classé et sera retenté au prochain passage — une panne de l'API n'exclut jamais rien ;
- en cas de limite de débit (HTTP 429) ou après 3 échecs consécutifs (timeout de 30 s par appel), le contrôle IA s'arrête pour le passage en cours ;
- sans `NVIDIA_API_KEY`, le filtre est désactivé et le pipeline fonctionne comme avant.

**Vérification dans le tableau de bord :** `/browse` → bouton **« Vyradené AI »** (ou filtre *Zmazané* → *len vyradené AI*) liste les articles exclus avec un badge violet **šport (AI)** ; la raison figure dans l'infobulle. Un faux positif se restaure via l'annulation de suppression standard.

**Classification rétroactive des articles existants :**

```bash
python classify_existing.py --limit 20            # dry-run : appelle l'IA, affiche les résultats, n'écrit rien
python classify_existing.py --apply --limit 500   # enregistre les résultats
```

L'offre gratuite autorise ~40 requêtes/minute ; `AI_CLASSIFY_DELAY=1.5` maintient la classification rétroactive sous cette limite. Nécessite la migration `migrations/003_ai_classification.sql` (colonnes `ai_label`, `ai_checked_at`).

### Suggestion de pertinence par IA

Après le filtre du sport, `ai_relevance.py` demande à un LLM (API NVIDIA) si l'article concerne la Slovaquie ou les relations slovaco-algériennes. Il enregistre la suggestion, un degré de confiance (0–100) et une courte justification.

- Ce n'est **qu'une suggestion** : `relevance` et `deleted_at` ne changent jamais, l'utilisateur décide.
- Chaque article est évalué une seule fois. Seuls les articles actifs, non étiquetés et dotés d'un texte sont évalués.
- `mfa.gov.dz` est ignoré, car le texte extrait y est surtout le menu du site.
- Mesure avec `eval_ai_relevance.py` en décembre 2026 (modèle actuel, échantillon équilibré de 120 articles hors `mfa.gov.dz`) : 88 % de concordance avec l'étiquetage manuel ; 94 % sans les 8 articles dont l'ancienne étiquette contredit les règles du prompt (élections de la diaspora, sport). Le modèle précédent atteignait 95 % en novembre 2026.

Nécessite la migration `migrations/004_ai_relevance.sql` ; sans elle, l'étape est ignorée. Les anciens articles peuvent être évalués avec `python ai_relevance.py --apply --limit N` (simulation sans `--apply`).

### API et serveur MCP

L'API en lecture seule est activée par `API_KEYS`. La clé est envoyée sous la forme `Authorization: Bearer <clé>` ou `X-API-Key: <clé>`.

| Point d'accès | Description |
|---|---|
| `GET /api/articles` | Articles d'une période (7 derniers jours par défaut), filtres : pertinence, thème, langue, source |
| `GET /api/articles/<id>` | Détail de l'article avec le texte intégral |
| `GET /api/articles/<id>/page` | Télécharge la page d'origine maintenant, n'enregistre rien |
| `GET /api/meta` | Valeurs de filtre disponibles |
| `GET /api/openapi.json` | Description OpenAPI 3 (sans clé) |

`mcp_server.py` met les mêmes données à la disposition des assistants IA via le Model Context Protocol, en local (stdio) ou à distance (`--http`, conteneur `dz-mcp`). La configuration est décrite dans [DEPLOYMENT.md](DEPLOYMENT.md).

### Sauvegarde et restauration de la base de données

La page de maintenance (`/admin/maintenance`) offre une interface de sauvegarde et de restauration directement depuis le navigateur. Elle nécessite la présence de `mysqldump` et `mysql` sur le serveur.

**Sauvegarde** — télécharge un dump complet `mysqldump` de la base de données sous forme de fichier `.sql` (le nom inclut un horodatage).

**Restauration** — importe un fichier dump `.sql`. Avant l'import, l'application exécute automatiquement `migrations/000_init_schema.sql` (`CREATE TABLE IF NOT EXISTS`) pour s'assurer que toutes les tables existent. La restauration fonctionne donc également sur une base de données entièrement vide.

> **Attention :** la restauration est destructive — les enregistrements existants peuvent être écrasés. Une boîte de dialogue de confirmation s'affiche avant de procéder.

### Docker

```bash
docker compose up --build
```

`docker-compose.yml` définit trois conteneurs : `dz-app` (application web), `dz-scheduler` (exécution quotidienne) et `dz-mcp` (serveur MCP).

L'image est également disponible sur Docker Hub :

```bash
docker pull eavfeavf/dz-news:latest
```

### Licence

[MIT](LICENSE). Les dépendances ont leurs propres licences ; PyMuPDF (extraction PDF) est sous licence AGPL-3.0.

---

## Changelog

### 2026-12-27
- **Ochrana prihlásenia**: po 5 zlých heslách za sebou je meno na 15 minút zablokované (`login_guard.py`). Prehliadač, z ktorého sa už niekto do účtu prihlásil, má vlastné počítadlo, takže ho cudzie pokusy nezablokujú. Nové heslo od admina účet hneď odblokuje.
- **Hromadné hodnotenie v Browse**: po označení článkov sa dole ukáže lišta relevantné / irelevantné / bez hodnotenia (`/bulk/label`), políčko v hlavičke zoznamu označí všetky. S filtrom „AI návrh“ sa tak dajú rýchlo prejsť staršie neoznačené články.
- **Kontrola údajov v dennom e-maile** (`data_checks.py`): upozorní na články s podozrivým dátumom (stránka o vyše 30 dní staršia než vyhľadávanie) a na články, ktoré neposúdil človek ani AI. Chyby ako pri sarih.dz alebo casbahtribune.dz sa tak ukážu hneď.
- **Automatické testy na GitHube** (`.github/workflows/tests.yml`): bežia po každom pushi do `main` a pri pull requeste.
- **`app.py` rozdelený na menšie časti**: kód stránok je v balíku `web/` podľa oblastí, `app.py` ostal ako vstupný bod. Adresy ani správanie sa nezmenili.
- **Vyhľadávacie výrazy bez reštartu**: zmenu v administrácii si načítal len jeden z dvoch procesov webu, druhý filtroval a zvýrazňoval podľa starých. Náhľad predvolených dopytov ukazuje aktuálne výrazy.
- **Výpisy rubrík nie sú články**: adresy s `/category/` sa vyraďujú už pri vyhľadávaní, po presmerovaní z `google.com/goto` dostanú `relevance=0` (`bad_path_markers` v `config/url_cleanup.json`). Podnet: #4887 z algeriemaintenant.dz.

### 2026-12-26
- **Šport medzi nestiahnutými článkami**: článok bez textu (403, 404, timeout) neprešiel žiadnym filtrom a ostal v Browse. AI ho teraz posúdi podľa titulku, URL a snippetu (`classify_without_text()`, 30 na beh; ručne `classify_existing.py --no-text`). Články so Slovenskom v titulku alebo snippete sa nemenia.
- **Dátum 1. januára z roka autorských práv** (`copyrightYear`, sarih.dz): článok z 2. 11. 2026 bol v štatistikách v týždni od 29. 12. 2025. Použije sa presný dátum zo stránky, inak dátum z vyhľadávania; staré články opraví `fix_html_dates.py`.
- **casbahtribune.dz**: články mali dátum 5. 4. 2023 z kódu stránky, platí dátum z vyhľadávania (`UNRELIABLE_DATE_DOMAINS`).
- **HTTP 429** (priveľa požiadaviek) je prechodná chyba, stiahnutie sa zopakuje po 7 dňoch.

### 2026-12-25
- **MCP: výber krajiny** — `list_articles(country=)` a `krajina` v zadaní prehľadu (`dz` predvolene, `tn`, `ne`, `mr`, `sn`, `all`); stačí napísať „prehľad Tunisko 14 dní“. Detail článku v API vracia `countries`.
- **Model NVIDIA** pre AI filter športu, návrh relevancie aj preklad: `nvidia/nemotron-3.5-super-vl-120b-a12b` (`nemotron-3.5-bolt-e4b` neodpovedá, `nemotron-3-ultra-550b` vracia 404, `nemotron-3-super-120b` 410).
- **AI filter športu** má vypnutý reasoning (`enable_thinking: false`), inak model vrátil prázdnu odpoveď.
- **Dashboard – panel „Externé služby“** (pre prihlásených): stav SerpAPI vrátane zostatku, AI modelov, prekladača, SMTP a relé, odkedy výpadok trvá a kedy služba naposledy fungovala (`service_status.py`, `GET /services/status`). Výsledok platí 30 minút, tlačidlo „Skontrolovať teraz“ ho obnoví.
- **Záloha AI** (`ai_fallback.py`): keď model NVIDIA zlyhá, článok posúdia bezplatné modely cez Groq a potom OpenRouter (`AI_FALLBACK_API_KEY`, `AI_FALLBACK2_API_KEY`). Na Groq odíde najviac 75 dotazov za 24 h (`AI_FALLBACK_DAILY_LIMIT`). **Denný e-mail** upozorní na nefunkčné externé služby a dochádzajúci kredit SerpAPI.

### 2026-12-23
- **README** zosúladené s kódom (roly, denný mail, dopyty Q1/Q2, AI návrh relevancie, API a MCP) a nové snímky aplikácie; doplnený súbor `LICENSE` (MIT). Z dokumentácie odstránené interné adresy.
- **`TRANSLATOR_URL`** už nemá predvolenú hodnotu: pri `TRANSLATOR_BACKEND=local` musí byť v `.env`, inak preklad skončí jasnou chybou.

### 2026-11-22
- **Zmena hesla** používateľom; admin môže zmenu vynútiť alebo nastaviť dočasné heslo (migrácia `005_user_password_change.sql`).
- **Relé nedostupné**: domény z `FETCH_RELAY_DOMAINS` sa skúsia stiahnuť priamo; timeout spojenia s proxy 10 s.

### 2026-11-18 – 2026-11-21
- **SerpAPI retry**: dočasná chyba („try again later“) sa pri vyhľadávaní 2× zopakuje po 60 s.
- **Dashboard „Neúspešná extrakcia“** bez irelevantných, zmazaných a stlmených článkov (číslo aj zoznam po prekliku).
- **AI návrh relevancie k SK–DZ** (`ai_relevance.py`, migrácia `004_ai_relevance.sql`, model NVIDIA nemotron-3-ultra): len návrh v zozname, detaile a filtri, nikdy nemení `relevance`; meranie `eval_ai_relevance.py` — 95 % zhoda mimo mfa.gov.dz. CSV export s textom (`?text=1`), dátové CSV mimo gitu.
- **Deploy** overí `GIT_COMMIT` bežiacich kontajnerov (server bežal zo starého image); `--restart` stiahne nový image.
- **Denný mail**: rozpis, prečo sa nové a znovu videné články do mailu nedostali (šport, duplikát, reklama, nečitateľné, irelevantné, bez SK kontextu, nestiahnuté), AI návrh pri každom článku, PDF ako `PDF <doména>` s úryvkom okolo zmienky o Slovensku (rozsypané titulky sa zahodia), jazyk PDF z textu. Denný beh presunutý z 15:00 na **04:30** (`SCHEDULE_TIME`).
- **MCP pre claude.ai**: kontajner `dz-mcp` (za reverzným proxy s HTTPS), nástroje `list_articles`, `get_article`, `fetch_article_page` (záloha, keď Claude stránku nestiahne sám; API `/api/articles/<id>/page`), `get_filters`, `zadanie_prehladu` + prompt `prehlad_sk_dz` — prehľad stačí vypýtať krátkou správou („prehľad 14 dní, plyn“), Claude hľadá aj sám na webe. Kópie článkov (rovnaký text pod inou URL, napr. aktualizované verzie na radioalgerie.dz) API zlučuje do poľa `copies` (PDF celých čísel novín sa nezlučujú).
- **Relé cez Alžírsko**: voliteľná HTTP proxy v Alžírsku dostupná cez VPN (`FETCH_RELAY_PROXY`). `FETCH_RELAY_DOMAINS` (aps.dz, elmoudjahid.dz) idú vždy cez relé, ostatné weby pri timeoute / 403. Overené: aps.dz a elmoudjahid.dz sa stiahnu (#3993, #4011), lexpressiondz.com blokuje aj z DZ.

### 2026-11-16
- Porovnané možnosti relé v Alžírsku pre weby blokované zo SK (riešenie viď 2026-11-21).
- aps.dz bol 16.11. zo SK dostupný (blokovanie je občasné).
- **Limit opakovaní extrakcie**: automatické opakovanie (timeout, sieť, 5xx) aj `--retry-blocked` len pre články nie staršie ako 30 dní (`RETRY_MAX_AGE_DAYS`); staršie sa počítajú ako zlyhané a opakujú sa len ručne. Bez migrácie DB. Článok #2506 zmazaný a doména `pmb.cuniv-naama.dz` stlmená ručne v UI.
- **Deploy cez internet**: `deploy.sh` skúša viac SSH aliasov v poradí (VPN, potom internet) — pri výpadku VPN ide cez internet.
- **Deploy odolný voči stratovej linke** (trasa občas stráca väčšinu paketov): súbory sa kopírujú cez `rsync --checksum --partial` (len zmenené súbory), každý sieťový krok sa pri chybe spojenia opakuje (8 pokusov, čakanie 10 → 120 s, `DEPLOY_RETRIES`, `DEPLOY_RETRY_DELAY`); SSH keepalive v `~/.ssh/config`.

### 2026-11-15
- **Výpadok vyhľadávania od 12. 10. 2026**: SerpAPI (engine `google`, `tbm=nws`) prestal podporovať `site:` → Q1/Q2 vracali 0 výsledkov, bežal len záložný Q3. Prechod na engine **`google_news`** (okno ako `when:Nd`, `-inurl:` sa odstraňuje, výsledky normalizované na pôvodný formát, filtrovanie podľa `iso_date`). Zameškaný mesiac doplnený jednorazovým hľadaním `--when 35d` (88 nových článkov, napr. slovensko-alžírska dohoda o priemyselnom odpade, blahoželanie slovenského prezidenta).
- **Chyby SerpAPI** sa logujú ako ERROR a denný e-mail má v predmete „⚠ chyba SerpAPI“ (`scheduler.serpapi_errors()`).
- **Pád ingestu**: odkaz `google.com/goto` s 1 400 znakmi prekročil `url_canonical varchar(1024)` → celý ingest zlyhal. Kanonické URL sa ukladajú skrátené (`fit_canonical()`, hash z celej), každý článok sa zapisuje v savepointe (chybný sa preskočí), `gsessionid` sa odstraňuje z kanonickej URL.
- **Časové okno** `35` (bez jednotky) sa bralo ako 7 dní → `normalize_when()` (holé číslo = dni, týždne → dni).
- **Komerčný obsah** sa hľadá len v titulku a snippete — v celom texte označoval politické články (napr. blahoželania) ako `relevance=0`; chybne označené opravené SQL.
- Overené: z alžírskej IP (`extract_bulk --retry-blocked`) sa aps.dz a elmoudjahid.dz stiahnu, zo servera v SK nie.
- Pomalá linka DZ → SK vysvetľuje pomalé kopírovanie konfigurácie pri deployi.

### 2026-11-08 – 2026-11-09
- **Nečitateľné PDF** (`PDF_EXTRACTION_EMPTY` = sken, `PDF_LEGACY_ENCODING` = staré arabské fonty QuarkXPress AXt): `extract_bulk` ich soft-deletne s `relevance=0` a poznámkou `auto: PDF bez textu (…)`; ručne hodnotené sa nemenia. OCR (tesseract ara) otestované a zamietnuté — +100 MB image, minúty na PDF, vo vzorkách (univerzitné plagáty, noviny Sawt al-Ahrar / El Aane) žiadna zmienka o Slovensku. 45 starých článkov uzavretých SQL.
- **DSpace 7** (univerzitné repozitáre Tiaret, Batna, Chlef…): odkaz na súbor vracal prázdnu Angular stránku → `EXTRACTION_EMPTY`; súbor sa teraz sťahuje cez REST API (`/server/api/core/bitstreams/<uuid>/content`, pri `/bitstream/handle/…` cez `search/byItemHandle`). 15 článkov vrátených do fronty.
- **Nežiaduca URL po `google.com/goto`** (`/match-results/`, `/tag/` …): `extract_bulk` po zistení `final_url` kontroluje `bad_path_markers` ako ingest (spoločná `find_bad_path_marker()`) → `relevance=0`, bez AI a prekladu; nový stav `bad_url`.
- **Časové pásmo DB**: každé spojenie nastaví `time_zone` podľa `TZ` aplikácie (Africa/Algiers) — čas ingestu na stránke Process sedí s názvom runu aj v lete (MariaDB na Synology beží v CET/CEST).
- **Process**: súhrn extrakcie ukazuje aj „PDF bez textu“ a „nežiaduca URL“.
- **`deploy.sh --check`**: pri nedostupnom serveri falošne hlásil OK → teraz deploy zastaví (aj `deploy.sh.example`).

### 2026-11-04 – 2026-11-08
- **Refaktoring `config.py`**: bez vedľajších efektov pri importe, `URL.create()` pre DB (heslo so špeciálnymi znakmi), `_env_str`/`_env_path`, `log_prefix` v `Settings`, neplatný `LOG_LEVEL` → `INFO`
- **AI klasifikácia športu**: model `nvidia/nemotron-3.5-bolt-e4b` (pôvodný `llama-3.2-11b-vision` vracia 404)
- **Deduplikácia** (`source_relink.py`):
  - duplikát podľa URL v oboch smeroch (`url_hash` / `final_url_hash`, aj priamy odkaz po `google.com/goto`); novší sa soft-deletne, ručne hodnotené sa nemažú
  - `http` a `https` majú rovnaký `url_hash` (jedna `canonicalize_url()` pre ingest aj extrakciu); prepočet starých záznamov `normalize_url_scheme.py`
  - starým článkom pod `google.com` sa doplní skutočná URL z presmerovania (37 preradených)
  - duplikát podľa textu: rovnaký `content_hash` + zhodný začiatok titulku na tej istej doméne, text ≥ 500 znakov
  - poistka proti falošnej zhode: titulná/jazyková stránka a výpisy (kategória, tag, archív…) ako `final_url` sa ignorujú
  - CLI `source_relink.py [--apply]`: dry-run beží v transakcii s rollbackom (výpis = čo urobí `--apply`)
- **Filter** stránok so zápasmi `alaraby.co.uk/…/match-results/` (v HTML len menu webu)
- **Stránka Process**: stav ingestu a štatistiky každého runu (nové / extrahované / chyby / čaká / vyradené) s preklikom na články; ingest ukladá priečinok runu do `runs.bundle_filename`, staré ingesty dorovnal `backfill_run_bundles.py`; súhrn extrakcie aj s duplikátmi a športom
- **Úvodná stránka**: „Čaká na extrakciu“ vs. „Neúspešná extrakcia“ (rovnaké pravidlá ako `extract_bulk`), čísla sú odkazy na zoznam článkov
- **Prehľad článkov**: filtre `run`/`rstate` a `state`; filter extrakcie sa nestráca po označení článku; „Počet dní“ podľa času DB
- **Detail článku**: sekcia „Možné duplikáty“; ručný fetch a vložený text nič nemažú, len upozornia (vložený text: `content_hash` SHA-256 namiesto MD5)
- **Farebné hlásenia** aj pre kategórie `ok` / `bad` / `warn`
- **Docker image** 1,26 GB → 447 MB (bez `.venv`, `COPY --chown`); deploy cez zdieľané SSH spojenie (`ControlMaster`)

### 2026-10-17
- **Read-only API pre AI** (`api.py`): `GET /api/articles` (obdobie, default 7 dní; filtre relevancia, téma, jazyk, zdroj; voliteľne text), `GET /api/articles/<id>`, `GET /api/meta`, `GET /api/openapi.json`; autentifikácia kľúčom z `API_KEYS`
- **MCP server** (`mcp_server.py`, `requirements-mcp.txt`) pre Claude Desktop / Claude Code nad týmto API

### 2026-10-13/14
- **Google odkazy** (`google.com/goto?url=…`): po fetchi sa článok preradí na skutočnú doménu, duplikát sa skryje (`source_relink.py`, backfill `--apply`: 136 preradených, 79 duplikátov)
- **extract_bulk**: front už neblokujú trvalo neúspešné články; prekladajú sa len ponechané články (nie zmazané/komerčné/`relevance=0`); po DeepL 456 sa preklad v behu zastaví; zapnuté logovanie (súhrn „Hotovo“)
- **`--retry-blocked`** + `SKIP_ENV_LOCAL=1`: znova 403/nedostupné články, aj z lokálneho stroja proti produkčnej DB
- **curl_cffi fallback pri 403**: Akamai/Cloudflare ochrana (alaraby, winwin, france24) prejde aj zo SK servera
- **Timeout** sťahovania 25 → 60 s (pomalé weby generujúce stránku pri prvom otvorení)
- **Prekladový backend `nvidia`** (LLM `nemotron-3-super-120b`, reasoning vypnutý, delenie na časti); **`translate_missing.py`** na dodatočný preklad
- **Denný email**: len relevantné články (text + nie zmazané / `relevance=0` / šport); neoverené len ak spomínajú Slovensko
- **Komerčný filter**: celé slová namiesto podreťazcov, užší zoznam slov, poznámka `auto: …` pri automatickom `relevance=0`; 83 chybne vyradených článkov vrátených na kontrolu
- **Opravy**: `refetch_article` posielal na preklad DeepL kľúč namiesto textu (preklad „c“); hláška po ručnom preklade ukazovala DeepL aj pri inom backende

---

*Developed for monitoring Slovak–Algerian media relations.*
