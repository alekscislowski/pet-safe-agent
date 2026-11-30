"""
Pet Safe Agent: Supabase storage.

Used automatically by agent.py and telegram_bot.py when these are set:
    export SUPABASE_URL=https://your-project.supabase.co
    export SUPABASE_KEY=your-secret-key        (Project Settings > API Keys; keep it private)

Tables are created by schema.sql (run it once in the Supabase SQL Editor).
"""

import math
import os
import re
from datetime import datetime, timedelta, timezone

try:
    from supabase import create_client
except ImportError:
    raise SystemExit("Missing library. Run:  python3 -m pip install supabase")

def _clean_url(raw):
    """Accept the common copy-paste mistakes and turn them into https://<ref>.supabase.co."""
    url = raw.strip().strip('"').strip("'").rstrip("/")
    m = re.search(r"supabase\.com/dashboard/project/([a-z0-9]+)", url)  # dashboard link pasted by mistake
    if m:
        return f"https://{m.group(1)}.supabase.co"
    url = re.sub(r"/(rest|auth|storage)/v1.*$", "", url)               # API path pasted by mistake
    if not url.startswith("http"):
        url = "https://" + url
    if not re.fullmatch(r"https://[a-z0-9]+\.supabase\.co", url):
        raise SystemExit(f"SUPABASE_URL looks wrong: {url}\n"
                         "It should look exactly like https://abcdefghijk.supabase.co "
                         "(Project Settings > Data API > Project URL).")
    return url


SUPABASE_URL = _clean_url(os.environ["SUPABASE_URL"])
sb = create_client(SUPABASE_URL, os.environ["SUPABASE_KEY"].strip().strip('"').strip("'"))


def check_connection():
    """Fail fast with a clear message instead of a confusing error later."""
    try:
        sb.table("cases").select("id").limit(1).execute()
    except Exception as e:
        msg = str(e)
        if "PGRST205" in msg or "does not exist" in msg or "schema cache" in msg:
            hint = "The tables are missing. Run schema.sql in Supabase > SQL Editor."
        elif "401" in msg or "Invalid API key" in msg or "JWT" in msg or "permission denied" in msg:
            hint = "SUPABASE_KEY is wrong. Use the secret (sb_secret_...) or service_role key, not the anon/publishable key."
        else:
            hint = f"Check SUPABASE_URL ({SUPABASE_URL}) and SUPABASE_KEY."
        raise SystemExit(f"Could not connect to Supabase: {msg}\n{hint}")


# ---------------------------------------------------------------- helpers
def _num(code):
    """'CASE-1001' -> 1001. Raises ValueError for anything else."""
    m = re.search(r"(\d+)\s*$", str(code))
    if not m:
        raise ValueError(f"Unknown id {code}")
    return int(m.group(1))


def _now():
    return datetime.now(timezone.utc)


def parse_ts(s):
    """Parse Postgres timestamps on any Python 3 version."""
    s = s.replace("Z", "+00:00").replace(" ", "T")
    s = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], s)
    return datetime.fromisoformat(s)


def _words(text):
    return {w.strip(".,").lower() for w in (text or "").split() if len(w) > 2}


def _score(a, b):
    wa, wb = _words(a), _words(b)
    return round(min(len(wa & wb) / max(len(wa | wb), 1) * 2.5, 0.95), 2) if wa and wb else 0.0


def _dist_km(lat1, lng1, lat2, lng2):
    if None in (lat1, lng1, lat2, lng2):
        return None
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return round(2 * r * math.asin(math.sqrt(a)), 1)


def _case(r):
    return {"case_id": f"CASE-{r['id']}", "reporter_id": r["reporter_id"], "species": r["species"],
            "description": r["description"], "count": r["count"],
            "location": {"text": r["location_text"], "lat": r["lat"], "lng": r["lng"]},
            "urgency": r["urgency"], "condition_flags": r["condition_flags"] or [],
            "photo_ids": r["photo_ids"] or [], "status": r["status"], "outcome": r["outcome"],
            "assigned_to": r["assigned_to"], "notes": r["notes"], "created": r["created_at"]}


def _lost(r):
    return {"lost_report_id": f"LOST-{r['id']}", "owner_id": r["owner_id"], "pet_name": r["pet_name"],
            "species": r["species"], "description": r["description"], "microchipped": r["microchipped"],
            "last_seen": {"text": r["last_seen_text"], "lat": r["last_seen_lat"], "lng": r["last_seen_lng"],
                          "when": r["last_seen_when"]},
            "photo_ids": r["photo_ids"] or [], "status": r["status"], "created": r["created_at"]}


# ---------------------------------------------------------------- lookups used by the bot
def get_case(case_id):
    try:
        rows = sb.table("cases").select("*").eq("id", _num(case_id)).execute().data
    except ValueError:
        return None
    return _case(rows[0]) if rows else None


def get_lost(lost_report_id):
    try:
        rows = sb.table("lost_reports").select("*").eq("id", _num(lost_report_id)).execute().data
    except ValueError:
        return None
    return _lost(rows[0]) if rows else None


def list_cases(limit=30):
    rows = sb.table("cases").select("*").order("id", desc=True).limit(limit).execute().data
    return [_case(r) for r in rows]


def log_alert(case_id, recipients, message, delivered):
    sb.table("alerts").insert({"case_id": _num(case_id), "recipients": list(recipients),
                               "message": message, "delivered": delivered}).execute()


def count_follow_ups(case_id):
    return len(sb.table("follow_ups").select("id").eq("case_id", _num(case_id)).execute().data)


def add_follow_up(case_id, chat_id, delay_seconds, check):
    due = (_now() + timedelta(seconds=delay_seconds)).isoformat()
    row = sb.table("follow_ups").insert({"case_id": _num(case_id), "chat_id": chat_id, "due_at": due,
                                         "check_text": check}).execute().data[0]
    return row["id"]


def pending_follow_ups():
    rows = sb.table("follow_ups").select("*").eq("done", False).execute().data
    return [{"id": r["id"], "case_id": f"CASE-{r['case_id']}", "chat_id": r["chat_id"],
             "due_at": parse_ts(r["due_at"]), "check": r["check_text"]} for r in rows]


def mark_follow_up_done(follow_up_id):
    if follow_up_id is not None:
        sb.table("follow_ups").update({"done": True}).eq("id", follow_up_id).execute()


# ---------------------------------------------------------------- agent tools
def create_case(reporter_id, species, description, location, urgency, count=1,
                condition_flags=None, photo_ids=None, notes=None):
    row = sb.table("cases").insert({
        "reporter_id": str(reporter_id), "species": species, "description": description, "count": count,
        "location_text": location.get("text"), "lat": location.get("lat"), "lng": location.get("lng"),
        "urgency": urgency, "condition_flags": condition_flags or [], "photo_ids": photo_ids or [],
        "notes": notes}).execute().data[0]
    return {"case_id": f"CASE-{row['id']}", "status": "open"}


def create_lost_report(owner_id, species, description, last_seen, pet_name=None,
                       microchipped=None, photo_ids=None):
    row = sb.table("lost_reports").insert({
        "owner_id": str(owner_id), "pet_name": pet_name, "species": species, "description": description,
        "microchipped": microchipped, "last_seen_text": last_seen.get("text"),
        "last_seen_lat": last_seen.get("lat"), "last_seen_lng": last_seen.get("lng"),
        "last_seen_when": last_seen.get("when"), "photo_ids": photo_ids or []}).execute().data[0]
    return {"lost_report_id": f"LOST-{row['id']}"}


def search_lost_pets(species, description, case_id=None, lat=None, lng=None, radius_km=5,
                     lost_within_days=30):
    since = (_now() - timedelta(days=lost_within_days)).isoformat()
    q = sb.table("lost_reports").select("*").eq("status", "open").gte("created_at", since)
    if species != "unknown":
        q = q.eq("species", species)
    hits = []
    for r in q.execute().data:
        d = _dist_km(lat, lng, r["last_seen_lat"], r["last_seen_lng"])
        if d is not None and d > radius_km:
            continue
        s = _score(description, r["description"])
        if s > 0.2:
            hits.append({"lost_report_id": f"LOST-{r['id']}", "pet_name": r["pet_name"],
                         "description": r["description"],
                         "last_seen": {"text": r["last_seen_text"], "when": r["last_seen_when"]},
                         "distance_km": d, "match_score": s})
    return {"candidates": sorted(hits, key=lambda h: -h["match_score"])[:5]}


def search_found_cases(species, description, lost_report_id=None, lat=None, lng=None, radius_km=10):
    q = sb.table("cases").select("*").neq("status", "closed")
    if species != "other":
        q = q.in_("species", [species, "unknown"])
    hits = []
    for r in q.execute().data:
        d = _dist_km(lat, lng, r["lat"], r["lng"])
        if d is not None and d > radius_km:
            continue
        s = _score(description, r["description"])
        if s > 0.2:
            hits.append({"case_id": f"CASE-{r['id']}", "description": r["description"],
                         "location": {"text": r["location_text"]}, "distance_km": d,
                         "reported": r["created_at"], "match_score": s})
    return {"candidates": sorted(hits, key=lambda h: -h["match_score"])[:5]}


def send_alert(case_id, recipient_ids, message, share_exact_location=False):
    if not get_case(case_id):
        return {"error": f"No case {case_id}"}
    log_alert(case_id, recipient_ids, message, len(recipient_ids))
    return {"sent": len(recipient_ids), "delivered": len(recipient_ids), "delivered_to": recipient_ids,
            "note": "Demo: delivery simulated."}


def notify_owner(case_id, lost_report_id, message, verification_required=True):
    if not get_lost(lost_report_id):
        return {"error": f"No lost report {lost_report_id}"}
    return {"notified": True, "verification_required": verification_required,
            "note": "Demo owner: notification simulated."}


def update_case(case_id, status=None, outcome=None, notes=None, assigned_to=None):
    case = get_case(case_id)
    if not case:
        return {"error": f"No case {case_id}"}
    change = {"updated_at": _now().isoformat()}
    if status:
        change["status"] = status
    if outcome:
        change["outcome"] = outcome
    if assigned_to:
        change["assigned_to"] = assigned_to
    if notes:  # keep a running log instead of overwriting
        stamp = _now().strftime("%Y-%m-%d %H:%M UTC")
        change["notes"] = ((case["notes"] + "\n") if case["notes"] else "") + f"[{stamp}] {notes}"
    sb.table("cases").update(change).eq("id", _num(case_id)).execute()
    return {"case_id": case_id, "updated": [k for k in change if k != "updated_at"]}


def schedule_follow_up(case_id, after_minutes, check):
    add_follow_up(case_id, None, after_minutes * 60, check)
    return {"scheduled": True, "after_minutes": after_minutes}


def escalate_to_human(reason, priority, case_id=None):
    row = sb.table("escalations").insert({
        "case_id": _num(case_id) if case_id else None, "reason": reason, "priority": priority}).execute().data[0]
    return {"escalated": True, "ticket": f"ESC-{row['id']}"}


TOOL_FUNCS = {f.__name__: f for f in [
    create_case, create_lost_report, search_lost_pets, search_found_cases, send_alert,
    notify_owner, update_case, schedule_follow_up, escalate_to_human]}
# find_nearby_help still uses the demo vets/volunteers in agent.py until real partners are added.


# Check the connection as soon as the bot starts.
check_connection()
