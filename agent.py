"""
Pet Safe Agent: terminal test harness with mock tools.

Setup:
    pip install anthropic
    export ANTHROPIC_API_KEY=sk-ant-...
    python agent.py

Commands while chatting:
    /photo path/to/image.jpg   attach a photo to your next message
                               (or just drag the photo file into the Terminal window)
    /pin 25.0300 55.2400       share a location pin (lat lng)
    /followup CASE-1001        simulate a scheduled follow-up firing
    /log                       show what is stored (demo memory, or recent cases in Supabase)
    /quit                      exit
"""

import base64
import json
import mimetypes
import os
import random
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import anthropic

MODEL = "claude-sonnet-5-5"
HERE = Path(__file__).parent
SYSTEM_PROMPT = (HERE / "system_prompt.md").read_text(encoding="utf-8")
TOOLS = json.loads((HERE / "tools.json").read_text(encoding="utf-8"))
REPORTER_ID = "tg_test_user"

# ---------------------------------------------------------------- mock data
DB = {"cases": {}, "lost": {}, "alerts": [], "follow_ups": [], "escalations": []}
_counter = {"case": 1000, "lost": 500}

DB["lost"]["LOST-499"] = {
    "pet_name": "Simba", "species": "cat",
    "description": "Orange tabby male, white chest, green collar, neutered",
    "last_seen": {"text": "Serena, Bella Casa cluster", "when": "2 days ago"},
    "owner_id": "owner_123", "microchipped": True,
}

HELP = [
    {"id": "vet_1", "type": "vet", "name": "Example 24h Vet Clinic (mock)", "distance_km": 3.2, "open_now": True, "emergency": True},
    {"id": "vet_2", "type": "vet", "name": "Example Community Vet (mock)", "distance_km": 1.8, "open_now": False, "emergency": False},
    {"id": "rescue_1", "type": "rescue", "name": "Example Cat Rescue Group (mock)", "distance_km": 6.0, "open_now": True, "emergency": True},
    {"id": "vol_1", "type": "volunteer", "name": "Volunteer Sara (mock)", "distance_km": 0.9, "open_now": True, "emergency": False},
    {"id": "vol_2", "type": "volunteer", "name": "Volunteer Omar (mock)", "distance_km": 2.4, "open_now": True, "emergency": False},
]


def _words(text):
    return {w.strip(".,").lower() for w in (text or "").split() if len(w) > 2}


def _score(a, b):
    wa, wb = _words(a), _words(b)
    return round(len(wa & wb) / max(len(wa | wb), 1) * 2.5, 2) if wa and wb else 0.0


# ---------------------------------------------------------------- mock tools
def create_case(**kw):
    _counter["case"] += 1
    cid = f"CASE-{_counter['case']}"
    DB["cases"][cid] = {**kw, "status": "open", "created": datetime.now().isoformat(timespec="minutes")}
    return {"case_id": cid, "status": "open"}


def create_lost_report(**kw):
    _counter["lost"] += 1
    lid = f"LOST-{_counter['lost']}"
    DB["lost"][lid] = kw
    return {"lost_report_id": lid}


def search_lost_pets(species, description, **kw):
    hits = [
        {"lost_report_id": lid, "pet_name": r.get("pet_name"), "description": r["description"],
         "last_seen": r["last_seen"], "match_score": min(_score(description, r["description"]), 0.95)}
        for lid, r in DB["lost"].items() if r["species"] == species or species == "unknown"
    ]
    hits = [h for h in hits if h["match_score"] > 0.2]
    return {"candidates": sorted(hits, key=lambda h: -h["match_score"])}


def search_found_cases(species, description, **kw):
    hits = [
        {"case_id": cid, "description": c["description"], "location": c["location"],
         "match_score": min(_score(description, c["description"]), 0.95)}
        for cid, c in DB["cases"].items() if c["species"] in (species, "unknown")
    ]
    return {"candidates": [h for h in hits if h["match_score"] > 0.2]}


def find_nearby_help(help_type, emergency=False, radius_km=5, **kw):
    res = [h for h in HELP if help_type in ("any", h["type"]) and h["distance_km"] <= radius_km]
    if emergency:
        res = [h for h in res if h["open_now"] and h["emergency"]]
    return {"results": sorted(res, key=lambda h: h["distance_km"])}


def send_alert(case_id, recipient_ids, message, **kw):
    reached = [r for r in recipient_ids if random.random() > 0.1]
    DB["alerts"].append({"case_id": case_id, "to": recipient_ids, "message": message})
    return {"sent": len(recipient_ids), "delivered": len(reached), "delivered_to": reached}


def notify_owner(case_id, lost_report_id, message, verification_required=True):
    if lost_report_id not in DB["lost"]:
        return {"error": f"No lost report {lost_report_id}"}
    return {"notified": True, "verification_required": verification_required,
            "note": "Owner will be asked to verify before location is shared."}


def update_case(case_id, **kw):
    if case_id not in DB["cases"]:
        return {"error": f"No case {case_id}"}
    DB["cases"][case_id].update({k: v for k, v in kw.items() if v is not None})
    return {"case_id": case_id, "updated": list(kw)}


def schedule_follow_up(case_id, after_minutes, check):
    add_follow_up(case_id, None, after_minutes * 60, check)
    return {"scheduled": True, "hint": f"Simulate it with: /followup {case_id}"}


def escalate_to_human(reason, priority, case_id=None):
    DB["escalations"].append({"case_id": case_id, "reason": reason, "priority": priority})
    return {"escalated": True, "ticket": f"ESC-{len(DB['escalations'])}"}


TOOL_FUNCS = {f.__name__: f for f in [
    create_case, create_lost_report, search_lost_pets, search_found_cases, find_nearby_help,
    send_alert, notify_owner, update_case, schedule_follow_up, escalate_to_human]}


# ---------------------------------------------------------------- storage helpers (demo memory)
def get_case(case_id):
    c = DB["cases"].get(case_id)
    return {**c, "case_id": case_id} if c else None


def get_lost(lost_report_id):
    r = DB["lost"].get(lost_report_id)
    return {**r, "lost_report_id": lost_report_id} if r else None


def list_cases(limit=30):
    return [{**c, "case_id": cid} for cid, c in reversed(list(DB["cases"].items()))][:limit]


def log_alert(case_id, recipients, message, delivered):
    DB["alerts"].append({"case_id": case_id, "to": list(recipients), "message": message, "delivered": delivered})


def count_follow_ups(case_id):
    return sum(1 for f in DB["follow_ups"] if f["case_id"] == case_id)


def add_follow_up(case_id, chat_id, delay_seconds, check):
    fid = len(DB["follow_ups"]) + 1
    DB["follow_ups"].append({"id": fid, "case_id": case_id, "chat_id": chat_id,
                             "after_seconds": delay_seconds, "check": check, "done": False})
    return fid


def pending_follow_ups():
    return []  # demo memory is empty after a restart


def mark_follow_up_done(follow_up_id):
    for f in DB["follow_ups"]:
        if f.get("id") == follow_up_id:
            f["done"] = True


# ---------------------------------------------------------------- switch to Supabase when configured
STORAGE = "demo memory (wiped on restart)"
if os.environ.get("SUPABASE_URL") and os.environ.get("SUPABASE_KEY"):
    import db
    TOOL_FUNCS.update(db.TOOL_FUNCS)
    get_case, get_lost, list_cases, log_alert = db.get_case, db.get_lost, db.list_cases, db.log_alert
    count_follow_ups, add_follow_up = db.count_follow_ups, db.add_follow_up
    pending_follow_ups, mark_follow_up_done = db.pending_follow_ups, db.mark_follow_up_done
    STORAGE = "Supabase database"


def run_tool(name, args):
    try:
        return TOOL_FUNCS[name](**args)
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


# ---------------------------------------------------------------- agent loop
def agent_turn(client, messages):
    while True:
        resp = client.messages.create(
            model=MODEL, max_tokens=1024, system=SYSTEM_PROMPT, tools=TOOLS, messages=messages)
        messages.append({"role": "assistant", "content": resp.content})
        for block in resp.content:
            if block.type == "text" and block.text.strip():
                print(f"\nAgent: {block.text.strip()}")
        if resp.stop_reason != "tool_use":
            return
        results = []
        for block in resp.content:
            if block.type == "tool_use":
                out = run_tool(block.name, block.input)
                print(f"   [tool] {block.name}({json.dumps(block.input, ensure_ascii=False)[:160]})")
                print(f"          -> {json.dumps(out, ensure_ascii=False)[:160]}")
                results.append({"type": "tool_result", "tool_use_id": block.id,
                                "content": json.dumps(out, ensure_ascii=False)})
        messages.append({"role": "user", "content": results})


SUPPORTED = {"image/jpeg", "image/png", "image/gif", "image/webp"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif"}


def clean_path(raw):
    """Handle paths typed, quoted, or dragged into Terminal (which escapes spaces)."""
    s = raw.strip().strip('"').strip("'")
    s = re.sub(r"\\(.)", r"\1", s)  # Terminal drag escapes spaces, #, (, ) etc.
    p = Path(s).expanduser()
    if not p.is_absolute():
        p = (Path.cwd() / p) if (Path.cwd() / p).exists() else (HERE / p)
    return p


def looks_like_image_path(text):
    """True for anything that looks like a photo file name, even if it can't be found,
    so a wrong path gives a clear error instead of being sent to the agent as text."""
    return clean_path(text).suffix.lower() in IMAGE_EXT


def image_block(raw):
    p = clean_path(raw)
    if not p.is_file():
        raise OSError(f"No file at {p}. Put the photo in {HERE} or drag it into this window.")
    media = mimetypes.guess_type(p.name)[0] or ""
    if p.suffix.lower() in (".heic", ".heif"):
        # iPhone photos: convert with macOS's built-in 'sips' tool
        out = HERE / (p.stem + "_converted.jpg")
        subprocess.run(["sips", "-s", "format", "jpeg", str(p), "--out", str(out)],
                       check=True, capture_output=True)
        p, media = out, "image/jpeg"
    if media not in SUPPORTED:
        raise OSError(f"{p.name} is not a JPG, PNG, GIF or WEBP image.")
    if p.stat().st_size > 5 * 1024 * 1024:
        raise OSError(f"{p.name} is over 5 MB. Use a smaller photo or a screenshot of it.")
    data = base64.standard_b64encode(p.read_bytes()).decode()
    return {"type": "image", "source": {"type": "base64", "media_type": media, "data": data}}


def main():
    client = anthropic.Anthropic()
    messages, pending = [], []
    print("Pet Safe Agent test console (v4). Type a message as a finder or owner. /quit to exit.")
    print(f"Storage: {STORAGE}")
    print(f"Running from: {HERE}")
    while True:
        try:
            text = input("\nYou: ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not text:
            continue
        if text == "/quit":
            break
        if text == "/log":
            data = DB if STORAGE.startswith("demo") else {"cases": list_cases()}
            print(json.dumps(data, indent=2, ensure_ascii=False, default=str))
            continue
        if text.lower().startswith("/photo") or looks_like_image_path(text):
            raw = text[6:] if text.lower().startswith("/photo") else text
            if not raw.strip():
                print("   Usage: /photo cat.jpg   (or drag the photo file into this window)")
                continue
            try:
                pending.append(image_block(raw))
                print(f"   Photo attached ({len(pending)}). Now type your message and press Enter.")
            except (OSError, subprocess.CalledProcessError) as e:
                print(f"   Could not attach photo: {e}")
            continue
        if text.startswith("/pin "):
            lat, lng = text[5:].split()[:2]
            text = f"[Location pin shared: lat {lat}, lng {lng}]"
        if text.startswith("/followup "):
            cid = text[10:].strip()
            text = f"[FOLLOW-UP] Scheduled check for {cid}. Case data: {json.dumps(get_case(cid), ensure_ascii=False, default=str)}"
        content = pending + [{"type": "text", "text": f"(reporter_id: {REPORTER_ID}) {text}"}]
        pending = []
        messages.append({"role": "user", "content": content})
        try:
            agent_turn(client, messages)
        except anthropic.APIError as e:
            print(f"   API error: {e}")
            messages.pop()


if __name__ == "__main__":
    sys.exit(main())
