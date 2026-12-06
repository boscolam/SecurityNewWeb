"""
Hong Kong hacking / data breach incident tracker.

- hk_incidents:  one row per incident (organisation, date, scale, data types)
- hk_publishers: news outlets that report Hong Kong cyber incidents, ranked by
                 how recently they posted; the most active are added as
                 news sources automatically.

Incidents come from these places:
  origin='curated' data/hk_incidents.json in the repo - the maintained list.
                   Edit it, push to GitHub, and every install syncs it
                   (on start-up and every 3 hours, when the file changes).
  origin='seed'    rows created by v2.9.0-2.9.2 from the initial list
                   (kept up to date from the curated file too)
  origin='ai'      extracted by Claude from news articles / web search
  origin='manual'  added by hand on the HK Incidents page (never overwritten)
"""

import hashlib
import json
import os
import re
import time
import logging
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote_plus, urlparse

import feedparser

from database import get_db, get_setting

logger = logging.getLogger(__name__)

# Google News searches used to find which outlets report HK cyber incidents
HK_INCIDENT_SEARCHES = [
    "https://news.google.com/rss/search?q=%22Hong+Kong%22+(hacked+OR+%22data+breach%22+OR+ransomware+OR+cyberattack+OR+%22data+leak%22)+when:30d&hl=en-HK&gl=HK&ceid=HK:en",
    "https://news.google.com/rss/search?q=%E9%A6%99%E6%B8%AF+(%E9%BB%91%E5%AE%A2+OR+%E8%B3%87%E6%96%99%E5%A4%96%E6%B4%A9+OR+%E5%8B%92%E7%B4%A2%E8%BB%9F%E4%BB%B6+OR+%E7%B6%B2%E7%B5%A1%E6%94%BB%E6%93%8A+OR+%E5%85%A5%E4%BE%B5)+when:30d&hl=zh-HK&gl=HK&ceid=HK:zh-Hant",
]

# Keywords used when building a per-outlet Google News feed
OUTLET_FEED_QUERY = '(黑客 OR 資料外洩 OR 資料外泄 OR 勒索軟件 OR 網絡攻擊 OR hacked OR "data breach" OR ransomware OR cyberattack) when:30d'
GN_LANG = {"zh": "hl=zh-HK&gl=HK&ceid=HK:zh-Hant", "en": "hl=en-HK&gl=HK&ceid=HK:en"}

# Domains that are aggregators or not real outlets
IGNORED_PUBLISHER_DOMAINS = {"news.google.com", "google.com", "youtube.com", "facebook.com", "msn.com", "yahoo.com"}

CURATED_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "hk_incidents.json")
_curated_cache = {"mtime": None, "data": None}


def load_curated():
    """Read data/hk_incidents.json (cached until the file changes)."""
    try:
        mtime = os.path.getmtime(CURATED_FILE)
    except OSError:
        return {"incidents": []}
    if _curated_cache["mtime"] != mtime:
        try:
            with open(CURATED_FILE, encoding="utf-8") as f:
                _curated_cache["data"] = json.load(f)
        except (OSError, ValueError) as e:
            logger.error(f"Cannot read {CURATED_FILE}: {e}")
            _curated_cache["data"] = {"incidents": []}
        _curated_cache["mtime"] = mtime
    return _curated_cache["data"]


def curated_aliases():
    return {i["organization"]: i.get("aliases") or [] for i in load_curated().get("incidents", [])}


def org_key(name):
    """Normalise an organisation name so the same incident isn't stored twice."""
    return re.sub(r"[\s\(\)（）\-_.,，、/／]+", "", (name or "").lower())


# ============================================================
# Schema
# ============================================================

def init_tables(conn):
    """Create HK incident tables, add AI columns to news, seed initial data."""
    cur = conn.cursor()
    cur.execute('''
        CREATE TABLE IF NOT EXISTS hk_incidents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            incident_date TEXT NOT NULL,
            date_precision TEXT DEFAULT 'day',
            organization TEXT NOT NULL,
            org_key TEXT UNIQUE NOT NULL,
            affected_text TEXT,
            affected_count INTEGER,
            count_type TEXT DEFAULT 'unknown',
            confirmed INTEGER DEFAULT 0,
            data_types TEXT,
            summary TEXT,
            source_urls TEXT DEFAULT '[]',
            origin TEXT DEFAULT 'ai',
            created_date TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_date TEXT DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_hk_incident_date ON hk_incidents(incident_date DESC)')
    inc_cols = {r[1] for r in cur.execute("PRAGMA table_info(hk_incidents)")}
    if 'source_checked' not in inc_cols:
        cur.execute("ALTER TABLE hk_incidents ADD COLUMN source_checked TEXT")
    if 'first_reported' not in inc_cols:
        cur.execute("ALTER TABLE hk_incidents ADD COLUMN first_reported TEXT")
    cur.execute('''
        CREATE TABLE IF NOT EXISTS hk_publishers (
            domain TEXT PRIMARY KEY,
            name TEXT,
            article_count INTEGER DEFAULT 0,
            latest_date TEXT,
            latest_title TEXT,
            latest_url TEXT,
            source_id INTEGER,
            updated_date TEXT DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # AI columns on news
    cols = {r[1] for r in cur.execute("PRAGMA table_info(news)")}
    if 'ai_summary' not in cols:
        cur.execute("ALTER TABLE news ADD COLUMN ai_summary TEXT")
    if 'ai_processed' not in cols:
        cur.execute("ALTER TABLE news ADD COLUMN ai_processed INTEGER DEFAULT 0")
    cur.execute('CREATE INDEX IF NOT EXISTS idx_news_ai_processed ON news(ai_processed)')

    defaults = {
        'ai_enabled': ('0', 'Use Claude AI for tagging, summaries and HK incident discovery (needs ANTHROPIC_API_KEY)'),
        'ai_max_articles_per_run': ('40', 'Max articles the AI tags/summarises per run (cost control)'),
        'ai_web_discovery_hours': ('6', 'Hours between AI web searches for new HK incidents (0=off)'),
        'hk_auto_add_sources': ('1', 'Automatically add outlets reporting HK incidents as news sources'),
        'hk_max_auto_sources': ('15', 'Max number of auto-added HK outlet sources'),
    }
    for key, (value, desc) in defaults.items():
        cur.execute("INSERT OR IGNORE INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (key, value, desc))

    conn.commit()


# ============================================================
# Incidents CRUD
# ============================================================

def _norm_sources(items):
    """Sources are stored as [{url, name, title, published?, first?}]; older rows may hold
    plain URL strings. first=True marks the outlet that reported the incident first."""
    out, seen = [], set()
    for it in items or []:
        if isinstance(it, str):
            it = {'url': it, 'name': _domain(it), 'title': ''}
        if not isinstance(it, dict) or not str(it.get('url', '')).startswith('http'):
            continue
        if it['url'] in seen:
            continue
        seen.add(it['url'])
        item = {'url': it['url'], 'name': it.get('name') or _domain(it['url']),
                'title': it.get('title') or ''}
        if it.get('published'):
            item['published'] = it['published']
        if it.get('first') is True:
            item['first'] = True
        out.append(item)
    return out


def _apply_first_source(merged, curated):
    """The curated file decides which outlet reported first: when it flags a source,
    move the flag to that URL (adding the source if the 10-link cap dropped it)."""
    flagged = next((s for s in curated if s.get('first') is True), None)
    if not flagged:
        return merged
    out = [{k: v for k, v in s.items() if k != 'first'} for s in merged]
    for s in out:
        if s['url'] == flagged['url']:
            s['first'] = True
            break
    else:
        out = [dict(flagged)] + out[:9]
    return out


def _load_sources(raw):
    try:
        return _norm_sources(json.loads(raw or '[]'))
    except ValueError:
        return []


def _row_to_dict(row):
    d = dict(row)
    d['source_urls'] = _load_sources(d.get('source_urls'))
    return d


def list_incidents(year=None):
    conn = get_db()
    if year:
        rows = conn.execute(
            "SELECT * FROM hk_incidents WHERE substr(incident_date,1,4) = ? "
            "ORDER BY incident_date DESC, id DESC", (str(year),)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM hk_incidents ORDER BY incident_date DESC, id DESC").fetchall()
    conn.close()
    return [_row_to_dict(r) for r in rows]


def incident_years():
    conn = get_db()
    rows = conn.execute("SELECT DISTINCT substr(incident_date,1,4) y FROM hk_incidents ORDER BY y DESC").fetchall()
    conn.close()
    return [r['y'] for r in rows]


def incident_totals(incidents):
    """Totals like the source table: confirmed people, plus records/bookings separately."""
    people = sum(i['affected_count'] or 0 for i in incidents
                 if i['count_type'] == 'people' and i['confirmed'])
    records = sum(i['affected_count'] or 0 for i in incidents
                  if i['count_type'] == 'records' and i['confirmed'])
    unconfirmed = sum(1 for i in incidents if not i['confirmed'])
    return {'people': people, 'records': records, 'count': len(incidents), 'unconfirmed': unconfirmed}


def last_updated():
    conn = get_db()
    row = conn.execute("SELECT MAX(updated_date) m FROM hk_incidents").fetchone()
    conn.close()
    return row['m'] if row else None


def org_names(limit=200):
    conn = get_db()
    rows = conn.execute("SELECT organization FROM hk_incidents ORDER BY incident_date DESC LIMIT ?",
                        (limit,)).fetchall()
    conn.close()
    return [r['organization'] for r in rows]


def upsert_incident(inc, origin='ai'):
    """Insert a new incident or merge into an existing one with the same organisation.

    inc keys: incident_date (YYYY-MM-DD), organization, affected_text, affected_count,
    count_type, confirmed, data_types, summary, source_urls (list), matches_existing (optional)
    Returns 'inserted', 'updated' or None.
    """
    org = (inc.get('matches_existing') or inc.get('organization') or '').strip()
    if not org or not inc.get('incident_date'):
        return None
    if not re.match(r'^\d{4}-\d{2}-\d{2}$', inc['incident_date']):
        return None
    key = org_key(org)
    urls = _norm_sources(inc.get('source_urls'))

    conn = get_db()
    try:
        existing = conn.execute("SELECT * FROM hk_incidents WHERE org_key = ?", (key,)).fetchone()
        if existing:
            old_sources = _load_sources(existing['source_urls'])
            merged_urls = _norm_sources(old_sources + urls)[:10]
            # Never overwrite hand-entered rows except to add sources
            if existing['origin'] == 'manual':
                conn.execute("UPDATE hk_incidents SET source_urls = ? WHERE id = ?",
                             (json.dumps(merged_urls), existing['id']))
                conn.commit()
                return 'updated'
            # Fill in newly published figures (e.g. 待公布 -> 約50,000人)
            new_count = inc.get('affected_count')
            count, text, ctype, confirmed = (existing['affected_count'], existing['affected_text'],
                                             existing['count_type'], existing['confirmed'])
            if new_count is not None and (count is None or (inc.get('confirmed') and not confirmed)):
                count, text = new_count, inc.get('affected_text') or text
                ctype, confirmed = inc.get('count_type') or ctype, 1 if inc.get('confirmed') else 0
            data_types = existing['data_types'] or inc.get('data_types')
            if inc.get('data_types') and (not existing['data_types'] or '待' in existing['data_types']
                                          or '確定中' in existing['data_types']):
                data_types = inc['data_types']
            changed = (count, text, ctype, confirmed, data_types, merged_urls) != (
                existing['affected_count'], existing['affected_text'], existing['count_type'],
                existing['confirmed'], existing['data_types'], old_sources)
            if not changed:
                return None
            conn.execute('''
                UPDATE hk_incidents SET affected_count=?, affected_text=?, count_type=?, confirmed=?,
                       data_types=?, source_urls=?, summary=COALESCE(summary, ?),
                       updated_date=CURRENT_TIMESTAMP
                WHERE id=?
            ''', (count, text, ctype, confirmed, data_types, json.dumps(merged_urls),
                  inc.get('summary'), existing['id']))
            conn.commit()
            return 'updated'

        conn.execute('''
            INSERT INTO hk_incidents (incident_date, date_precision, organization, org_key,
                affected_text, affected_count, count_type, confirmed, data_types, summary,
                source_urls, origin)
            VALUES (?, 'day', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (inc['incident_date'], org, key, inc.get('affected_text') or '未公布',
              inc.get('affected_count'), inc.get('count_type') or 'unknown',
              1 if inc.get('confirmed') else 0, inc.get('data_types') or '', inc.get('summary'),
              json.dumps(urls[:10]), origin))
        conn.commit()
        logger.info(f"New HK incident ({origin}): {org} {inc['incident_date']}")
        return 'inserted'
    finally:
        conn.close()


def delete_incident(incident_id):
    conn = get_db()
    conn.execute("DELETE FROM hk_incidents WHERE id = ?", (incident_id,))
    conn.commit()
    conn.close()


def latest_hk_news(limit=30):
    conn = get_db()
    rows = conn.execute('''
        SELECT n.id, n.title, n.url, n.summary, n.ai_summary, n.published_date, s.name AS source_name
        FROM news n LEFT JOIN sources s ON n.source_id = s.id
        WHERE n.region = 'hong_kong' AND (n.is_hacking_incident = 1 OR n.category = 'hacking_incident')
        ORDER BY n.published_date DESC LIMIT ?
    ''', (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ============================================================
# Outlet (publisher) discovery
# ============================================================

def _domain(url):
    host = (urlparse(url).hostname or '').lower()
    return host[4:] if host.startswith('www.') else host


def _ignored(domain):
    return any(domain == d or domain.endswith('.' + d) for d in IGNORED_PUBLISHER_DOMAINS)


def record_publisher(domain, name, published, title, url):
    """Record one article from an outlet (used by RSS discovery and AI web search)."""
    domain = (domain or '').lower()
    if not domain or _ignored(domain):
        return
    conn = get_db()
    row = conn.execute("SELECT * FROM hk_publishers WHERE domain = ?", (domain,)).fetchone()
    if row:
        newer = published and (not row['latest_date'] or published > row['latest_date'])
        conn.execute('''
            UPDATE hk_publishers SET name = COALESCE(?, name), article_count = article_count + 1,
                   latest_date = ?, latest_title = ?, latest_url = ?, updated_date = CURRENT_TIMESTAMP
            WHERE domain = ?
        ''', (name, published if newer else row['latest_date'], title if newer else row['latest_title'],
              url if newer else row['latest_url'], domain))
    else:
        conn.execute('''
            INSERT INTO hk_publishers (domain, name, article_count, latest_date, latest_title, latest_url)
            VALUES (?, ?, 1, ?, ?, ?)
        ''', (domain, name or domain, published, title, url))
    conn.commit()
    conn.close()


def discover_publishers():
    """Find which outlets have posted about HK cyber incidents recently (Google News),
    rank them by latest post, and add the most active ones as news sources."""
    seen = 0
    counts = {}
    for feed_url in HK_INCIDENT_SEARCHES:
        try:
            feed = feedparser.parse(feed_url, agent='Mozilla/5.0 (CyberSecNews)')
        except Exception as e:
            logger.warning(f"Publisher discovery fetch failed: {e}")
            continue
        for e in feed.entries:
            src = e.get('source') or {}
            domain = _domain(src.get('href', ''))
            name = src.get('title')
            if not domain or _ignored(domain):
                continue
            published = None
            if e.get('published_parsed'):
                published = datetime(*e.published_parsed[:6]).isoformat()
            title = re.sub(r'\s+-\s+[^-]+$', '', e.get('title', ''))
            counts.setdefault(domain, {'name': name, 'n': 0, 'latest': None, 'title': None, 'url': None})
            c = counts[domain]
            c['n'] += 1
            if published and (not c['latest'] or published > c['latest']):
                c.update(latest=published, title=title, url=e.get('link'))
            seen += 1

    conn = get_db()
    for domain, c in counts.items():
        # The search window is 30 days, so the count is a 30-day snapshot.
        conn.execute('''
            INSERT INTO hk_publishers (domain, name, article_count, latest_date, latest_title, latest_url)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(domain) DO UPDATE SET
                name = excluded.name,
                article_count = MAX(hk_publishers.article_count, excluded.article_count),
                latest_date = CASE WHEN excluded.latest_date > COALESCE(hk_publishers.latest_date, '')
                                   THEN excluded.latest_date ELSE hk_publishers.latest_date END,
                latest_title = CASE WHEN excluded.latest_date > COALESCE(hk_publishers.latest_date, '')
                                    THEN excluded.latest_title ELSE hk_publishers.latest_title END,
                latest_url = CASE WHEN excluded.latest_date > COALESCE(hk_publishers.latest_date, '')
                                  THEN excluded.latest_url ELSE hk_publishers.latest_url END,
                updated_date = CURRENT_TIMESTAMP
        ''', (domain, c['name'], c['n'], c['latest'], c['title'], c['url']))
    conn.commit()
    conn.close()

    added = add_publisher_sources()
    logger.info(f"HK publisher discovery: {seen} articles from {len(counts)} outlets, {added} sources added")
    return {'articles': seen, 'outlets': len(counts), 'sources_added': added}


def add_publisher_sources():
    """Add a per-outlet news source for the most active / most recent HK outlets."""
    if get_setting('hk_auto_add_sources', '1') != '1':
        return 0
    max_sources = int(get_setting('hk_max_auto_sources', '15') or 15)
    since = (datetime.utcnow() - timedelta(days=30)).isoformat()
    conn = get_db()
    try:
        have = conn.execute("SELECT COUNT(*) FROM hk_publishers WHERE source_id > 0").fetchone()[0]
        room = max_sources - have
        if room <= 0:
            return 0
        candidates = conn.execute('''
            SELECT * FROM hk_publishers
            WHERE source_id IS NULL AND article_count >= 2 AND latest_date >= ?
            ORDER BY latest_date DESC, article_count DESC LIMIT ?
        ''', (since, room)).fetchall()
        added = 0
        for p in candidates:
            # Google News only returns an outlet's articles in its own language
            # edition, so try the likely language first and check the feed works.
            zh = any('一' <= ch <= '鿿' for ch in (p['latest_title'] or '') + (p['name'] or ''))
            url = None
            for lang in (['zh', 'en'] if zh else ['en', 'zh']):
                q = quote_plus(f"site:{p['domain']} {OUTLET_FEED_QUERY}")
                candidate = f"https://news.google.com/rss/search?q={q}&{GN_LANG[lang]}"
                try:
                    if feedparser.parse(candidate, agent='Mozilla/5.0 (CyberSecNews)').entries:
                        url = candidate
                        break
                except Exception:
                    pass
            if not url:
                # -1 = tried, no usable feed; don't retry every run
                conn.execute("UPDATE hk_publishers SET source_id = -1 WHERE domain = ?", (p['domain'],))
                continue
            cur = conn.execute('''
                INSERT OR IGNORE INTO sources (name, url, category, feed_type, region, enabled, auto_discovered)
                VALUES (?, ?, 'web_news', 'rss', 'hong_kong', 1, 1)
            ''', (f"{p['name']} - HK 網絡安全 (auto)", url))
            sid = cur.lastrowid if cur.rowcount else conn.execute(
                "SELECT id FROM sources WHERE url = ?", (url,)).fetchone()[0]
            conn.execute("UPDATE hk_publishers SET source_id = ? WHERE domain = ?", (sid, p['domain']))
            added += cur.rowcount
            logger.info(f"Added HK outlet source: {p['name']} ({p['domain']})")
        conn.commit()
        return added
    finally:
        conn.close()


def list_publishers(limit=20):
    conn = get_db()
    rows = conn.execute('''
        SELECT * FROM hk_publishers ORDER BY latest_date DESC, article_count DESC LIMIT ?
    ''', (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ============================================================
# Finding news links (來源) for incidents - no AI needed
# ============================================================

_ALIAS_STOPWORDS = {"app", "apps", "手機", "應用程式", "集團", "公司", "香港", "hong", "kong", "hk",
                    "limited", "ltd", "group", "平台", "事故", "報道", "供應商事故", "四校"}
INCIDENT_NEWS_TERMS = "(資料外洩 OR 資料外泄 OR 黑客 OR 入侵 OR 外洩 OR 外泄 OR 勒索 OR 網絡攻擊 OR breach OR hacked OR cyberattack)"


def incident_aliases(org):
    """Names to search for and to require in headlines for an incident."""
    known = curated_aliases().get(org)
    if known:
        return known
    names = [org]
    names += re.findall(r'[\(（]([^\)）]+)[\)）]', org)          # text in brackets
    base = re.sub(r'[\(（][^\)）]*[\)）]', ' ', org)
    names += re.split(r'[\s、,，/／]+', base)
    out = []
    for n in names:
        n = n.strip()
        cjk = any('一' <= ch <= '鿿' for ch in n)
        if not n or n.lower() in _ALIAS_STOPWORDS or len(n) < (2 if cjk else 3):
            continue
        if n not in out:
            out.append(n)
    return out[:3] or [org]


HKT = timezone(timedelta(hours=8))


def _hkt(struct_time):
    """feedparser's UTC time tuple -> 'YYYY-MM-DD HH:MM' in Hong Kong time.

    Google News only keeps the date for older stories and reports them at exactly
    07:00:00 / 08:00:00 GMT; a time exactly on the hour is treated as date-only
    ('YYYY-MM-DD') so we never show a made-up time.
    """
    if not struct_time:
        return None
    if struct_time.tm_min == 0 and struct_time.tm_sec == 0:
        return '%04d-%02d-%02d' % struct_time[:3]
    return datetime(*struct_time[:6], tzinfo=timezone.utc).astimezone(HKT).strftime('%Y-%m-%d %H:%M')


def _when_key(value):
    # same day: a real time sorts before a date-only value
    return (value[:10], value[11:16] or '99:99')


def _earlier(a, b):
    """The earlier of two 'YYYY-MM-DD[ HH:MM]' strings (either may be empty)."""
    vals = [x for x in (a, b) if x]
    return min(vals, key=_when_key) if vals else None


def _search_incident_news(inc, max_results=3):
    """Search Google News for reports of one incident around its date.

    Returns (sources, first_reported): up to max_results links (one per outlet,
    Chinese edition first) and the earliest publication time (HKT) of any
    headline that names the organisation.
    """
    aliases = incident_aliases(inc['organization'])
    try:
        d = date.fromisoformat(inc['incident_date'])
    except ValueError:
        return [], None
    days_before, days_after = (3, 30) if inc.get('date_precision') != 'month' else (3, 45)
    names = " OR ".join(f'"{a}"' for a in aliases[:2])
    query = (f"({names}) {INCIDENT_NEWS_TERMS} "
             f"after:{d - timedelta(days=days_before)} before:{d + timedelta(days=days_after)}")
    found, publishers, earliest = [], set(), None
    for lang in ("zh", "en"):
        url = f"https://news.google.com/rss/search?q={quote_plus(query)}&{GN_LANG[lang]}"
        try:
            feed = feedparser.parse(url, agent='Mozilla/5.0 (CyberSecNews)')
        except Exception as e:
            logger.warning(f"Incident source search failed for {inc['organization']}: {e}")
            continue
        for e in feed.entries:
            title = e.get('title', '')
            # The headline must name the organisation (avoids unrelated stories)
            if not any(a.lower() in title.lower() for a in aliases):
                continue
            published = _hkt(e.get('published_parsed'))
            # first report: from the day before the incident date (earlier hits are
            # usually unrelated stories that happen to share a name)
            if published and published[:10] >= str(d - timedelta(days=1)):
                earliest = _earlier(earliest, published)
            src = e.get('source') or {}
            name = src.get('title') or _domain(src.get('href', ''))
            if len(found) >= max_results or name in publishers:   # one link per outlet
                continue
            publishers.add(name)
            found.append({'url': e.get('link'), 'name': name, 'published': published,
                          'title': re.sub(r'\s+-\s+[^-]+$', '', title)})
    return found, earliest


def find_incident_sources(limit=40, recheck_hours=12):
    """Fill the 來源 column: find news links for incidents that have none (or few,
    for recent incidents). Runs without AI."""
    now = datetime.utcnow()
    recent = (now - timedelta(days=14)).strftime('%Y-%m-%d')
    checked_before = (now - timedelta(hours=recheck_hours)).isoformat()
    conn = get_db()
    rows = conn.execute('''
        SELECT * FROM hk_incidents
        WHERE (source_checked IS NULL OR source_checked < ?)
          AND (source_urls IS NULL OR source_urls IN ('', '[]') OR incident_date >= ?
               OR first_reported IS NULL)
        ORDER BY incident_date DESC LIMIT ?
    ''', (checked_before, recent, limit)).fetchall()
    conn.close()

    filled = 0
    for row in rows:
        inc = _row_to_dict(row)
        new, earliest = _search_incident_news(inc, max_results=max(0, 3 - len(inc['source_urls'])))
        merged = _norm_sources(inc['source_urls'] + new)[:10]
        first = _earlier(inc.get('first_reported'), earliest)
        conn = get_db()
        conn.execute("UPDATE hk_incidents SET source_urls = ?, source_checked = ?, first_reported = ? WHERE id = ?",
                     (json.dumps(merged, ensure_ascii=False), now.isoformat(), first, inc['id']))
        conn.commit()
        conn.close()
        if new:
            filled += 1
        time.sleep(1)   # be polite to Google News
    logger.info(f"Incident sources: checked {len(rows)}, added links to {filled}")
    return {'checked': len(rows), 'filled': filled}


# ============================================================
# Sync from the curated file (data/hk_incidents.json)
# ============================================================

def curated_updated_at():
    return load_curated().get("updated_at")


def sync_curated(force=False):
    """Apply data/hk_incidents.json to the database when the file has changed.

    Curated values are authoritative for seed / curated / AI rows; rows added by
    hand on the page are never overwritten (only new news links are merged).
    """
    try:
        with open(CURATED_FILE, "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return {"skipped": "no curated file"}
    if not force and get_setting("hk_curated_hash") == digest:
        return {"skipped": "unchanged"}

    inserted = updated = 0
    conn = get_db()
    try:
        for c in load_curated().get("incidents", []):
            org = (c.get("organization") or "").strip()
            day = c.get("date") or ""
            if not org or not re.match(r"^\d{4}-\d{2}-\d{2}$", day):
                logger.warning(f"Curated incident skipped (needs organization and YYYY-MM-DD date): {c}")
                continue
            key = org_key(org)
            sources = _norm_sources(c.get("sources"))
            fields = (day, c.get("precision") or "day", c.get("affected_text") or "未公布",
                      c.get("affected_count"), c.get("count_type") or "unknown",
                      1 if c.get("confirmed") else 0, c.get("data_types") or "")
            row = conn.execute("SELECT * FROM hk_incidents WHERE org_key = ?", (key,)).fetchone()
            first = c.get("first_reported") or None
            if not row:
                conn.execute('''
                    INSERT INTO hk_incidents (incident_date, date_precision, affected_text, affected_count,
                        count_type, confirmed, data_types, organization, org_key, source_urls, origin,
                        first_reported)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'curated', ?)
                ''', fields + (org, key, json.dumps(sources, ensure_ascii=False), first))
                inserted += 1
                continue
            first = _earlier(first, row["first_reported"])
            merged = _apply_first_source(
                _norm_sources(_load_sources(row["source_urls"]) + sources)[:10], sources)
            if row["origin"] == "manual":
                new_values = (row["incident_date"], row["date_precision"], row["affected_text"],
                              row["affected_count"], row["count_type"], row["confirmed"], row["data_types"])
            else:
                new_values = fields
            old_values = (row["incident_date"], row["date_precision"], row["affected_text"],
                          row["affected_count"], row["count_type"], row["confirmed"], row["data_types"])
            if (new_values == old_values and merged == _load_sources(row["source_urls"])
                    and first == row["first_reported"]):
                continue
            conn.execute('''
                UPDATE hk_incidents SET incident_date=?, date_precision=?, affected_text=?, affected_count=?,
                       count_type=?, confirmed=?, data_types=?, source_urls=?, first_reported=?,
                       updated_date=CURRENT_TIMESTAMP
                WHERE id=?
            ''', new_values + (json.dumps(merged, ensure_ascii=False), first, row["id"]))
            updated += 1
        conn.execute('''
            INSERT INTO settings (key, value, description) VALUES ('hk_curated_hash', ?, 'Last synced data/hk_incidents.json (internal)')
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
        ''', (digest,))
        conn.commit()
    finally:
        conn.close()
    logger.info(f"Curated HK incidents synced: {inserted} new, {updated} updated")
    return {"inserted": inserted, "updated": updated}
