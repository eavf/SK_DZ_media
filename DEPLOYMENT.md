# Deployment – SK_DZ_media

Aplikácia beží v Docker kontajneri na Synology NAS (port 5088).
Image je uložený na Docker Hub: `eavfeavf/dz-news:latest`.

## Požiadavky

- Docker nainštalovaný lokálne (vrátane buildx pluginu)
- Prístup na Docker Hub účet `eavfeavf`
- SSH prístup na Synology cez alias `synology` v `~/.ssh/config`:

```
Host synology
    HostName <adresa-NAS>
    Port <SSH-port>
    User <používateľ>
    IdentityFile ~/.ssh/id_rsa
```

> Súbory sa kopírujú cez `rsync` (DSM 7 ho má, overené 11/2026): prenesú sa len zmenené súbory (`--checksum`), `--partial` pokračuje v prerušenom prenose. Každý sieťový krok (ssh, rsync) sa pri výpadku spojenia opakuje s narastajúcim čakaním 10 → 120 s (`DEPLOY_RETRIES`, predvolene 8; `DEPLOY_RETRY_DELAY`, predvolene 10 s) — linka DZ→SK občas stráca väčšinu paketov. Chyby vzdialeného príkazu (zlé heslo pre sudo, chyba `docker compose`) sa neopakujú. Ak zlyhajú všetky pokusy, stačí deploy spustiť znova.
>
> Skript skúša aliasy `SYNOLOGY_HOSTS` v poradí (VPN, potom internet). Do oboch aliasov v `~/.ssh/config` pridaj `ServerAliveInterval 15` a `ServerAliveCountMax 8`, aby sa mŕtve spojenie zistilo.

## Prvé nastavenie deploy skriptu

`deploy.sh` je gitignored (obsahuje server-špecifickú konfiguráciu). Vytvor ho z example:

```bash
cp deploy.sh.example deploy.sh
# Uprav DOCKER_IMAGE, SYNOLOGY_HOST, REMOTE_DIR podľa potreby
```

## Štruktúra na Synology

```
/volume1/docker/dz_news/
├── docker-compose.yml
├── templates/          ← volume mount (Flask šablóny)
├── config/             ← volume mount (konfig + JSON súbory)
├── static/             ← volume mount (CSS, JS, obrázky)
├── bundle/             ← volume mount (JSON bundles zo search_flow_news.py)
├── logs/               ← volume mount (log súbory)
├── data/               ← volume mount (dáta)
└── .env                ← environment premenné (DB, API kľúče)
```

> `.env` sa kopíruje automaticky pri `./deploy.sh` a `./deploy.sh --no-rebuild`. Pri prvom nasadení ho treba vytvoriť manuálne podľa `.env.example`.

> **Pozor:** deploy **prepíše** serverový `.env`, `docker-compose.yml`, `templates/`, `config/*.json` a `static/` lokálnymi verziami.
> Ak sa na serveri niečo menilo (nové premenné v `.env`, dopyty uložené cez `/admin/queries` do `config/*.json`), najprv to zosynchronizuj lokálne.
> Porovnanie `.env` len podľa názvov premenných (hodnoty sa nevypíšu):
>
> ```bash
> diff <(ssh synology "grep -oE '^[A-Z_]+=' /volume1/docker/dz_news/.env" | sort) <(grep -oE '^[A-Z_]+=' .env | sort)
> ```
>
> `config/translator_backend` (backend zvolený v admin UI) existuje len na serveri a deploy ho neprepíše.

## Prvé spustenie – prihlásenie na Docker Hub

```bash
docker login
```

Prihlási na Docker Hub účet `eavfeavf`. Pri ďalších deployoch nie je potrebný (prihlasovacie údaje sú uložené).

---

## Full deploy (zmeny v Python kóde)

```bash
./deploy.sh
```

Skript automaticky:
1. Zbuilduje nový Docker image lokálne
2. Pushne image na Docker Hub (`eavfeavf/dz-news:latest`)
3. Skopíruje `docker-compose.yml`, `.env`, `templates/`, `config/`, `static/` na Synology cez rsync (len zmenené súbory, s opakovaním)
4. Nastaví práva na `logs/`, `data/`, `templates/`
5. Pullne nový image na Synology a reštartuje kontajner

## Rýchly deploy (zmeny v config, static alebo templates – bez rebuildu)

```bash
./deploy.sh --no-rebuild
```

Skopíruje `.env`, `templates/`, `config/` a `static/` na Synology a reštartuje kontajner.
Vhodné pre zmeny v `.env`, `config/*.json`, šablónach alebo statickom obsahu.
**Reštart je nutný** – Python moduly sa načítajú len raz pri štarte.

## Rýchly deploy (zmeny iba v šablónach)

```bash
./deploy.sh --tpl-only
```

Skopíruje iba `templates/` na Synology. Zmeny sú aktívne ihneď po refresh stránky – bez rebuildu a bez reštartu.

## Len reštart kontajnera

```bash
./deploy.sh --restart
```

Stiahne aktuálny image z Docker Hubu (`compose pull`) a znovu vytvorí kontajnery, nič nekopíruje. Na konci vypíše verziu (`GIT_COMMIT`) v každom kontajneri; ak sa nezhoduje s lokálnym commitom, len upozorní (napr. lokálne sú novšie commity, ktoré ešte nie sú zbuildované).

## Len build a push image (bez nasadenia)

```bash
./deploy.sh --rebuild
```

Zbuilduje a pushne nový image na Docker Hub. Nasadenie treba spustiť samostatne cez `./deploy.sh --restart`.

## Kontrola nasadenej verzie

Full deploy na konci (v tom istom ssh volaní ako `compose pull` / `up`, sudo sa nepýta druhýkrát) porovná `GIT_COMMIT` v image každého kontajnera z `docker-compose.yml` (`dz-app`, `dz-scheduler`) s lokálnym commitom a overí, že kontajner beží. Pri nesúlade deploy skončí chybou (kód 3) a vypíše príkaz na ručné stiahnutie image — bez tejto kontroly sa nestiahnutý image prejavil až chýbajúcim súborom (`can't open file '/app/ai_relevance.py'`, 11/2026).

Ručne:
```bash
sudo /usr/local/bin/docker exec dz-app env | grep GIT_COMMIT
```

## MCP konektor pre Claude (claude.ai, aplikácia Claude)

Kontajner `dz-mcp` (`python mcp_server.py --http`) sprístupní články ako MCP server — v chate sa potom dá
napísať napr. „Sprav prehľad článkov za posledný týždeň“. Nástroje: `list_articles`, `get_article`,
`fetch_article_page` (stiahne pôvodnú stránku teraz, keď extrakcia zlyhala; nič neukladá), `get_filters`.
Server počúva len na `127.0.0.1:5090`, von ide cez reverzný proxy DSM (HTTPS). Prístup chráni kľúč v adrese —
claude.ai pri vlastnom konektore nevie poslať hlavičku s API kľúčom; bez platného kľúča server vráti 404.

1. **Kľúč** — v `.env` musí byť `API_KEYS` (alebo samostatné `MCP_TOKENS`). Nový kľúč:
   `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`
2. **Deploy** — `./deploy.sh` (plný, kontajner `dz-mcp` pribudne a skontroluje sa aj jeho verzia).
3. **Reverzný proxy (GUI DSM)** — *Ovládací panel → Prihlasovací portál → Rozšírené → Reverzný proxy → Vytvoriť*:
   - Zdroj: protokol **HTTPS**, názov hostiteľa **`mcp.example.com`** (vlastná doména), port **443**
   - Cieľ: protokol **HTTP**, názov hostiteľa **`localhost`**, port **5090**
   - *Vlastná hlavička* netreba. V *Rozšírené nastavenia* zvýš časový limit čítania proxy na **120 s**
     (`fetch_article_page` čaká na pomalé alžírske weby).
4. **Certifikát** — *Ovládací panel → Zabezpečenie → Certifikát → Nastavenia*: pri položke
   `mcp.example.com` vyber certifikát, ktorý túto doménu pokrýva. Port 443 musí byť dostupný z internetu
   a DNS záznam musí smerovať na server.
5. **Kontrola** — `https://mcp.example.com/health` v prehliadači vráti `ok`.
6. **Claude** — *Nastavenia → Konektory → Pridať vlastný konektor*: názov `DZ News`, adresa
   `https://mcp.example.com/mcp/<kľúč>`, OAuth nevypĺňať. Konektor je potom dostupný na webe aj
   v aplikácii Claude (Windows) s tým istým účtom; v chate ho zapneš v ponuke nástrojov.

**Zadanie prehľadu** — server ponúka prompt `prehlad_sk_dz` (v chate *„+“ → DZ News → Prehľad SK–DZ a ďalšie krajiny*,
parametre `dni` a voliteľné `zameranie` a `krajina`). Hovorí, čo do prehľadu patrí (pravidlá ako pri ručnom označovaní),
že DZ News je len jeden zdroj a Claude má hľadať aj sám na webe (FR/AR/EN, alžírske aj slovenské zdroje),
a predpisuje výstup vrátane sekcií „Nájdené mimo DB“ a „Poznámky k DB“. Text: `build_overview_prompt()`.
Stačí aj krátka správa, napr. *„prehľad za 14 dní, zameraj sa na plyn“* — Claude si rovnaké zadanie
vytiahne nástrojom `zadanie_prehladu` (pokyn je v inštrukciách servera). Nástroje DZ News musia byť v chate zapnuté.

**Krajina** — bez uvedenia krajiny platí Alžírsko. Inú stačí napísať do správy: *„prehľad Tunisko 14 dní“*,
*„prehľad všetkých krajín za týždeň“* (samostatná časť pre každú krajinu), *„články z Nigeru za mesiac“*.
Kódy: `dz`, `tn`, `ne`, `mr`, `sn`, `all`; v `list_articles` aj `none` = nezaradené. Ak Claude po nasadení novej
verzie parameter `country` nepozná, má uložený starý zoznam nástrojov — v *Nastavenia → Konektory* konektor
obnov (alebo odpoj a pripoj) a začni nový chat.

Články bez textu si Claude najprv stiahne sám z `url`; `fetch_article_page` je záloha, keď to zlyhá.

Claude Code / iní klienti môžu namiesto kľúča v ceste poslať `Authorization: Bearer <kľúč>` na `https://…/mcp`.
`fetch_article_page` sťahuje len URL článkov z DB (nie ľubovoľné adresy) — weby blokujúce Slovensko
(aps.dz, elmoudjahid.dz) vrátia chybu aj tu.

## Relé cez Alžírsko (voliteľné)

aps.dz, elmoudjahid.dz a niektoré ďalšie weby zo Slovenska nejdú (timeout, 403), z Alžírska áno. Server ich preto
môže sťahovať cez HTTP proxy (tinyproxy) na zariadení v Alžírsku, dostupnom cez VPN.

```
dz-app / extract_bulk (server) ──VPN──► <IP-relé>:8888 (tinyproxy) ──► aps.dz …
```

Overené 21.11.2026 cez proxy: aps.dz 200, elmoudjahid.dz 200, lexpressiondz.com 403 (blokuje aj z DZ; cez proxy to
skúsi curl_cffi s odtlačkom Chrome — CONNECT tunel odtlačok zachová).

### 1. Zariadenie v Alžírsku — tinyproxy
1. V routeri mu rezervuj pevnú adresu.
2. `sudo apt install tinyproxy`
3. V `/etc/tinyproxy/tinyproxy.conf`:
   ```
   Port 8888                # predvolený port balíka
   Timeout 120
   Allow 127.0.0.1
   Allow ::1
   Allow <IP-servera>       # len server s aplikáciou
   ConnectPort 443
   ConnectPort 80
   DisableViaHeader Yes     # a zakomentovať ViaProxyName
   ```
4. `sudo systemctl restart tinyproxy && sudo systemctl enable tinyproxy`
5. Port 8888 **nepresmerovávaj** na routeri — proxy nesmie byť dostupná z internetu.

### 2. Zapnutie v aplikácii
1. Overenie (cez SSH na serveri, len čítanie):
   `curl -x http://<IP-relé>:8888 -s -o /dev/null -w "%{http_code}\n" -m 120 https://www.aps.dz/fr`
2. V lokálnom `.env`: `FETCH_RELAY_PROXY=http://<IP-relé>:8888` (`FETCH_RELAY_DOMAINS=aps.dz,elmoudjahid.dz`) → `./deploy.sh`.
3. V logu `dznews.extract_bulk.log` sú riadky `relé (doména v FETCH_RELAY_DOMAINS)` a `… → skúšam relé`.
   Ak relé nie je dostupné, domény z `FETCH_RELAY_DOMAINS` sa skúsia priamo; pri ostatných ostane pôvodná chyba
   (`relé zlyhalo` v logu) a článok sa skúsi pri ďalšom behu. Zariadenie má bežať v čase denného behu (04:30).

## Manuálny deploy (ak automatický zlyhá)

```bash
# Lokálne – zbuilduj a pushni image
docker build -t eavfeavf/dz-news:latest . && docker push eavfeavf/dz-news:latest

# Na Synology – pullni nový image a reštartuj
ssh synology
cd /volume1/docker/dz_news
sudo docker compose pull
sudo docker compose up -d
```

## Prvé spustenie – vytvorenie databázy

Spusti ako root (admin) databázy z koreňa repozitára. Rovnaké súbory sa dajú vložiť aj v phpMyAdmin → SQL.

```bash
mariadb -u root -p < migrations/000_init_schema.sql                      # databáza dz_news a tabuľky (vrátane 001–003)
mariadb -u root -p dz_news < migrations/004_ai_relevance.sql             # AI návrh relevancie
mariadb -u root -p dz_news < migrations/005_user_password_change.sql     # vynútená zmena hesla
mariadb -u root -p dz_news < migrations/006_countries.sql               # krajiny článkov
mariadb -u root -p dz_news < migrations/007_account_requests.sql        # žiadosti o účet
mariadb -u root -p dz_news < migrations/008_daily_email.sql             # odber denného e-mailu
```

Potom vytvor používateľa pre aplikáciu (nahraď `CHANGE_ME` vlastným heslom):

```sql
CREATE USER IF NOT EXISTS 'dz_app'@'%' IDENTIFIED BY 'CHANGE_ME';
GRANT SELECT, INSERT, UPDATE, DELETE ON `dz_news`.* TO 'dz_app'@'%';
GRANT RELOAD ON *.* TO 'dz_app'@'%';   -- pre FLUSH HOSTS v entrypoint.sh
FLUSH PRIVILEGES;
```

Prihlasovacie údaje nastav v `.env`:
```
DB_USER=dz_app
DB_PASS=<heslo ktoré si nastavil>
```

Prvý admin účet vytvor po nasadení v kontajneri:

```bash
sudo /usr/local/bin/docker exec -it dz-app python create_admin.py
```

> Na vývojovom počítači stačí `python setup_db.py` (README) — založí databázu z `000_init_schema.sql` a admin účet.
> Používa účet z `.env`, ktorý preto musí mať právo vytvárať databázy a tabuľky; `dz_app` nevytvorí
> a migrácie 004 a 005 treba spustiť zvlášť.

---

## DB migrácie

### 001 – tabuľka users (autentifikácia)

Spusti raz pred prvým deployom s autentifikáciou:

```bash
# lokálne (ak máš prístup k DB)
mysql -u root dz_news < migrations/001_add_users.sql

# alebo cez SSH na Synology
ssh synology "mysql -u root dz_news" < migrations/001_add_users.sql
```

Po migrácii vytvor admin účet — cez Container Manager → Terminal alebo SSH:

```bash
ssh synology
sudo /usr/local/bin/docker exec -it dz-app python create_admin.py
```

### Ostatné migrácie

> DB používateľ aplikácie `dz_app` má len `SELECT/INSERT/UPDATE/DELETE` — **nemá `ALTER`**.
> Migrácie, ktoré menia štruktúru tabuliek, preto spúšťaj ako root v **phpMyAdmin na Synology** (DB `dz_news` → záložka SQL).
> Migráciu spusti **pred** deployom nového kódu, ktorý ju potrebuje.

| Migrácia | Obsah |
|---|---|
| `002_user_roles.sql` | CHECK constraint na roly `user` / `power` / `admin` |
| `003_ai_classification.sql` | stĺpce `ai_label`, `ai_checked_at` + index (AI filter športu) — **nutná pred deployom verzie s AI filtrom**, inak `/browse` spadne |
| `004_ai_relevance.sql` | stĺpce `ai_relevance*` (AI návrh relevancie) — bez nej sa návrh preskočí |
| `005_user_password_change.sql` | stĺpce `users.must_change_password`, `password_changed_at` — vynútená zmena hesla adminom; bez nej funguje len zmena vlastného hesla |
| `006_countries.sql` | stĺpec `sources.country`, tabuľka `article_countries`; doterajšie články dostanú Alžírsko — **spusti pred nasadením verzie s krajinami**, inak sa články nových krajín z prvých behov označia ako alžírske |
| `007_account_requests.sql` | stĺpec `users.email` a tabuľka `account_requests` (žiadosti o účet z `/register`); bez nej sa e-maily ani odkaz „Požiadať o účet“ nezobrazia |
| `008_daily_email.sql` | stĺpec `users.daily_email` (odber denného prehľadu v „Môj účet“, po 007); bez neho chodí denný e-mail len na `NOTIFY_TO` |

Príklad (003) — vlož do phpMyAdmin → SQL:

```sql
ALTER TABLE articles
  ADD COLUMN IF NOT EXISTS ai_label varchar(20) DEFAULT NULL,
  ADD COLUMN IF NOT EXISTS ai_checked_at datetime DEFAULT NULL,
  ADD INDEX IF NOT EXISTS idx_articles_ai_label (ai_label);
```

Overenie: `SHOW COLUMNS FROM articles LIKE 'ai%';`

Staršie jednoduché migrácie sa spúšťali aj cez Container Manager → Terminal (funguje len ak má DB používateľ potrebné práva):

```bash
python -c "
from config.config import get_db_engine
from sqlalchemy import text
with get_db_engine().begin() as c:
    c.execute(text('ALTER TABLE articles ADD COLUMN IF NOT EXISTS snippet_fr text DEFAULT NULL AFTER content_text_fr'))
print('OK')
"
```

## Časté problémy

### Permission denied na logs/ alebo iných adresároch
```bash
sudo chmod 777 /volume1/docker/dz_news/logs
sudo chmod 777 /volume1/docker/dz_news/data
sudo chmod 777 /volume1/docker/dz_news/templates
sudo chmod 777 /volume1/docker/dz_news/config
sudo chmod 777 /volume1/docker/dz_news/static
```

### MariaDB zablokovala host (too many connection errors)
V phpMyAdmin → SQL:
```sql
FLUSH HOSTS;
```

### Kontajner beží so starým image
```bash
ssh synology
cd /volume1/docker/dz_news
sudo docker compose down
sudo docker compose pull
sudo docker compose up -d
```

### AI filter športu — spätná klasifikácia po nasadení

Po deployi verzie s AI filtrom (a doplnení `NVIDIA_API_KEY` do `.env`):

```bash
ssh synology
sudo /usr/local/bin/docker exec dz-app python classify_existing.py --limit 20           # dry-run
sudo /usr/local/bin/docker exec dz-app python classify_existing.py --apply --limit 500  # zápis
```

### Overenie verzie bežiaceho kontajnera
```bash
sudo /usr/local/bin/docker exec dz-app env | grep GIT_COMMIT
```
Verzia je aj v pätičke webu a v `/admin/maintenance`.