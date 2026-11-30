"""
AI enrichment with Claude (Anthropic API).

1. enrich_articles()       - tags each new article (region, category, is it a real
                             hacking incident), writes a short English summary and
                             extracts Hong Kong breach incidents for the HK tracker.
2. discover_hk_incidents() - uses Claude's web search to find newly reported Hong
                             Kong hacking / data breach incidents, adds them to the
                             tracker and the news feed, and records which outlets
                             reported them (those outlets become news sources).

Credentials: the API key is read from the ANTHROPIC_API_KEY environment variable
(or the git-ignored .env file in the project folder). Never put it in code.
Without a key the rest of the app works as before; AI features are just skipped.
"""

import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone

from config import REGIONS, NEWS_CATEGORIES
from database import get_db, get_setting, insert_news
import hk_incidents

logger = logging.getLogger(__name__)

MODEL = os.environ.get("AI_MODEL", "claude-opus-5-5")
# Server-side fallback: if the model declines a request (e.g. a false-positive
# safety classification on security news), the API retries it on a fallback model.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
BATCH_SIZE = 10
HKT = timezone(timedelta(hours=8))

STATUS = {"last_enrich": None, "last_discovery": None, "last_error": None,
          "articles_enriched": 0, "incidents_found": 0}
_lock = threading.Lock()
_client = None


# ============================================================
# Client
# ============================================================

_ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
_client_key = None


def _reload_env():
    """Pick up a key added to .env without restarting the app."""
    try:
        from dotenv import dotenv_values
        for k in ("ANTHROPIC_API_KEY", "AI_MODEL"):
            v = (dotenv_values(_ENV_FILE).get(k) or "").strip()
            if v:
                os.environ[k] = v
    except Exception:
        pass


def _api_key():
    _reload_env()
    return (os.environ.get("ANTHROPIC_API_KEY") or "").strip()


def is_configured():
    return bool(_api_key() or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


def is_switched_on():
    """The on/off switch on the Settings page."""
    return get_setting("ai_enabled", "0") == "1"


def is_enabled():
    return is_switched_on() and is_configured()


def _model():
    return os.environ.get("AI_MODEL") or MODEL


def _get_client():
    global _client, _client_key
    key = _api_key()
    if _client is None or key != _client_key:
        import anthropic  # imported lazily so the app runs without the package
        _client = anthropic.Anthropic(api_key=key or None, max_retries=3)
        _client_key = key
    return _client


def _structured_call(system, user, schema, effort="low", tools=None, max_tokens=16000):
    """Call Claude and return the JSON object matching `schema`, or None."""
    import anthropic
    client = _get_client()
    messages = [{"role": "user", "content": user}]
    params = dict(
        model=_model(),
        max_tokens=max_tokens,
        betas=[FALLBACK_BETA],
        fallbacks="default",
        system=system,
        output_config={"effort": effort,
                       "format": {"type": "json_schema", "schema": schema}},
    )
    if tools:
        params["tools"] = tools

    try:
        for _ in range(6):
            resp = client.beta.messages.create(messages=messages, **params)
            if resp.stop_reason != "pause_turn":
                break
            # Long server-tool (web search) turn: send it back so the server continues
            messages = messages + [{"role": "assistant", "content": resp.content}]
    except anthropic.AuthenticationError:
        STATUS["last_error"] = "Invalid ANTHROPIC_API_KEY"
        logger.error("AI: invalid API key")
        return None
    except anthropic.RateLimitError:
        STATUS["last_error"] = "Rate limited by Anthropic API; will retry next run"
        logger.warning(STATUS["last_error"])
        return None
    except anthropic.APIStatusError as e:
        STATUS["last_error"] = f"API error {e.status_code}: {e.message}"
        logger.error(f"AI: {STATUS['last_error']}")
        return None
    except anthropic.APIConnectionError as e:
        STATUS["last_error"] = f"Network error: {e}"
        logger.error(f"AI: {STATUS['last_error']}")
        return None

    if resp.stop_reason == "refusal":
        logger.warning(f"AI request declined (request {resp._request_id})")
        return None
    if resp.stop_reason == "max_tokens":
        logger.warning("AI response hit max_tokens; skipping this batch")
        return None

    # The JSON answer is the text after the last tool/search block
    tail = []
    for block in resp.content:
        if block.type == "text":
            tail.append(block.text)
        else:
            tail = []
    try:
        return json.loads("".join(tail))
    except ValueError:
        logger.error("AI returned invalid JSON")
        return None


# ============================================================
# Schemas
# ============================================================

def _nullable(schema):
    return {"anyOf": [schema, {"type": "null"}]}


INCIDENT_PROPS = {
    "organization": {"type": "string", "description": "Affected organisation / platform, name as commonly used in Hong Kong (Chinese name if it has one, plus English name/brand in brackets if useful)"},
    "matches_existing": _nullable({"type": "string", "description": "Exact name from the existing incident list if this is the same incident, else null"}),
    "incident_date": {"type": "string", "description": "Date the incident was publicly announced/reported, YYYY-MM-DD"},
    "affected_text": {"type": "string", "description": "Scale in Traditional Chinese as reported, e.g. 約7,500人, 逾921,000人, 約53,000宗預訂, 待公布"},
    "affected_count": _nullable({"type": "integer", "description": "Number from affected_text, null if not published"}),
    "count_type": {"type": "string", "enum": ["people", "records", "unknown"]},
    "confirmed": {"type": "boolean", "description": "False if the figure is unconfirmed/estimated by media only"},
    "data_types": {"type": "string", "description": "Types of leaked data in Traditional Chinese, e.g. 姓名、電話、電郵"},
    "summary": {"type": "string", "description": "One-sentence English summary of the incident"},
}
INCIDENT_SCHEMA = {"type": "object", "properties": INCIDENT_PROPS,
                   "required": list(INCIDENT_PROPS), "additionalProperties": False}

ENRICH_SCHEMA = {
    "type": "object",
    "properties": {"articles": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "id": {"type": "integer"},
            "summary": {"type": "string"},
            "region": {"type": "string", "enum": list(REGIONS)},
            "category": {"type": "string", "enum": list(NEWS_CATEGORIES)},
            "is_hacking_incident": {"type": "boolean"},
            "hk_incident": _nullable(INCIDENT_SCHEMA),
        },
        "required": ["id", "summary", "region", "category", "is_hacking_incident", "hk_incident"],
        "additionalProperties": False,
    }}},
    "required": ["articles"],
    "additionalProperties": False,
}

ENRICH_SYSTEM = f"""You classify cybersecurity news articles for a security news dashboard used by a Hong Kong security team.

For each article return:
- summary: 1-2 sentence factual English summary (who, what happened, impact). No hype.
- region: the region the story is ABOUT (victim / affected location), not where the outlet is.
  Use "hong_kong" for anything about Hong Kong organisations or people. Use "global" for
  stories with no specific region. Allowed: {", ".join(REGIONS)}.
- category: one of {", ".join(NEWS_CATEGORIES)}. Use "hacking_incident" only when the article
  reports an actual attack, breach, data leak, ransomware or unauthorised access against a
  real organisation. Vulnerability advisories are "cve"; research/analysis is "vendor_research"
  or "blog"; CERT advisories are "government".
- is_hacking_incident: true only for actual incidents as defined above (not hackathons,
  "growth hacking", product launches, generic advice or vulnerability disclosures).
- hk_incident: ONLY if the article reports a specific Hong Kong organisation suffering a
  hacking / data breach / leak / ransomware / unauthorised access incident, extract it;
  otherwise null. If it is the same incident as one in the existing list, set
  matches_existing to that exact name. Write affected_text and data_types in Traditional Chinese.

Return every article id you were given, exactly once."""


DISCOVERY_SCHEMA = {
    "type": "object",
    "properties": {"incidents": {"type": "array", "items": {
        "type": "object",
        "properties": {
            **INCIDENT_PROPS,
            "articles": {"type": "array", "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "url": {"type": "string"},
                    "publisher": {"type": "string"},
                    "published_date": {"type": "string", "description": "YYYY-MM-DD"},
                },
                "required": ["title", "url", "publisher", "published_date"],
                "additionalProperties": False,
            }},
        },
        "required": list(INCIDENT_PROPS) + ["articles"],
        "additionalProperties": False,
    }}},
    "required": ["incidents"],
    "additionalProperties": False,
}


# ============================================================
# 1. Article enrichment
# ============================================================

def _pending_articles(limit):
    since = (datetime.utcnow() - timedelta(days=14)).isoformat()
    hk_since = (datetime.utcnow() - timedelta(days=60)).isoformat()
    conn = get_db()
    rows = conn.execute('''
        SELECT n.id, n.title, n.summary, n.content, n.url, n.region, n.category,
               n.published_date, n.priority_score, s.name AS source_name
        FROM news n LEFT JOIN sources s ON n.source_id = s.id
        WHERE COALESCE(n.ai_processed, 0) = 0
          AND (n.published_date >= ? OR (n.region = 'hong_kong' AND n.published_date >= ?))
        ORDER BY (n.region = 'hong_kong') DESC, n.is_hacking_incident DESC, n.published_date DESC
        LIMIT ?
    ''', (since, hk_since, limit)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _apply_enrichment(result, articles_by_id):
    hacking_top = get_setting('hacking_always_top', '1') == '1'
    conn = get_db()
    done = 0
    incidents = []
    try:
        for a in result.get("articles", []):
            art = articles_by_id.get(a.get("id"))
            if not art:
                continue
            is_hack = bool(a["is_hacking_incident"])
            conn.execute('''
                UPDATE news SET ai_summary = ?, region = ?, category = ?, is_hacking_incident = ?,
                       ai_processed = 1,
                       priority_score = CASE WHEN ? THEN MAX(priority_score, 100) ELSE priority_score END,
                       priority_label = CASE WHEN ? THEN 'critical' ELSE priority_label END
                WHERE id = ?
            ''', (a["summary"][:600], a["region"], a["category"], 1 if is_hack else 0,
                  is_hack and hacking_top, is_hack and hacking_top, art["id"]))
            done += 1
            if a.get("hk_incident"):
                inc = dict(a["hk_incident"])
                inc["source_urls"] = [{"url": art["url"], "name": art["source_name"], "title": art["title"]}]
                incidents.append(inc)
        conn.commit()
    finally:
        conn.close()
    for inc in incidents:
        if hk_incidents.upsert_incident(inc, origin='ai') == 'inserted':
            STATUS["incidents_found"] += 1
    return done


def enrich_articles(limit=None):
    """Tag + summarise new articles with Claude. Safe to call often."""
    if not is_enabled():
        return {"skipped": "AI not configured"}
    if not _lock.acquire(blocking=False):
        return {"skipped": "already running"}
    try:
        limit = limit or int(get_setting('ai_max_articles_per_run', '40') or 40)
        pending = _pending_articles(limit)
        total = 0
        for i in range(0, len(pending), BATCH_SIZE):
            batch = pending[i:i + BATCH_SIZE]
            payload = [{
                "id": a["id"], "title": a["title"], "source": a["source_name"],
                "published": (a["published_date"] or "")[:10],
                "source_region": a["region"], "source_category": a["category"],
                "text": ((a["summary"] or "") + " " + (a["content"] or ""))[:1500],
            } for a in batch]
            user = ("Existing Hong Kong incident list (organisation names):\n"
                    + json.dumps(hk_incidents.org_names(), ensure_ascii=False)
                    + "\n\nArticles:\n" + json.dumps(payload, ensure_ascii=False))
            result = _structured_call(ENRICH_SYSTEM, user, ENRICH_SCHEMA, effort="low")
            if result is None:
                break  # stop on errors; untouched articles are retried next run
            total += _apply_enrichment(result, {a["id"]: a for a in batch})
        STATUS["last_enrich"] = datetime.utcnow().isoformat()
        STATUS["articles_enriched"] += total
        if total:
            STATUS["last_error"] = None
        logger.info(f"AI enrichment: {total}/{len(pending)} articles processed")
        return {"processed": total, "pending": len(pending)}
    finally:
        _lock.release()


# ============================================================
# 2. Web discovery of Hong Kong incidents
# ============================================================

def _ai_source_id():
    """A disabled placeholder source that owns articles found by AI web search."""
    conn = get_db()
    url = "ai://web-search/hong-kong-incidents"
    conn.execute('''
        INSERT OR IGNORE INTO sources (name, url, category, feed_type, region, enabled, auto_discovered)
        VALUES ('AI Web Discovery (HK incidents)', ?, 'hacking_incident', 'ai', 'hong_kong', 0, 1)
    ''', (url,))
    conn.commit()
    sid = conn.execute("SELECT id FROM sources WHERE url = ?", (url,)).fetchone()[0]
    conn.close()
    return sid


def discover_hk_incidents(days=14):
    """Search the web for newly reported Hong Kong hacking / data breach incidents."""
    if not is_enabled():
        return {"skipped": "AI not configured"}
    today = datetime.now(HKT).strftime("%Y-%m-%d")
    existing = [{"organization": i["organization"], "date": i["incident_date"],
                 "affected": i["affected_text"]}
                for i in hk_incidents.list_incidents()[:80]]
    system = ("You are a Hong Kong cybersecurity news researcher. Use web search to find "
              "hacking, data breach, data leak, ransomware and unauthorised-access incidents "
              "affecting Hong Kong organisations. Search in both English and Traditional Chinese "
              "(e.g. 資料外洩, 黑客入侵, 私隱專員公署 通報). Only report incidents confirmed by a news "
              "outlet, the organisation itself, PCPD or HKCERT. Never invent figures: if the "
              "number affected has not been published, use 待公布 and null.")
    user = (f"Today is {today} (Hong Kong time). Find incidents publicly reported in the last "
            f"{days} days, and any new figures for incidents already in this list:\n"
            + json.dumps(existing, ensure_ascii=False)
            + "\n\nReturn new incidents, plus existing ones only if the affected number or "
              "data types have been updated (set matches_existing). For each, list the news "
              "articles (title, url, publisher, date) you found it in - newest first.")
    tools = [{"type": "web_search_20260209", "name": "web_search", "max_uses": 10,
              "user_location": {"type": "approximate", "country": "HK",
                                "timezone": "Asia/Hong_Kong"}}]
    result = _structured_call(system, user, DISCOVERY_SCHEMA, effort="medium", tools=tools)
    STATUS["last_discovery"] = datetime.utcnow().isoformat()
    if not result:
        return {"error": STATUS["last_error"] or "no result"}

    source_id = _ai_source_id()
    new_incidents = new_articles = 0
    for inc in result.get("incidents", []):
        articles = inc.pop("articles", [])
        inc["source_urls"] = [{"url": a["url"], "name": a["publisher"], "title": a["title"]} for a in articles]
        if hk_incidents.upsert_incident(inc, origin='ai') == 'inserted':
            new_incidents += 1
        for a in articles:
            if not a["url"].startswith("http"):
                continue
            hk_incidents.record_publisher(hk_incidents._domain(a["url"]), a["publisher"],
                                          a["published_date"], a["title"], a["url"])
            if insert_news({
                "title": a["title"][:500], "url": a["url"], "summary": inc.get("summary", ""),
                "source_id": source_id, "category": "hacking_incident", "region": "hong_kong",
                "priority_score": 100, "priority_label": "critical",
                "is_hacking_incident": True, "published_date": a["published_date"],
                "tags": a["publisher"],
            }):
                new_articles += 1
    # mark the AI-found articles as processed so they aren't re-tagged
    conn = get_db()
    conn.execute("UPDATE news SET ai_processed = 1, ai_summary = COALESCE(ai_summary, summary) "
                 "WHERE source_id = ? AND COALESCE(ai_processed, 0) = 0", (source_id,))
    conn.commit()
    conn.close()

    added_sources = hk_incidents.add_publisher_sources()
    STATUS["incidents_found"] += new_incidents
    STATUS["last_error"] = None
    logger.info(f"AI HK discovery: {new_incidents} new incidents, {new_articles} new articles, "
                f"{added_sources} outlet sources added")
    return {"new_incidents": new_incidents, "new_articles": new_articles,
            "sources_added": added_sources}


def status():
    return {**STATUS, "configured": is_configured(), "switched_on": is_switched_on(),
            "enabled": is_enabled(), "model": _model()}
