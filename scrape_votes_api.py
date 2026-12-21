"""
Cincinnati City Council — Vote Scraper (API-based)
====================================================
Pulls roll-call votes from the public Legistar API (no AI, no PDFs, no cost)
and keeps ONE vote record per file number in votes_api.json.

Which vote is kept for an item
------------------------------
1. The latest non-procedural roll call at a full Council meeting
   (body "Cincinnati City Council").
2. If the item never had a Council roll call, the latest non-procedural roll
   call in a committee (an item that failed, was held or was filed in
   committee, or was recommended and never voted on by Council).

A Council vote always outranks a committee vote, whatever the dates. Among
votes of the same level the later meeting wins.

Procedural roll calls are never kept: referrals, emergency clauses,
suspensions of the three readings, reconsideration and tabling. Committee
recommendations ("Recommend Passage") and adoptions as amended are not
procedural. A roll call with no Yes or No vote recorded is not kept.

Each record carries "level" ("council" or "committee") and "body" (the
Legistar body name) so pages can tell the two apart.

History: 2026-09-21 the scraper was changed to read committee meetings; it then
replaced Council votes with committee votes for items whose Council meeting had
already been read. 2026-10-08 it went back to Council meetings only, which left
those records in place and stopped picking up items voted only in committee.
This version (2026-11-29) reads both and applies the rule above.

REQUIREMENTS: pip install requests
OUTPUT: votes_api.json

USAGE:
    python3 scrape_votes_api.py            # incremental (daily workflow)
    python3 scrape_votes_api.py --rebuild  # ignore the existing file, read every meeting from 2020
"""

import datetime
import json
import os
import sys
import time

import requests

OUTPUT_FILE = "votes_api.json"
API_BASE = os.environ.get("LEGISTAR_API_BASE", "https://webapi.legistar.com/v1/cincinnatioh").rstrip("/")
# Granicus requires this User-Agent on Legistar Web API requests (Juan Rojas,
# Granicus support, 2026-12-21). Requests without it get 403 Forbidden.
API_HEADERS = {"User-Agent": "GovMeetingsLegistarAPI"}
START_DATE = "2020-01-01"
COUNCIL_BODY = "Cincinnati City Council"

# Meetings newer than this many days are re-read on every run, even if they
# were processed before. Votes and minutes are often posted days after the
# meeting; without this, a meeting read before its votes were posted stayed
# empty permanently. A meeting is marked as read only once it has taken place
# and Legistar lists its items, so a meeting whose agenda is posted late is
# still read when it appears.
RECHECK_DAYS = 45

# Substrings (lower case) of action names that mark a procedural roll call.
PROCEDURAL = (
    "refer", "emergency clause", "suspension", "reconsider",
    "lay on the table", "motion to table", "first reading", "second reading", "third reading",
)

# Substrings of action names that dispose of an item. Within one meeting, a roll
# call with one of these is preferred over another non-procedural roll call on
# the same item (for example "Passed" over "Immediate Consideration").
DISPOSITIVE = (
    "pass", "adopt", "confirm", "fail", "postpone", "recommend", "held", "hold",
    "file", "approve", "denied", "tabled",
)

# The Mayor is not a member of Council. Legistar lists Mayor John Cranley in some
# 2020-2021 roll calls; mayors are left out of every vote list on the site.
MAYOR_SURNAMES = {"Cranley", "Pureval"}
VOTE_LIST_KEYS = ("yes", "no", "abstain", "absent", "excused")
LEVEL_RANK = {"committee": 1, "council": 2}


def is_mayor(name):
    return bool(name) and name.split()[-1] in MAYOR_SURNAMES


def drop_mayors(rec):
    """Remove mayors from a vote record in place. Returns the number removed."""
    removed = 0
    for k in VOTE_LIST_KEYS:
        full = rec.get(f"{k}_full") or []
        short = rec.get(f"{k}_votes") or []
        removed += sum(1 for n in full if is_mayor(n))
        rec[f"{k}_full"] = [n for n in full if not is_mayor(n)]
        rec[f"{k}_votes"] = [n for n in short if n not in MAYOR_SURNAMES]
    if removed:
        rec["total_votes"] = max(0, int(rec.get("total_votes") or 0) - removed)
        rec["vote_values"] = sorted({v for v, k in (("Yes", "yes"), ("No", "no"), ("Abstain", "abstain"),
                                                    ("Absent", "absent"), ("Excused", "excused"))
                                     if rec.get(f"{k}_full")})
    return removed


def is_procedural(action_name):
    a = (action_name or "").lower()
    return any(p in a for p in PROCEDURAL)


def is_dispositive(action_name):
    a = (action_name or "").lower()
    return any(p in a for p in DISPOSITIVE)


def level_of(body_name):
    return "council" if (body_name or "").strip() == COUNCIL_BODY else "committee"


def outranks(new, old):
    """True when record "new" should replace record "old" for the same file."""
    if old is None:
        return True
    rn = LEVEL_RANK.get(new.get("level"), 0)
    ro = LEVEL_RANK.get(old.get("level") or "council", 0)
    if rn != ro:
        return rn > ro
    return (new.get("meeting_date") or "") >= (old.get("meeting_date") or "")


# ─── Legistar API ─────────────────────────────────────────────────────────────

def api_get(url, tries=3):
    for attempt in range(tries):
        try:
            resp = requests.get(url, headers=API_HEADERS, timeout=30)
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code == 404:
                return []
        except Exception:
            pass
        if attempt < tries - 1:
            time.sleep(5)
    return None


def fetch_events(start_date):
    """Every Council and committee meeting from start_date, oldest first."""
    events, skip = [], 0
    while True:
        url = (f"{API_BASE}/events?$top=1000&$skip={skip}"
               f"&$filter=EventDate+ge+datetime'{start_date}T00:00:00'&$orderby=EventDate+asc")
        resp = requests.get(url, headers=API_HEADERS, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        events.extend(data)
        print(f"  Fetched {len(events)} events...")
        if len(data) < 1000:
            break
        skip += 1000
        time.sleep(0.5)
    return events


def build_record(fn, item, votes, date, body):
    def names(*values):
        return [v["VotePersonName"] for v in votes if v.get("VoteValueName") in values]
    full = {
        "yes": names("Yes"),
        "no": names("No"),
        "abstain": names("Abstain"),
        "absent": names("Absent", "Remote"),
        "excused": names("Excused", "Recused"),
    }
    rec = {
        "file_number": fn,
        # Legistar matter id of the voted item. Used to attach the vote to the
        # right record when two records share a file number.
        "matter_id": str(item.get("EventItemMatterId") or ""),
        "meeting_date": date,
        "level": level_of(body),
        "body": (body or "").strip(),
        "action_used": item.get("EventItemActionName") or "",
    }
    for k in VOTE_LIST_KEYS:
        rec[f"{k}_votes"] = [n.split()[-1] for n in full[k]]
    for k in VOTE_LIST_KEYS:
        rec[f"{k}_full"] = full[k]
    rec["vote_values"] = sorted({v.get("VoteValueName") or "" for v in votes})
    rec["total_votes"] = len(votes)
    drop_mayors(rec)
    return rec


def event_records(event, fetch_items=None, fetch_votes=None):
    """Vote records from one meeting: ({file_number: record}, number of items).
    Returns (None, 0) when the meeting's items could not be read (so the meeting
    is retried next run)."""
    fetch_items = fetch_items or (lambda eid: api_get(f"{API_BASE}/events/{eid}/eventitems"))
    fetch_votes = fetch_votes or (lambda iid: api_get(f"{API_BASE}/eventitems/{iid}/votes"))
    eid = event.get("EventId")
    date = (event.get("EventDate") or "")[:10]
    body = event.get("EventBodyName") or ""
    items = fetch_items(eid)
    if items is None:
        return None, 0
    by_file = {}
    for item in items:
        fn = item.get("EventItemMatterFile")
        action = item.get("EventItemActionName") or ""
        if not fn or not action.strip() or is_procedural(action):
            continue
        by_file.setdefault(fn, []).append(item)

    out = {}
    for fn, cands in by_file.items():
        best = None            # (key, item, votes); key = (dispositive, agenda sequence, item id)
        for item in cands:
            votes = fetch_votes(item.get("EventItemId"))
            if not votes or not any(v.get("VoteValueName") in ("Yes", "No") for v in votes):
                continue
            key = (is_dispositive(item.get("EventItemActionName")),
                   item.get("EventItemAgendaSequence") or 0, item.get("EventItemId") or 0)
            if best is None or key >= best[0]:
                best = (key, item, votes)
        if best:
            out[fn] = build_record(fn, best[1], best[2], date, body)
    return out, len(items)


def merge(all_votes, records):
    """Fold one meeting's records into all_votes by the ranking rule. Returns the count kept."""
    kept = 0
    for fn, rec in records.items():
        if outranks(rec, all_votes.get(fn)):
            all_votes[fn] = rec
            kept += 1
    return kept


def save(all_votes, processed_events):
    # Records keep their order in the file (new ones at the end); the meeting
    # list is sorted so an unchanged run writes an unchanged file.
    data = dict(all_votes)
    data["_processed_events"] = sorted(processed_events, key=lambda x: (len(x), x))
    with open(OUTPUT_FILE, "w") as f:
        json.dump(data, f, indent=2)


def main():
    rebuild = "--rebuild" in sys.argv
    all_votes, processed_events = {}, set()
    start_date = START_DATE
    recheck_from = (datetime.date.today() - datetime.timedelta(days=RECHECK_DAYS)).isoformat()

    if os.path.exists(OUTPUT_FILE) and not rebuild:
        with open(OUTPUT_FILE) as f:
            loaded = json.load(f)
        processed_events = set(str(x) for x in loaded.pop("_processed_events", []))
        all_votes = {k: v for k, v in loaded.items() if not k.startswith("_")}
        n_mayor = sum(drop_mayors(v) for v in all_votes.values())
        if n_mayor:
            print(f"Removed {n_mayor} mayor entries from existing vote records.")
        if all_votes:
            latest = max(v.get("meeting_date", "") for v in all_votes.values())
            start_date = min(latest, recheck_from)
            print(f"Incremental mode: {len(all_votes)} existing records, reading meetings from {start_date}\n")
    else:
        print(f"Reading every meeting from {START_DATE}\n")

    print("Fetching Council and committee meetings...")
    events = fetch_events(start_date)
    print(f"Meetings to consider: {len(events)}")

    today = datetime.date.today().isoformat()
    kept_total = 0
    for i, event in enumerate(events):
        eid = str(event.get("EventId"))
        date = (event.get("EventDate") or "")[:10]
        body = (event.get("EventBodyName") or "").strip()
        if eid in processed_events and date < recheck_from:
            continue
        print(f"  [{i+1}/{len(events)}] {date} {body}...", end="", flush=True)
        records, n_items = event_records(event)
        if records is None:
            print(" items not readable, will retry")
            continue
        kept = merge(all_votes, records)
        kept_total += kept
        if date < today and n_items:
            processed_events.add(eid)
        print(f" {n_items} items, {len(records)} voted, {kept} kept")
        if i % 20 == 0:
            save(all_votes, processed_events)

    save(all_votes, processed_events)
    from collections import Counter
    levels = Counter(v.get("level", "council") for v in all_votes.values())
    print(f"\nDone. {len(all_votes)} vote records ({levels['council']} council, {levels['committee']} committee); "
          f"{kept_total} written this run.")


if __name__ == "__main__":
    main()
