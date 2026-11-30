"""
Hong Kong hacking / data breach incident tracker.

- hk_incidents:  one row per incident (organisation, date, scale, data types)
- hk_publishers: news outlets that report Hong Kong cyber incidents, ranked by
                 how recently they posted; the most active are added as
                 news sources automatically.

Incidents come from three places:
  origin='seed'   the initial 2026 list (updated to 2026-11-28)
  origin='ai'     extracted by Claude from news articles / web search
  origin='manual' added by hand on the HK Incidents page
"""

import json
import re
import logging
from datetime import datetime, timedelta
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

# fmt: off
# Initial list: 2026年香港主要資料外洩及相關事件一覽 (更新至2026年11月28日)
# (date, precision, organisation, affected_text, affected_count, count_type, confirmed, data_types)
SEED_INCIDENTS = [
    ("2026-11-28", "day", "建造業議會 (CIC APP)", "初步約500,000人", 500000, "people", 1, "工人姓名等資料（不涉財務資料）"),
    ("2026-11-27", "day", "八達通", "約7,500客戶及約22,000商戶", 29500, "people", 1, "客戶：姓名、相片、部分自動增值資料；商戶：聯絡人姓名、職位、電郵、電話"),
    ("2026-11-27", "day", "AEON信貸財務", "待公布", None, "unknown", 0, "系統遭未經授權查閱／入侵（暫無證據顯示資料被不當使用）"),
    ("2026-11-27", "day", "康文署 SmartPLAY 康體通", "初步約90,000人", 90000, "people", 1, "姓名、性別、出生日期、地址、電郵及電話號碼"),
    ("2026-11-27", "day", "保柏 Bupa 手機 App", "約7,252人", 7252, "people", 1, "姓名、身份證號碼、出生日期、地址、健康資料、保單及索償資料"),
    ("2026-11-26", "day", "康宏", "待公布", None, "unknown", 0, "仍在確定中（後勤及客戶專頁受影響）"),
    ("2026-11-26", "day", "24/7 Fitness", "待公布", None, "unknown", 0, "姓名、手機、電郵、住址、出生日期、緊急聯絡人、照片、進店及消費紀錄、部分身份證及健康資料"),
    ("2026-11-25", "day", "城市售票網 (URBTIX)", "約1,300,000人", 1300000, "people", 1, "用戶名稱／姓名、電話、電郵"),
    ("2026-11-25", "day", "香港藝術節", "數千人（待確認）", None, "people", 0, "姓名、電話、電郵、郵寄地址及信用卡號碼（待核實）"),
    ("2026-11-24", "day", "OneDegree", "約110,000人", 110000, "people", 1, "姓名、身份證號碼及影像、出生日期、相片、財務資料（含少數銀行戶口）"),
    ("2026-11-24", "day", "港怡醫院應用程式", "約490,000人（未確認）", 490000, "people", 0, "病人姓名、身份證明文件號碼、聯絡資料"),
    ("2026-11-19", "day", "蘇黎世保險（香港）", "38,453人", 38453, "people", 1, "姓名、身份證／護照號碼、出生日期、電郵、電話、保單資料"),
    ("2026-11-17", "day", "屈臣氏集團供應商事故", "0人個資外洩", 0, "people", 1, "僅部分業務搜尋／目錄數據（不涉香港及亞洲個人資料）"),
    ("2026-11-16", "day", "東瀛遊", "未公布", None, "unknown", 0, "姓名、聯絡資料、出生日期、身份證／旅遊證件及出行資料"),
    ("2026-11-16", "day", "香港都會大學", "約5,000人", 5000, "people", 1, "姓名、出生日期、聯絡資料、學費繳交紀錄"),
    ("2026-11-14", "day", "實惠、萬寧等網購騙案報道", "未公布外洩人數", None, "unknown", 0, "疑似姓名、電話、訂單編號及購物資料"),
    ("2026-11-12", "day", "崇光百貨 (SOGO)", "約820,000人", 820000, "people", 1, "會員號碼、姓名、電話、電郵、會員積分"),
    ("2026-11-12", "day", "周生生", "待確認", None, "unknown", 0, "會員姓名、聯絡、訂單、信用卡末4位"),
    ("2026-11-10", "day", "香港科技園公司", "200+員工及88間顧問供應商", 200, "people", 1, "姓名、電話、電郵及約2,600份招標紀錄"),
    ("2026-11-03", "day", "MoneySmart", "約305,000項紀錄", 305000, "records", 1, "姓名、出生日期、地址、聯絡、財務資料及725項部分信用卡號"),
    ("2026-10-30", "day", "國泰航空", "約53,000宗預訂", 53000, "records", 1, "預訂編號、乘客姓名、航班資料（小部分）"),
    ("2026-10-26", "day", "百老滙", "未公布", None, "unknown", 0, "疑似姓名、電話、購買產品及金額"),
    ("2026-10-05", "day", "友和香港", "初步790人", 790, "people", 1, "疑似姓名、電話、送貨地址及訂單資料"),
    ("2026-10-02", "day", "香港航空", "初步815人", 815, "people", 1, "疑似姓名、電話、航班日期及航線"),
    ("2026-09-01", "day", "鄰住買", "33,054人", 33054, "people", 1, "姓名、電話、電郵、訂單及送貨／提貨地址"),
    ("2026-07-02", "day", "信興集團", "逾921,000人", 921000, "people", 1, "顧客姓名、地址、電話、電郵；員工／供應商另涉身分證及銀行戶口"),
    ("2026-05-01", "month", "Canvas平台（四校）", "153,886人（城大146,969、演藝4,584、建造2,333、科大待核實）", 153886, "people", 1, "師生姓名、電郵、學號／職員編號及課程平台訊息"),
    ("2026-04-23", "day", "又一村花園俱樂部", "9,045人", 9045, "people", 1, "會員及員工姓名、聯絡及俱樂部管理資料"),
    ("2026-04-04", "day", "醫管局九龍東聯網", "逾56,000人", 56000, "people", 1, "病人及少量員工姓名、身分證號碼、聯絡及臨床相關資料"),
]
# fmt: on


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
        'ai_enabled': ('1', 'Use Claude AI for tagging, summaries and HK incident discovery (needs ANTHROPIC_API_KEY)'),
        'ai_max_articles_per_run': ('40', 'Max articles the AI tags/summarises per run (cost control)'),
        'ai_web_discovery_hours': ('6', 'Hours between AI web searches for new HK incidents (0=off)'),
        'hk_auto_add_sources': ('1', 'Automatically add outlets reporting HK incidents as news sources'),
        'hk_max_auto_sources': ('15', 'Max number of auto-added HK outlet sources'),
    }
    for key, (value, desc) in defaults.items():
        cur.execute("INSERT OR IGNORE INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (key, value, desc))

    if not cur.execute("SELECT 1 FROM settings WHERE key = 'hk_incidents_seeded'").fetchone():
        for row in SEED_INCIDENTS:
            date, prec, org, text, count, ctype, confirmed, data = row
            cur.execute('''
                INSERT OR IGNORE INTO hk_incidents
                (incident_date, date_precision, organization, org_key, affected_text,
                 affected_count, count_type, confirmed, data_types, origin)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'seed')
            ''', (date, prec, org, org_key(org), text, count, ctype, confirmed, data))
        cur.execute("INSERT INTO settings (key, value, description) VALUES "
                    "('hk_incidents_seeded', '1', 'Initial HK incident list loaded (internal)')")
    conn.commit()


# ============================================================
# Incidents CRUD
# ============================================================

def _row_to_dict(row):
    d = dict(row)
    try:
        d['source_urls'] = json.loads(d.get('source_urls') or '[]')
    except ValueError:
        d['source_urls'] = []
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
    urls = [u for u in (inc.get('source_urls') or []) if isinstance(u, str) and u.startswith('http')]

    conn = get_db()
    try:
        existing = conn.execute("SELECT * FROM hk_incidents WHERE org_key = ?", (key,)).fetchone()
        if existing:
            merged_urls = list(dict.fromkeys(json.loads(existing['source_urls'] or '[]') + urls))[:10]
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
                existing['confirmed'], existing['data_types'], json.loads(existing['source_urls'] or '[]'))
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
