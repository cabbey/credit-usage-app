#!/usr/bin/env python3
"""Generate an HTML credit-usage report for a single calendar month.

Reads the local KiroCrew token ledger (~/.kiro/crew/usage/tokens/*.jsonl) and
writes a self-contained HTML file for the requested month: three stacked daily
bar charts -- by agent, by surface, and by model -- each on a continuous
calendar x-axis (so zero-spend days show as gaps) with a cumulative-total line
overlaid, followed by a per-session table.

The session table has one row per conversation (start date, end date, number of
active days, total credits, % of the month) plus a single horizontal bar whose
colored sections show that session's spend split by agent, using the same colors
as the by-agent chart.

Session titles are resolved by mapping each ledger record's `slot`
(e.g. "chat-15-1788196250") to the title stored in the header line of the
matching session file (~/.kiro/crew/sessions/dashboard_<slot>.jsonl).

Subagent spend (slot "subagent:<id>") is chained back to the session that
spawned it -- found by scanning session transcripts for references to that
subagent id, disambiguated by matching the subagent's ledger activity window to
the candidate session's window -- and folded into that parent session's row and
agent bar. Subagents with no recoverable parent, plus background consolidation,
taskrunner and cron work, get their own labeled rows.

Only `credits` are tracked; USD cost is intentionally ignored.

The report is user-agnostic: ledger and session paths resolve via $HOME
(os.path.expanduser), and the set of agents broken out individually in the
by-agent chart and the session table is NOT hardcoded. By default the script
discovers the top agents by spend across the whole ledger; pass --agents to
force a specific set. Any agent outside the chosen set folds into "other"
(which only appears when such an agent is actually present).

Usage:
    python3 credit_usage_report.py 2026-09
    python3 credit_usage_report.py 2026-09 -o /path/to/report.html
    python3 credit_usage_report.py                       # current month, auto top agents
    python3 credit_usage_report.py 2026-09 --top 6       # auto-pick top 6 agents
    python3 credit_usage_report.py 2026-09 --agents kirocrew kirocrew-lite ...  # explicit set

The chart colors use CSS custom properties when the file is opened inside the
KiroCrew dashboard's themed iframe, and fall back to a built-in palette when the
HTML is opened standalone in a browser.
"""

import argparse
import calendar
import datetime
import glob
import json
import os
import re
import sys
import tempfile
from collections import defaultdict

LEDGER_DIR = os.path.expanduser("~/.kiro/crew/usage/tokens/")
SESSIONS_DIR = os.path.expanduser("~/.kiro/crew/sessions/")

# Session-table row labels for spend that is not a titled dashboard chat.
UNTITLED_SUBAGENT = "(subagents, unlinked)"
UNTITLED_BG = "(background consolidation)"
UNTITLED_TASKRUNNER = "(taskrunner)"
UNTITLED_CRON = "(cron)"
UNTITLED_OTHER = "(untitled chat)"

# The set of agents broken out individually ("other" folds the rest) is chosen
# at runtime -- either discovered as the top-N by spend, or supplied via --agents.
# AGENT_ORDER/AGENT_COLORS are populated by set_agent_set() before aggregation.
AGENT_ORDER = []          # chosen agents, in order, with "other" last
AGENT_COLORS = {}         # agent -> hex color, assigned from PALETTE by position
DEFAULT_TOP_N = 8         # how many agents to break out when auto-discovering

SURFACE_ORDER = ["dashboard", "subagent", "bg:consolidation", "taskrunner", "cron", "other"]

# Solarized accent hues. Not tied to any specific agent name -- colors are
# assigned to whichever agents are chosen (by position), so a given agent is the
# SAME color in the by-agent chart and the per-session table bar. The last color
# is reserved for the "other" bucket.
PALETTE = [
    "#268bd2",  # blue
    "#cb4b16",  # orange
    "#859900",  # green
    "#b58900",  # yellow
    "#6c71c4",  # violet
    "#2aa198",  # cyan
    "#d33682",  # magenta
    "#dc322f",  # red
    "#2075c7",  # bright blue
    "#93a1a1",  # base1 (light grey)
]
OTHER_COLOR = "#586e75"  # base01 grey -- always the "other" bucket


# Optional per-file cache of agent totals (the app points it into its data dir). Closed day
# files are summed once; only files whose (mtime, size) changed are re-read.
AGENT_TOTALS_CACHE = os.environ.get("CREDIT_USAGE_AGENT_TOTALS_CACHE") or None


def _atomic_json_write(path, obj):
    """Write JSON to `path` through a temp file in the same dir (atomic replace). Best effort."""
    tmp = None
    try:
        d = os.path.dirname(path)
        os.makedirs(d, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        tmp = None
    except OSError:
        pass
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _json_read(path):
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def _file_agent_totals(path):
    totals = defaultdict(float)
    try:
        fh = open(path, errors="ignore")
    except OSError:
        return {}
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            agent = (rec.get("agent") or "").strip()
            if agent:
                totals[agent] += float(rec.get("credits") or 0)
    return dict(totals)


def discover_top_agents(top_n=DEFAULT_TOP_N):
    """Return the top-N agent names by total credits across the whole ledger.

    Records with no agent field are ignored for selection (they fold into
    "other" at aggregation time). Returns a list of agent names, highest spend
    first, length <= top_n. Files are read in name order so ties break the same
    way on every run. With AGENT_TOTALS_CACHE set, unchanged files come from the cache.
    """
    cache = (_json_read(AGENT_TOTALS_CACHE) or {}) if AGENT_TOTALS_CACHE else {}
    files = cache.get("files") if isinstance(cache.get("files"), dict) else {}
    fresh, changed = {}, False
    totals = defaultdict(float)
    for path in sorted(glob.glob(os.path.join(LEDGER_DIR, "*.jsonl"))):
        name = os.path.basename(path)
        try:
            st = os.stat(path)
        except OSError:
            continue
        sig = [st.st_mtime_ns, st.st_size]
        ent = files.get(name)
        if ent and ent.get("sig") == sig:
            per = ent["agents"]
        else:
            per, changed = _file_agent_totals(path), True
        fresh[name] = {"sig": sig, "agents": per}
        for a, c in per.items():
            totals[a] += c
    if AGENT_TOTALS_CACHE and (changed or set(fresh) != set(files)):
        _atomic_json_write(AGENT_TOTALS_CACHE, {"version": 1, "files": fresh})
    ranked = sorted(totals, key=lambda a: -totals[a])
    return ranked[:top_n]


def set_agent_set(agents):
    """Fix the broken-out agent list and assign each a stable color.

    `agents` is the ordered list of agents to show individually; "other" is
    appended automatically and always gets OTHER_COLOR. Colors come from PALETTE
    by position so the chart and table agree.
    """
    global AGENT_ORDER, AGENT_COLORS
    # De-dup while preserving order, drop any accidental "other".
    seen, ordered = set(), []
    for a in agents:
        a = (a or "").strip()
        if a and a != "other" and a not in seen:
            seen.add(a)
            ordered.append(a)
    AGENT_ORDER = ordered + ["other"]
    AGENT_COLORS = {a: PALETTE[i % len(PALETTE)] for i, a in enumerate(ordered)}
    AGENT_COLORS["other"] = OTHER_COLOR


def agent_color(agent):
    """Color for an agent bucket, matching the by-agent chart."""
    return AGENT_COLORS.get(agent, OTHER_COLOR)


def agent_bucket(agent):
    agent = agent or "other"
    return agent if agent in AGENT_ORDER else "other"


def surface_bucket(surface, agent):
    s = (surface or "").lower()
    a = (agent or "").lower()
    if a == "kirocrew-lite":
        return "bg:consolidation"
    if s == "dashboard":
        return "dashboard"
    if s == "subagent":
        return "subagent"
    if s.startswith("bg"):
        return "bg:consolidation"
    if "task" in s:
        return "taskrunner"
    if "cron" in s:
        return "cron"
    return s or "other"


def model_bucket(model):
    """Normalize the model field. Empty/unknown -> '(auto/unspecified)'.

    Most ledger records carry no explicit model (server-side dynamic
    selection); those plus 'auto' collapse into one bucket so the named
    models (claude-opus-5, etc.) stand out.
    """
    m = (model or "").strip()
    if not m or m.lower() == "auto":
        return "(auto/unspecified)"
    return m


_HEADERS = None


def load_headers():
    """Map a session slot -> its header (first JSON line), cached.

    Covers dashboard chats (slot "chat-N-TS", "research-ID", "member-...",
    i.e. dashboard_<slot>.jsonl) and Slack threads (slot "slack_<ts>",
    slack_<ts>.jsonl) -- the two file families whose ledger slot equals the
    file stem. Each header gets a private "_path" so bodies can be read later.
    """
    global _HEADERS
    if _HEADERS is not None:
        return _HEADERS
    out = {}
    if os.path.isdir(SESSIONS_DIR):
        for pat, strip in (("dashboard_*.jsonl", len("dashboard_")), ("slack_*.jsonl", 0)):
            for path in glob.glob(os.path.join(SESSIONS_DIR, pat)):
                slot = os.path.basename(path)[:-6][strip:]
                try:
                    with open(path) as fh:
                        header = json.loads(fh.readline())
                except (OSError, json.JSONDecodeError):
                    continue
                if isinstance(header, dict):
                    header["_path"] = path
                    out[slot] = header
    _HEADERS = out
    return out


def load_session_titles():
    """Map a ledger `slot` to its session title (from the header's `title`)."""
    return {s: (h.get("title") or "").strip() for s, h in load_headers().items()
            if (h.get("title") or "").strip()}


def load_fork_map():
    """Map a forked chat slot -> the slot it was forked from.

    The dashboard records a fork in the child session's header as
    `forked_from: "dashboard:<parent-slot>"`.
    """
    fork_of = {}
    for slot, header in load_headers().items():
        ff = (header.get("forked_from") or "").strip()
        if ff:
            parent = ff.split(":", 1)[1] if ":" in ff else ff
            if parent and parent != slot:
                fork_of[slot] = parent
    return fork_of


def load_worker_map():
    """Map a worker slot -> the session slot that created it.

    A session dispatched by another session records it in its header as
    `created_by: "<parent-slot>"`. Only values that name a known session count
    (other kinds of creator, if any, are ignored).
    """
    hdrs = load_headers()
    return {slot: cb for slot, h in hdrs.items()
            for cb in [h.get("created_by")]
            if isinstance(cb, str) and cb != slot and cb in hdrs}


WF_RUNS_DIR = os.path.expanduser("~/.kiro/crew/workflows/runs/")
_WF_SLOT = re.compile(r"^(wf-[a-z]+):(wf_\d+)")


def load_workflow_map():
    """Map a workflow run id ("wf_000006") -> (parent chat slot, run name).

    Ledger slots of workflow agents look like "wf-pool:wf_000006:2". The run
    record workflows/runs/<run>.json names the launching session in
    `session_key` ("dashboard:<slot>").
    """
    out = {}
    for path in glob.glob(os.path.join(WF_RUNS_DIR, "wf_*.json")):
        try:
            with open(path) as fh:
                d = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        sk = d.get("session_key") or ""
        slot = sk.split(":", 1)[1] if ":" in sk else sk
        out[d.get("run_id") or os.path.basename(path)[:-5]] = (slot, d.get("name") or "")
    return out


SUBAGENTS_DIR = os.path.expanduser("~/.kiro/crew/subagents/")
SUB_SOURCE = {}   # subagent id8 -> "state" | "transcript" (how its parent was found)
_SUBAGENT_REF = re.compile(r"subagent[s]?[:/]([0-9a-f]{8,16})")

# Persistent, incremental subagent -> parent map. The app points SUBMAP_CACHE at a file in its
# data dir; standalone runs leave it None and scan everything (the original behaviour).
# What is kept, keyed so only new or changed files are read again:
#   transcripts  slot -> [mtime_ns, size, [subagent ids referenced]]   (dashboard_<slot>.jsonl)
#   ledger       day file -> [mtime_ns, size, {"slots": {chat slot: [first ts, last ts]},
#                                              "subs": {subagent id: first ts}}]
#   resolved     id -> {"parent": slot, "src": "state" | "transcript"}   FINAL, never recomputed
#   unresolved   id -> [referencing slots]   re-evaluated only when that list changes (a transcript
#                started to reference the id), when a state file names it, or every
#                SUBMAP_RETRY_RUNS calls in one process (a bounded retry).
SUBMAP_CACHE = os.environ.get("CREDIT_USAGE_SUBMAP_CACHE") or None
SUBMAP_RETRY_RUNS = 20
SUBMAP_VERSION = 1
SUBMAP_LEDGER_SUBS = {}   # day file name -> sorted subagent ids in it (filled by each build; used by the app's fingerprint)
_SUBMAP_RUNS = {"n": 0}


def _fresh_submap():
    return {"version": SUBMAP_VERSION, "transcripts": {}, "ledger": {}, "resolved": {}, "unresolved": {}}


def _scan_ledger_file(path):
    slots, subs = {}, {}
    try:
        fh = open(path)
    except OSError:
        return {"slots": slots, "subs": subs}
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            slot = rec.get("slot") or ""
            ts = rec.get("ts") or ""
            if slot.startswith("chat-"):
                lo, hi = slots.get(slot, (ts, ts))
                slots[slot] = [min(lo, ts), max(hi, ts)]
            elif slot.startswith("subagent:"):
                sid = slot.split(":", 1)[1][:8]
                prev = subs.get(sid)
                subs[sid] = ts if prev is None else min(prev, ts)
    return {"slots": slots, "subs": subs}


def build_subagent_parent_map():
    """Map a subagent id (8-hex prefix) -> the chat slot that spawned it.

    Subagent ledger records (slot "subagent:<id>") carry no parent pointer, and
    the per-subagent state dirs are ephemeral, so the durable signal is the
    spawning session's own transcript: it references the subagent id (as
    "subagent:<id>" or a "subagents/<id>/result.txt" path). When more than one
    session references an id, we pick the session whose own ledger activity
    window brackets the subagent's first ledger timestamp. Returns {id8: slot}.

    The scan is incremental (see SUBMAP_CACHE above). A parent that was found is final.
    The subagent's own state file, when present the first time the id is resolved, beats the
    transcript heuristic, as before.
    """
    st = _json_read(SUBMAP_CACHE) if SUBMAP_CACHE else None
    if not st or st.get("version") != SUBMAP_VERSION:
        st = _fresh_submap()
    dirty = False
    _SUBMAP_RUNS["n"] += 1

    # 1. transcripts: re-read only new or changed files.
    tr, seen = st["transcripts"], set()
    if os.path.isdir(SESSIONS_DIR):
        for path in glob.glob(os.path.join(SESSIONS_DIR, "dashboard_*.jsonl")):
            slot = os.path.basename(path)[:-6][len("dashboard_"):]
            try:
                s = os.stat(path)
            except OSError:
                continue
            seen.add(slot)
            sig = [s.st_mtime_ns, s.st_size]
            ent = tr.get(slot)
            if ent and ent[:2] == sig:
                continue
            try:
                text = open(path, errors="ignore").read()
            except OSError:
                continue
            tr[slot] = sig + [sorted({m[:8] for m in set(_SUBAGENT_REF.findall(text))})]
            dirty = True
    for slot in [k for k in tr if k not in seen]:
        del tr[slot]
        dirty = True

    # 2. ledger day files: re-scan only new or changed ones.
    led, lseen = st["ledger"], set()
    for path in glob.glob(os.path.join(LEDGER_DIR, "*.jsonl")):
        name = os.path.basename(path)
        try:
            s = os.stat(path)
        except OSError:
            continue
        lseen.add(name)
        sig = [s.st_mtime_ns, s.st_size]
        ent = led.get(name)
        if ent and ent[:2] == sig:
            continue
        led[name] = sig + [_scan_ledger_file(path)]
        dirty = True
    for name in [k for k in led if k not in lseen]:
        del led[name]
        dirty = True
    slot_window, sub_first = {}, {}
    SUBMAP_LEDGER_SUBS.clear()
    for name, ent in led.items():
        SUBMAP_LEDGER_SUBS[name] = sorted(ent[2]["subs"])
        for slot, (lo, hi) in ent[2]["slots"].items():
            a, b = slot_window.get(slot, (lo, hi))
            slot_window[slot] = (min(a, lo), max(b, hi))
        for sid, ts in ent[2]["subs"].items():
            prev = sub_first.get(sid)
            sub_first[sid] = ts if prev is None else min(prev, ts)

    # 3. the subagent's own state record names its spawning session directly.
    state_parent = {}
    for path in glob.glob(os.path.join(SUBAGENTS_DIR, "*", "*.json")):
        try:
            with open(path) as fh:
                d = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        ps = d.get("parent_session") or ""
        ps = ps.split(":", 1)[1] if ps.startswith("dashboard:") else ps
        sid = (d.get("id") or "")[:8]
        if sid and ps:
            state_parent[sid] = ps

    # 4. resolve ids that are not final yet.
    cands = defaultdict(set)
    for slot, ent in tr.items():
        for sid in ent[2]:
            cands[sid].add(slot)
    resolved, unresolved = st["resolved"], st["unresolved"]
    retry_all = _SUBMAP_RUNS["n"] % SUBMAP_RETRY_RUNS == 1   # first call in this process, then every Nth
    for sid, parent in state_parent.items():
        if sid not in resolved:
            resolved[sid] = {"parent": parent, "src": "state"}
            unresolved.pop(sid, None)
            dirty = True
    for sid in sub_first:
        if sid in resolved:
            continue
        slots = sorted(cands.get(sid, ()))
        if not retry_all and unresolved.get(sid) == slots:
            continue                      # nothing new could resolve it
        if not slots:
            if unresolved.get(sid) != slots:
                unresolved[sid] = slots
                dirty = True
            continue
        if len(slots) == 1:
            parent = slots[0]
        else:
            first = sub_first[sid]
            # Prefer a candidate whose window brackets the subagent's first spend;
            # otherwise the candidate with the closest window.
            bracketing = [s for s in slots if s in slot_window and slot_window[s][0] <= first <= slot_window[s][1]]
            pool = bracketing or [s for s in slots if s in slot_window] or list(slots)

            def _dist(s):
                if s not in slot_window:
                    return float("inf")
                lo, hi = slot_window[s]
                if lo <= first <= hi:
                    return 0
                return min(abs(_ts_sec(first) - _ts_sec(lo)), abs(_ts_sec(first) - _ts_sec(hi)))

            parent = min(pool, key=_dist)
        resolved[sid] = {"parent": parent, "src": "transcript"}
        unresolved.pop(sid, None)
        dirty = True
    for sid in [k for k in unresolved if k in resolved]:
        del unresolved[sid]
        dirty = True
    if dirty and SUBMAP_CACHE:
        _atomic_json_write(SUBMAP_CACHE, st)
    SUB_SOURCE.clear()
    SUB_SOURCE.update({sid: e["src"] for sid, e in resolved.items()})
    return {sid: e["parent"] for sid, e in resolved.items()}


def _ts_sec(ts):
    """Best-effort ISO timestamp -> epoch seconds for window-distance math."""
    try:
        return datetime.datetime.fromisoformat(ts).timestamp()
    except (ValueError, TypeError):
        return 0.0


def _ordinal(n):
    """Day-of-month as an ordinal: 1 -> '1st', 2 -> '2nd', 11 -> '11th', ..."""
    if 10 <= (n % 100) <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _active_str(days):
    """'1st \u2013 3rd (3 days)' style span for a set of YYYY-MM-DD dates."""
    days = sorted(days)
    n = len(days)
    if not days:
        return ""
    d0, d1 = int(days[0][8:10]), int(days[-1][8:10])
    span = _ordinal(d0) if d0 == d1 else f"{_ordinal(d0)} \u2013 {_ordinal(d1)}"
    return f"{span} ({n} day{'s' if n != 1 else ''})"


CONDUCTOR_EMOJI = "\U0001D11E\U0001D122"  # G clef + F clef (text glyphs): one conductor leading many workers
CONDUCTOR_LABEL = "Conductor"


def parse_month(arg):
    """Accept YYYY-MM (or YYYY/MM) and return (year, month)."""
    if arg is None:
        today = today_local()
        return today.year, today.month
    arg = arg.strip().replace("/", "-")
    try:
        parts = arg.split("-")
        year, month = int(parts[0]), int(parts[1])
        if not (1 <= month <= 12):
            raise ValueError
        return year, month
    except (ValueError, IndexError):
        sys.exit(f"error: could not parse month '{arg}' -- expected YYYY-MM (e.g. 2026-09)")


def session_key(slot, slot2title, sub_parent, wf_map=None):
    """Resolve a ledger slot to the session-table row it belongs to.

    Returns (row_key, label, titled, chat_slot):
      - row_key   stable key the row is accumulated under (a session slot, a
                  workflow-run key, or a non-session bucket label);
      - label     human text shown in the Session column;
      - titled    True for a real session (vs a background/cron bucket);
      - chat_slot the slot this row represents (for nesting), or None.

    A session (dashboard chat, research/member chat, Slack thread) keys on its
    own slot. A subagent chains to its spawning session and folds into that
    session's row. A workflow agent ("wf-pool:wf_N:k") folds into one row per
    workflow run. Background/taskrunner/cron and unlinked subagents each get a
    fixed-label bucket row.
    """
    slot = slot or ""
    m = _WF_SLOT.match(slot)
    if m:
        run = m.group(2)
        name = (wf_map or {}).get(run, ("", ""))[1]
        key = "wf:" + run
        return key, f"Workflow {run}" + (f" \u2014 {name}" if name else ""), True, key
    if slot.startswith("chat-") or slot in load_headers():
        label = slot2title.get(slot) or f"{UNTITLED_OTHER} {slot}"
        return slot, label, True, slot
    if slot.startswith("subagent:"):
        sid = slot.split(":", 1)[1][:8]
        parent = sub_parent.get(sid)
        if parent:
            label = slot2title.get(parent) or f"{UNTITLED_OTHER} {parent}"
            return parent, label, True, parent
        return UNTITLED_SUBAGENT, UNTITLED_SUBAGENT, False, None
    if slot.startswith("taskrunner:"):
        return UNTITLED_TASKRUNNER, UNTITLED_TASKRUNNER, False, None
    if slot.startswith("cron") or "cron" in slot:
        return UNTITLED_CRON, UNTITLED_CRON, False, None
    if slot.startswith("_bg") or slot.startswith("bg"):
        return UNTITLED_BG, UNTITLED_BG, False, None
    return UNTITLED_OTHER, UNTITLED_OTHER, False, None


# ---- who initiated the work -------------------------------------------------
USER_SCHEDULED = "scheduled"   # cron-triggered runs
USER_SYSTEM = "system"         # background consolidation / housekeeping
USER_UNKNOWN = "unknown"       # no durable signal found
USER_TIERS = {}                # session slot -> how its user was determined (for --stats)


def _principal_subject(p, id2subject):
    """Stable person key for a principal dict: provider subject, else id."""
    return id2subject.get(p.get("id")) or p.get("id")


def build_user_resolver(sub_parent, wf_map):
    """Return (user_of_slot, names) for ledger slots.

    Durable signals, strongest first, read from the session header/body:
      1. header.attribution.creator (kind human): provider subject (Slack id);
      2. header.participants entries (human principals);
      3. first user message's `source_user`: a Slack id, or "dashboard" =
         the local operator (the one human who signs in on this machine, i.e.
         the single attribution subject when exactly one exists);
      4. inherited from the creating session (created_by / forked_from /
         workflow launcher / subagent parent), recursively.
    Cron-triggered slots are "scheduled" and housekeeping is "system"
    regardless of who owns the cron. No signal -> "unknown".
    `names` maps a user key to a display label (an email-like name if known).
    """
    hdrs = load_headers()
    id2subject, names_by_key = {}, defaultdict(set)
    for h in hdrs.values():
        c = (h.get("attribution") or {}).get("creator") or {}
        if c.get("kind") == "human" and c.get("subject"):
            id2subject[c.get("id")] = c["subject"]
    for h in hdrs.values():
        c = (h.get("attribution") or {}).get("creator") or {}
        ents = [c] if c.get("kind") == "human" else []
        ents += [e.get("principal") or {} for e in (h.get("participants") or {}).get("entries", [])]
        for p in ents:
            if p.get("kind") == "human":
                names_by_key[_principal_subject(p, id2subject)].add((p.get("display") or {}).get("name") or "")
    subjects = set(id2subject.values())
    operator = next(iter(subjects)) if len(subjects) == 1 else None

    def label(key):
        ns = sorted(n for n in names_by_key.get(key, ()) if n)
        pick = next((n for n in ns if "@" in n), ns[0] if ns else key)
        return pick if pick == key or key.startswith("p_") else f"{pick} ({key})"
    names = {USER_SCHEDULED: "scheduled (cron)", USER_SYSTEM: "system (background)", USER_UNKNOWN: "unknown"}

    fork_of, worker_of = load_fork_map(), load_worker_map()
    memo = {}

    def own(slot):
        h = hdrs.get(slot)
        if not h:
            return None, None
        c = (h.get("attribution") or {}).get("creator") or {}
        if c.get("kind") == "human":
            return _principal_subject(c, id2subject), "attribution"
        for e in (h.get("participants") or {}).get("entries", []):
            p = e.get("principal") or {}
            if p.get("kind") == "human":
                return _principal_subject(p, id2subject), "participants"
        try:
            with open(h["_path"], errors="ignore") as fh:
                fh.readline()
                for line in fh:
                    if '"role": "user"' not in line:
                        continue
                    try:
                        su = json.loads(line).get("source_user")
                    except json.JSONDecodeError:
                        continue
                    if su and su != "None":
                        if su == "dashboard":
                            return (operator, "source_user=dashboard") if operator else (None, None)
                        return su, "source_user"
        except OSError:
            pass
        return None, None

    def of_session(slot, seen=()):
        if slot in memo:
            return memo[slot]
        res = None
        k, tier = own(slot)
        if k:
            res = (k, tier)
        elif slot not in seen:
            par = worker_of.get(slot) or fork_of.get(slot)
            if par:
                pk = of_session(par, seen + (slot,))
                if pk[0] != USER_UNKNOWN:
                    res = (pk[0], "inherited")
        memo[slot] = res or (USER_UNKNOWN, "none")
        return memo[slot]

    def user_of_slot(slot):
        slot = slot or ""
        m = _WF_SLOT.match(slot)
        if slot.startswith("cron"):
            return USER_SCHEDULED
        if slot.startswith(("_bg", "_consolidate", "memory-consolidation")):
            return USER_SYSTEM
        if m:
            parent = wf_map.get(m.group(2), ("", ""))[0]
            return of_session(parent)[0] if parent else USER_UNKNOWN
        if slot.startswith("subagent:"):
            parent = sub_parent.get(slot.split(":", 1)[1][:8])
            return of_session(parent)[0] if parent else USER_UNKNOWN
        if slot in hdrs or slot.startswith("chat-"):
            return of_session(slot)[0]
        return USER_UNKNOWN

    def user_label(k):
        return names.get(k) or label(k)

    user_of_slot.tier = lambda slot: of_session(slot)[1]
    user_of_slot.label = user_label
    return user_of_slot


LEVELS = ("week", "month", "year")
_DAY_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.jsonl$")


# ---- the zone everything is bucketed in: this host's local zone, resolved on every call ---------
def local_zone():
    """The host's local time zone, looked up fresh each call so a zone change takes effect at once.

    Order: $TZ when it names an IANA zone, the /etc/localtime symlink target, /etc/timezone, then
    the system's current UTC offset (datetime.astimezone()), which is a FIXED offset: it has no DST
    rules, so the bars of a DST week would be off by an hour after the change.
    shortcut: a POSIX TZ string such as 'EST5EDT,M3.2.0' is not an IANA key and falls through to the
    next source; upgrade when a host that needs it shows up.
    """
    from zoneinfo import ZoneInfo
    cands = []
    tz = os.environ.get("TZ", "").lstrip(":").strip()
    if tz:
        cands.append(tz)
    try:
        link = os.path.realpath("/etc/localtime")
        if "/zoneinfo/" in link:
            cands.append(link.split("/zoneinfo/", 1)[1])
    except OSError:
        pass
    try:
        with open("/etc/timezone") as fh:
            cands.append(fh.read().strip())
    except OSError:
        pass
    for name in cands:
        try:
            return ZoneInfo(name)
        except (ValueError, OSError, KeyError):   # ZoneInfoNotFoundError is a KeyError
            continue
    return datetime.datetime.now().astimezone().tzinfo


def zone_name(zone=None):
    """Display/cache name of a zone: the IANA key ('Asia/Tokyo'), else its abbreviation ('JST')."""
    zone = zone or local_zone()
    return getattr(zone, "key", None) or datetime.datetime.now(zone).tzname() or "local"


def today_local(zone=None):
    """Today's date on the local wall clock."""
    return datetime.datetime.now(zone or local_zone()).date()


def ts_local(ts, zone):
    """A ledger `ts` as an aware datetime in `zone`, or None when it is not an ISO timestamp.
    The ledger writes aware ISO strings with an offset (2026-12-09T00:42:55.9-08:00); those are converted.
    A naive one is taken to be wall-clock time in `zone`."""
    try:
        dt = datetime.datetime.fromisoformat(ts[:-1] + "+00:00" if ts.endswith("Z") else ts)
    except (ValueError, AttributeError):
        return None
    return dt.astimezone(zone) if dt.tzinfo else dt.replace(tzinfo=zone)


# ---- periods: week (Monday-Sunday) | month | calendar year -------------------------------------
def ledger_days():
    """Sorted 'YYYY-MM-DD' of every day that has a ledger file."""
    try:
        names = os.listdir(LEDGER_DIR)
    except OSError:
        return []
    return sorted(m.group(1) for m in map(_DAY_FILE.match, names) if m)


def week_start(d):
    """The Monday of d's week. Mon-Sun, like the dashboard's schedule grid (see the app report)."""
    return d - datetime.timedelta(days=d.weekday())


def period_start(level, d):
    if level == "week":
        return week_start(d)
    if level == "month":
        return d.replace(day=1)
    return d.replace(month=1, day=1)


def period_end(level, start):
    """Exclusive end date of the period beginning at `start`."""
    if level == "week":
        return start + datetime.timedelta(days=7)
    if level == "month":
        return datetime.date(start.year + (start.month == 12), start.month % 12 + 1, 1)
    return datetime.date(start.year + 1, 1, 1)


def period_id(level, start):
    return {"week": start.isoformat(), "month": start.isoformat()[:7], "year": f"{start.year:04d}"}[level]


def period_bounds(level, today=None, days=None):
    """(earliest, latest) period start dates: the period holding the first ledger day, and the current one."""
    today = today or today_local()
    days = ledger_days() if days is None else days
    latest = period_start(level, today)
    first = datetime.date.fromisoformat(days[0]) if days else today
    return min(period_start(level, first), latest), latest


def parse_period(level, arg, today=None, days=None):
    """Validate a request's (range, start) -> period start date. ValueError (message for a 400)
    when malformed, not a period start, or outside [earliest, latest]."""
    today = today or today_local()
    if level not in LEVELS:
        raise ValueError("range must be week, month or year")
    lo, hi = period_bounds(level, today, days)
    if not arg:
        return hi
    arg = arg.strip()
    try:
        if level == "year":
            if not re.fullmatch(r"\d{4}", arg):
                raise ValueError
            start = datetime.date(int(arg), 1, 1)
        elif level == "month":
            if not re.fullmatch(r"\d{4}-\d{2}(-01)?", arg):
                raise ValueError
            start = datetime.date(int(arg[:4]), int(arg[5:7]), 1)
        else:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", arg):
                raise ValueError
            start = datetime.date.fromisoformat(arg)
            if start.weekday() != 0:
                raise ValueError(f"week start must be a Monday, got {arg}")
    except ValueError as e:
        raise ValueError(str(e) or {"year": "start must be YYYY", "month": "start must be YYYY-MM or YYYY-MM-01",
                                    "week": "start must be YYYY-MM-DD (a Monday)"}[level])
    if not lo <= start <= hi:
        raise ValueError(f"{level} start must be between {period_id(level, lo)} and {period_id(level, hi)}")
    return start


def slot_keys(level, start):
    """(keys, labels) of the chart's x axis. month: one per day, week: one per local hour
    (key 'YYYY-MM-DDTHH'), year: one per month."""
    end = period_end(level, start)
    days = [(start + datetime.timedelta(days=i)).isoformat() for i in range((end - start).days)]
    if level == "month":
        return days, [d[5:] for d in days]
    if level == "week":
        keys = [f"{d}T{h:02d}" for d in days for h in range(24)]
        return keys, [f"{k[5:10]} {k[11:]}" for k in keys]
    keys = [f"{start.year:04d}-{m:02d}" for m in range(1, 13)]
    return keys, keys


# ---- full-fidelity aggregate ---------------------------------------------------------------------
# collect() returns everything the ledger says about [start, end) with NO data-losing step: raw
# agent names (the top-N "other" fold happens when a view is built), every model/surface/user,
# every session row with its raw per-day (and, for a week, per-hour) credits. It is plain JSON,
# so the app can cache it on disk and build any view from it later.
# Zone: every ts is converted into the host's local zone (local_zone()) and bucketed by that wall
# clock: the day by its local date, the week's hour bar by its local 'YYYY-MM-DDTHH'. Day files are
# named by the zone the ledger was WRITTEN in, so the files a period can touch are the ones from the day
# before its start to its (exclusive) end day: no zone is more than a day away.
# DST: when clocks fall back the repeated 01:00 hour has two offsets and lands in one bar (twice as
# tall); spring forward has no 02:00 bar. A week is always 168 keys; those two bars are the exception.
def collect(start, end, hourly=False, zone=None):
    zone = zone or local_zone()
    start_s = start if isinstance(start, str) else start.isoformat()
    end_s = end if isinstance(end, str) else end.isoformat()
    day = {}
    hour = {}
    user_rows = defaultdict(set)
    sessions = {}
    try:
        lo_file = (datetime.date.fromisoformat(start_s) - datetime.timedelta(days=1)).isoformat()
        names = sorted(n for n in os.listdir(LEDGER_DIR)
                       if _DAY_FILE.match(n) and lo_file <= n[:10] <= end_s)
    except OSError:
        names = []
    if not names:   # nothing to read: skip the (costly) session/title loading
        return {"start": start_s, "end": end_s, "hourly": bool(hourly), "day": {}, "hour": {},
                "user_labels": {}, "user_rows": {}, "sessions": {}, "links": {}}

    slot2title = load_session_titles()
    sub_parent = build_subagent_parent_map()
    fork_of = load_fork_map()
    worker_of = load_worker_map()
    wf_map = load_workflow_map()
    user_of_slot = build_user_resolver(sub_parent, wf_map)
    # One parent link per session; a creator link beats a fork link. A workflow
    # run row ("wf:<run>") hangs off the session that launched it.
    links = {c: ["fork", p] for c, p in fork_of.items()}
    links.update({c: ["worker", p] for c, p in worker_of.items()})
    links.update({"wf:" + r: ["workflow", p] for r, (p, _n) in wf_map.items() if p})

    def bump(store, key, ag, sf, md, usr, credits):
        d = store.get(key)
        if d is None:
            d = store[key] = {"agent": {}, "surface": {}, "model": {}, "user": {}}
        for dim, name in (("agent", ag), ("surface", sf), ("model", md), ("user", usr)):
            m = d[dim]
            m[name] = m.get(name, 0.0) + credits

    for fname in names:
        with open(os.path.join(LEDGER_DIR, fname)) as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ts_full = rec.get("ts") or ""
                loc = ts_local(ts_full, zone)
                if loc is None:
                    continue
                ts = loc.date().isoformat()
                if not (start_s <= ts < end_s):
                    continue
                hr = loc.strftime("%Y-%m-%dT%H")
                credits = float(rec.get("credits") or 0)
                ag = rec.get("agent") or "other"
                sf = surface_bucket(rec.get("surface"), rec.get("agent"))
                md = model_bucket(rec.get("model"))
                row_key, label, titled, chat_slot = session_key(rec.get("slot"), slot2title, sub_parent, wf_map)
                usr = user_of_slot(rec.get("slot"))
                bump(day, ts, ag, sf, md, usr, credits)
                if hourly:
                    bump(hour, hr, ag, sf, md, usr, credits)
                user_rows[usr].add(row_key)
                s = sessions.get(row_key)
                if s is None:
                    s = sessions[row_key] = {"label": "", "chat_slot": None, "total": 0.0, "agents": {},
                                             "days": {}, "hours": {}, "start_ts": "", "titled": False}
                s["label"] = label
                s["chat_slot"] = chat_slot
                s["total"] += credits
                s["agents"][ag] = s["agents"].get(ag, 0.0) + credits
                if credits > 0:
                    s["days"][ts] = s["days"].get(ts, 0.0) + credits
                    if hourly:
                        s["hours"][hr] = s["hours"].get(hr, 0.0) + credits
                if ts_full and (not s["start_ts"] or ts_full < s["start_ts"]):
                    s["start_ts"] = ts_full
                s["titled"] = s["titled"] or titled
    users = {u for d in day.values() for u in d["user"]}
    return {"start": start_s, "end": end_s, "hourly": bool(hourly), "day": day, "hour": hour,
            "user_labels": {u: user_of_slot.label(u) for u in users},
            "user_rows": {u: sorted(r) for u, r in user_rows.items()},
            "sessions": sessions, "links": links}


def merge_aggs(aggs):
    """Combine full-fidelity aggregates of adjacent, non-overlapping ranges (oldest first) into the
    aggregate of the whole range. Day values are disjoint so they just join; session rows are merged
    from their raw per-day values (a session active in two months is ONE row, not two)."""
    aggs = list(aggs)
    out = {"start": min(a["start"] for a in aggs), "end": max(a["end"] for a in aggs), "hourly": False,
           "day": {}, "hour": {}, "user_labels": {}, "user_rows": {}, "sessions": {}, "links": {}}
    for a in aggs:
        for ds, d in a["day"].items():
            if ds in out["day"]:
                raise ValueError(f"day {ds} appears in two aggregates")
            out["day"][ds] = d
        out["user_labels"].update(a["user_labels"])
        out["links"].update(a["links"])
        for u, rows in a["user_rows"].items():
            out["user_rows"][u] = sorted(set(out["user_rows"].get(u, ())) | set(rows))
        for k, s in a["sessions"].items():
            t = out["sessions"].get(k)
            if t is None:
                out["sessions"][k] = {"label": s["label"], "chat_slot": s["chat_slot"], "total": s["total"],
                                      "agents": dict(s["agents"]), "days": dict(s["days"]), "hours": {},
                                      "start_ts": s["start_ts"], "titled": s["titled"]}
                continue
            t["label"] = s["label"] or t["label"]
            t["chat_slot"] = s["chat_slot"] or t["chat_slot"]
            t["total"] += s["total"]
            for ag, c in s["agents"].items():
                t["agents"][ag] = t["agents"].get(ag, 0.0) + c
            for ds, c in s["days"].items():
                t["days"][ds] = t["days"].get(ds, 0.0) + c
            if s["start_ts"] and (not t["start_ts"] or s["start_ts"] < t["start_ts"]):
                t["start_ts"] = s["start_ts"]
            t["titled"] = t["titled"] or s["titled"]
    return out


def _legacy_tables(agg, level):
    """Read-time bucketing: the agent set (AGENT_ORDER) folds raw agents into 'other' HERE, not in the
    cache. Returns (slot_keys, day_agent, day_surface, day_model, day_user, sessions) keyed by x-axis slot."""
    keys, _ = slot_keys(level, datetime.date.fromisoformat(agg["start"]))
    src = agg["hour"] if level == "week" else agg["day"]
    cut = {"year": 7}.get(level)       # year: day -> month key
    tabs = {dim: defaultdict(lambda: defaultdict(float)) for dim in ("agent", "surface", "model", "user")}
    for k, d in src.items():
        slot = k[:cut] if cut else k
        for dim, vals in d.items():
            t = tabs[dim][slot]
            for name, c in vals.items():
                t[agent_bucket(name) if dim == "agent" else name] += c
    sessions = {}
    for k, s in agg["sessions"].items():
        ag = defaultdict(float)
        for a, c in s["agents"].items():
            ag[agent_bucket(a)] += c
        sessions[k] = {"label": s["label"], "chat_slot": s["chat_slot"], "total": s["total"], "agents": ag,
                       "days": {d for d, c in s["days"].items() if c > 0}, "start_ts": s["start_ts"],
                       "titled": s["titled"]}
    return keys, tabs["agent"], tabs["surface"], tabs["model"], tabs["user"], sessions


def aggregate(year, month):
    """Aggregate one month's ledger (legacy shape used by the HTML report and --stats).

    Returns (day_agent, day_surface, day_model, day_user, sessions, links, who)
    where the first four are {date: {bucket: credits}} for the daily charts, `sessions`
    is {row_key: {"label", "chat_slot", "total", "agents": {agent: credits},
    "days": set(dates), "start_ts": str, "titled": bool}} for the per-session
    table (subagents already chained to their parent session), `links` is
    {child_slot: (kind, parent_slot)} for nesting (kind: fork | worker |
    workflow), and `who` is {"user_rows", "user_of_slot"} for the by-user chart and --stats.
    """
    start = datetime.date(year, month, 1)
    agg = collect(start, period_end("month", start))
    return agg_to_legacy(agg, "month")


class _Who:
    def __init__(self, labels):
        self.labels = labels

    def label(self, k):
        return self.labels.get(k, k)

    def __call__(self, slot):
        raise NotImplementedError("slot -> user is only available while collecting")


def agg_to_legacy(agg, level):
    _, da, dsf, dm, du, sessions = _legacy_tables(agg, level)
    links = {c: tuple(v) for c, v in agg["links"].items()}
    who = {"user_rows": {u: set(r) for u, r in agg["user_rows"].items()}, "user_of_slot": _Who(agg["user_labels"])}
    return da, dsf, dm, du, sessions, links, who


def _ordered_series(dates, day_bucket, order=None, top_n=None, overflow_label=None):
    """Build {bucket: [per-day values]} ordered either by a fixed `order` list
    or, when order is None, by descending total credits. When top_n is set,
    keep the top N buckets by total and fold the rest into overflow_label."""
    totals = defaultdict(float)
    for ds in dates:
        for b, v in day_bucket.get(ds, {}).items():
            totals[b] += v
    present = [b for b in totals if totals[b] > 0]

    if order is not None:
        buckets = [b for b in order if b in present]
    else:
        buckets = sorted(present, key=lambda b: -totals[b])

    overflow = []
    if top_n is not None and len(buckets) > top_n:
        overflow = buckets[top_n:]
        buckets = buckets[:top_n]

    series = {b: [round(day_bucket.get(ds, {}).get(b, 0), 2) for ds in dates] for b in buckets}
    if overflow and overflow_label:
        series[overflow_label] = [
            round(sum(day_bucket.get(ds, {}).get(b, 0) for b in overflow), 2) for ds in dates
        ]
    return series


def _bucket_totals(dates, day_bucket, keys):
    """Unrounded month total per bucket, for the pies."""
    return {b: sum(day_bucket.get(ds, {}).get(b, 0) for ds in dates) for b in keys}


def build_month_data(year, month, day_agent, day_surface, day_model, day_user, sessions,
                     links=None, user_label=None):
    ndays = calendar.monthrange(year, month)[1]
    first = datetime.date(year, month, 1)
    dates = [(first + datetime.timedelta(days=i)).isoformat() for i in range(ndays)]
    return build_period_data(dates, [d[5:] for d in dates], day_agent, day_surface, day_model, day_user,
                             sessions, links, user_label)


def build_period_data(dates, labels, day_agent, day_surface, day_model, day_user, sessions,
                      links=None, user_label=None, day_totals=None, ndays=None, rollup=False, today=None):
    """Chart series, pies, cumulative line and session rows for one period.

    `dates` are the x-axis slot keys (days, hours or months) that index the day_* tables;
    `labels` their display text. day_totals: the per-DAY credit totals the headline total and
    the active-day count come from (default: the slots themselves, i.e. a month). rollup=True
    gives a flat list of sessions sorted by spend with no nesting (the year view).
    """
    links = links or {}
    user_label = user_label or (lambda k: k)

    agent_series = _ordered_series(dates, day_agent, order=AGENT_ORDER)
    # Fixed surfaces first, then any other surface seen (e.g. slack) so no spend
    # is silently dropped from the chart.
    seen = {b for d in day_surface.values() for b in d}
    surface_series = _ordered_series(dates, day_surface,
                                     order=SURFACE_ORDER + sorted(seen - set(SURFACE_ORDER)))
    model_series = _ordered_series(dates, day_model)  # dynamic, by total credits
    # By user: keyed by display label; the unknown bucket is last and grey.
    labelled = defaultdict(lambda: defaultdict(float))
    for ds, d in day_user.items():
        for k, v in d.items():
            labelled[ds][user_label(k)] += v
    user_series = _ordered_series(dates, labelled)
    unk = user_label(USER_UNKNOWN)
    if unk in user_series:
        user_series[unk] = user_series.pop(unk)
    user_colors = {u: PALETTE[i % len(PALETTE)] for i, u in enumerate(user_series)}
    if unk in user_colors:
        user_colors[unk] = OTHER_COLOR

    # Pie data: month total per bucket, same keys/order as each bar chart.
    pies = {}
    for name, series, src in (("agent", agent_series, day_agent), ("surface", surface_series, day_surface),
                              ("model", model_series, day_model), ("user", user_series, labelled)):
        t = _bucket_totals(dates, src, list(series))
        pies[name] = {b: round(v, 4) for b, v in t.items()}

    daily = [round(sum(day_agent.get(ds, {}).values()), 2) for ds in dates]
    # The line stops at today (null after it) instead of reading as a flat projection.
    # Slot keys are YYYY-MM-DD[THH] or YYYY-MM (year view): compare on the slot's own precision.
    today_ds = (today or today_local()).isoformat()
    cumulative, run = [], 0.0
    for ds, v in zip(dates, daily):
        run += v
        cumulative.append(round(run, 2) if (ds[:7] <= today_ds[:7] if len(ds) == 7 else ds[:10] <= today_ds) else None)

    day_totals = daily if day_totals is None else day_totals
    total = round(sum(day_totals), 2)
    data_total = total
    active_count = sum(1 for v in day_totals if v > 0)
    ndays = len(dates) if ndays is None else ndays

    # Per-session rows. Build each row keyed by its row_key (chat slot or a
    # non-session bucket label), then order them: titled chat sessions sorted by
    # when they STARTED, with any fork grouped directly beneath its parent
    # session (indented); the labeled non-session buckets come last.
    row_by_key = {}
    for key, s in sessions.items():
        if s["total"] <= 0:
            continue
        active = _active_str(s["days"])
        row_by_key[key] = {
            "key": key,
            "chat_slot": s["chat_slot"],
            "label": s["label"] or key,
            "titled": s["titled"],
            "start_ts": s["start_ts"],
            "total": round(s["total"], 2),
            "active": active,
            "days": set(s["days"]),
            "pct": (s["total"] / total * 100) if total else 0,
            # agent breakdown in AGENT_ORDER so colors are stable and consistent
            "agents": [(a, round(s["agents"][a], 2)) for a in AGENT_ORDER if s["agents"].get(a, 0) > 0],
            "depth": 0,
            "is_fork": False,
        }

    if rollup:
        rows = sorted(row_by_key.values(), key=lambda r: (-r["total"], r["key"]))
        return _period_dict(labels, dates, agent_series, surface_series, model_series, user_series,
                            user_colors, pies, rows, cumulative, total, active_count, ndays)

    # Nesting. `links` maps a session slot to (kind, parent slot), kind being
    # fork (forked_from), worker (created_by) or workflow (workflow run launched
    # by the parent). A row nests under its parent only when the parent also has
    # a row this month; otherwise it stays top level. Links are accepted in a
    # stable order and one that would close a cycle is dropped, so any depth is
    # safe and every row is emitted exactly once.
    present_slots = {r["chat_slot"]: k for k, r in row_by_key.items() if r["chat_slot"]}
    parent_key = {}                      # child row key -> parent row key (accepted)
    kids = defaultdict(list)             # parent row key -> [child rows]
    for key in sorted(row_by_key, key=lambda k: (row_by_key[k]["start_ts"], k)):
        r = row_by_key[key]
        link = links.get(r["chat_slot"]) if r["chat_slot"] else None
        if not link or link[1] not in present_slots:
            continue
        pk = present_slots[link[1]]
        anc = pk
        while anc is not None and anc != key:      # walk up; reaching `key` = cycle
            anc = parent_key.get(anc)
        if anc == key:
            continue
        r["link"] = link[0]
        parent_key[key] = pk
        kids[pk].append(r)

    # Conductor effort: a TOP-LEVEL session with directly-dispatched worker rows
    # gets the summary header (unchanged behaviour). Deeper conductors, and
    # forks / workflow runs under any session, are ordinary nested rows.
    def _workers(r):
        return [c for c in kids.get(r["key"], []) if c["link"] == "worker"]

    def _effort(r):
        """Header row summing a conductor and its workers, with a 'Conductor'
        sub-row; the header bar splits spend by task (one segment per worker
        task plus Conductor)."""
        ws = sorted(_workers(r), key=lambda w: (w["start_ts"], -w["total"]))
        members = [r] + ws
        days = set().union(*(m["days"] for m in members))
        total = round(sum(m["total"] for m in members), 2)
        segs = [(CONDUCTOR_LABEL, r["total"], PALETTE[0])]
        for i, w in enumerate(ws):
            w["color"] = PALETTE[(i + 1) % len(PALETTE)]
            segs.append((w["label"], w["total"], w["color"]))
        head = {
            "key": r["key"] + "#effort", "chat_slot": None, "label": r["label"],
            "emoji": CONDUCTOR_EMOJI, "titled": True, "start_ts": r["start_ts"],
            "total": total, "active": _active_str(days), "days": days,
            "pct": (total / data_total * 100) if data_total else 0,
            "agents": [], "segs": segs, "depth": 0, "is_fork": False, "is_head": True,
        }
        sub = dict(r, label=CONDUCTOR_LABEL, is_conductor_sub=True, depth=1, color=PALETTE[0])
        return head, sub, ws

    def _emit(r, depth, out):
        rest = kids.get(r["key"], [])
        if depth == 0 and _workers(r):
            head, sub, ws = _effort(r)
            out.append(head)
            out.append(sub)
            for w in ws:
                w["depth"] = 1
                w["is_worker"] = True
                out.append(w)
                for c in sorted(kids.get(w["key"], []), key=lambda c: (c["start_ts"], -c["total"])):
                    _emit(c, 2, out)
            rest = [c for c in rest if c["link"] != "worker"]
            depth = 0
        else:
            r["depth"] = depth
            out.append(r)
        for child in sorted(rest, key=lambda c: (c["start_ts"], -c["total"])):
            _emit(child, depth + 1, out)

    titled_rows = []
    roots = [r for k, r in row_by_key.items() if r["titled"] and k not in parent_key]
    for r in sorted(roots, key=lambda r: (r["start_ts"], -r["total"])):
        _emit(r, 0, titled_rows)

    # Non-session buckets (background/cron/unlinked subagents) last, by spend.
    other_rows = sorted(
        [r for r in row_by_key.values() if not r["titled"]],
        key=lambda r: -r["total"],
    )

    rows = titled_rows + other_rows

    return _period_dict(labels, dates, agent_series, surface_series, model_series, user_series,
                        user_colors, pies, rows, cumulative, total, active_count, ndays)


def _period_dict(labels, keys, agents, surfaces, models, users, user_colors, pies, rows, cumulative,
                 total, active, ndays):
    return {
        "labels": labels,
        "keys": list(keys),
        "agents": agents,
        "surfaces": surfaces,
        "models": models,
        "users": users,
        "user_colors": user_colors,
        "pies": pies,
        "sessions": rows,
        "cumulative": cumulative,
        "total": total,
        "active": active,
        "ndays": ndays,
    }


def render_session_rows(rows, month_total):
    """Build the HTML <tr> rows for the session table, including the single
    proportional agent bar per session (same colors as the by-agent chart)."""
    import html as _html

    out = []
    for r in rows:
        segs = []
        # Effort header rows carry explicit per-task segments; others split by agent.
        parts = r.get("segs") or [(a, c, agent_color(a)) for a, c in r["agents"]]
        for agent, credits, color in parts:
            pct = (credits / r["total"] * 100) if r["total"] else 0
            tip = f"{agent}: {credits:,.1f} ({pct:.0f}%)"
            segs.append(
                f'<span class="seg" style="width:{pct:.4f}%;background:{color}" title="{_html.escape(tip)}"></span>'
            )
        bar = f'<div class="agentbar">{"".join(segs)}</div>'
        depth = r.get("depth", 0)
        label = r["label"]
        # The dashboard titles a fork "↳ Fork of <parent>"; the indentation now
        # conveys the nesting, so drop a leading arrow to avoid doubling it up.
        if depth:
            label = label.lstrip("\u21b3 ").strip()
        name = _html.escape(label)
        if r.get("emoji"):
            name_cell = f'<span class="effort"><span class="cond" title="conductor">{r["emoji"]}</span> {name}</span>'
        elif r.get("is_conductor_sub") or r.get("is_worker"):
            sw = f'<span class="sw" style="background:{r["color"]}" title="bar color in the effort row"></span>'
            name_cell = f'<span class="fork" style="padding-left:{depth * 0.35:.2f}rem">{sw}{name}</span>'
        elif depth:
            how = {"fork": "forked from", "worker": "dispatched by", "workflow": "workflow run launched by"}
            tip = how.get(r.get("link"), "nested under") + " the session above"
            arrow = f'<span class="forkmark" title="{tip}">&#8627;</span>'
            name_cell = f'<span class="fork" style="padding-left:{depth * 0.35:.2f}rem">{arrow}{name}</span>'
        elif r["titled"]:
            name_cell = name
        else:
            name_cell = f'<span class="nonsession">{name}</span>'
        trcls = ' class="cmember"' if (r.get("is_conductor_sub") or r.get("is_worker")) else ""
        out.append(
            f"<tr{trcls}>"
            f'<td class="name">{name_cell}</td>'
            f'<td class="active">{r["active"]}</td>'
            f'<td class="num">{r["total"]:,.1f}</td>'
            f'<td class="num">{r["pct"]:.1f}%</td>'
            f"<td>{bar}</td>"
            "</tr>"
        )
    return "\n".join(out)


def render_agent_legend():
    """Legend chips mapping each agent to its table/chart color."""
    import html as _html

    chips = []
    for agent in AGENT_ORDER:
        color = agent_color(agent)
        chips.append(
            f'<span class="chip"><span class="sw" style="background:{color}"></span>{_html.escape(agent)}</span>'
        )
    return "".join(chips)


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
<style>
  /* Solarized palette. Default = dark (Solarized Dark); prefers-color-scheme:light
     switches to Solarized Light. Vars are also read by the chart JS below so the
     bars, gridlines and cumulative line follow the same scheme. */
  :root {{
    --bg: #073642;          /* base02 (was base03) -- swapped for card contrast */
    --card: #002b36;        /* base03 (was base02) -- swapped */
    --card-fg: #93a1a1;     /* base1  */
    --text: #839496;        /* base0  */
    --text-strong: #93a1a1; /* base1  */
    --muted: #586e75;       /* base01 */
    --border: #094b5a;      /* lighter than base02 */
    --accent: #268bd2;      /* blue   */
    --sol-yellow: #b58900; --sol-orange: #cb4b16; --sol-red: #dc322f;
    --sol-magenta: #d33682; --sol-violet: #6c71c4; --sol-blue: #268bd2;
    --sol-cyan: #2aa198; --sol-green: #859900;
    --cond-fg: #b58900;     /* yellow on card #002b36 = 4.68:1 */
  }}
  @media (prefers-color-scheme: light) {{
    :root {{
      --bg: #eee8d5;          /* base2 (was base3) -- swapped for card contrast */
      --card: #fdf6e3;        /* base3 (was base2) -- swapped */
      --card-fg: #586e75;     /* base01 */
      --text: #657b83;        /* base00 */
      --text-strong: #586e75; /* base01 */
      --muted: #93a1a1;       /* base1  */
      --border: #ddd6c1;      /* between base2 and base1 */
      --accent: #268bd2;      /* blue   */
      --cond-fg: #cb4b16;     /* Solarized orange on card #fdf6e3 = 4.27:1 (no Solarized accent reaches 4.5:1 there; fine for a large glyph, 3:1) */
    }}
  }}
  html {{ font-size: 140%; }}  /* scale every rem/em-derived size up 140% */
  body {{ background: var(--bg); color: var(--text); margin: 0;
         font-size: 1rem; font-family: var(--font-sans, system-ui, sans-serif); }}
  .wrap {{ margin: 0 auto; padding: 1.125rem 1.25rem; }}
  .card {{ background: var(--card); color: var(--card-fg);
          border: 1px solid var(--border); border-radius: 10px; padding: 1rem 1.125rem; }}
  h1 {{ font-size: 1.5rem; font-weight: 700; margin: 0 0 2px; color: var(--text-strong); }}
  .hrow {{ display: flex; align-items: baseline; justify-content: space-between; gap: 1rem; }}
  .nav {{ white-space: nowrap; flex: 0 0 auto; }}
  .nav a {{ font-size: 1.4rem; text-decoration: none; color: var(--accent);
           padding: 0 0.15em; vertical-align: middle; }}
  .nav a:hover {{ color: var(--text-strong); }}
  .sub {{ font-size: 0.75rem; color: var(--muted); line-height: 1.6; }}
  .sect {{ margin-top: 18px; padding-top: 12px; border-top: 1px solid var(--border); }}
  .sect h2 {{ font-size: 1rem; font-weight: 600; margin: 0; }}
  .lab {{ font-size: 0.6875rem; text-transform: uppercase; letter-spacing: .05em;
         color: var(--muted); margin: 12px 0 4px; }}
  .chartbox {{ height: 420px; }}
  .chartbox.tall {{ height: 520px; }}
  .pies {{ display: flex; flex-wrap: wrap; gap: 1rem; }}
  .pies .pie {{ flex: 1 1 15rem; min-width: 0; }}
  .pies .pie {{ display: flex; flex-direction: column; align-items: center; }}
  .pies .piebox {{ position: relative; width: 260px; height: 260px; flex: none; }}
  .pies .piebox canvas {{ display: block; width: 260px !important; height: 260px !important; }}
  .pielegend {{ width: 100%; margin-top: 0.5rem; }}
  .pielegend .it {{ display: flex; align-items: center; gap: 8px; cursor: pointer; line-height: 1.3; }}
  .pielegend .it.off span.t {{ text-decoration: line-through; opacity: .5; }}
  .pielegend .sw {{ width: 16px; height: 16px; flex: none; border-radius: 2px; }}
  .legend {{ display: flex; flex-wrap: wrap; gap: 0.4rem 0.9rem; margin: 0.3rem 0 0.6rem;
            font-size: 0.6875rem; color: var(--muted); }}
  .legend .chip {{ display: inline-flex; align-items: center; gap: 0.3rem; }}
  .legend .sw {{ width: 0.75rem; height: 0.75rem; border-radius: 2px; display: inline-block; }}
  table.stbl {{ width: 100%; border-collapse: collapse; font-size: 0.75rem; }}
  table.stbl th, table.stbl td {{ padding: 0.3rem 0.5rem; border-bottom: 1px solid var(--border);
                                  text-align: left; vertical-align: middle; }}
  table.stbl th {{ color: var(--muted); font-weight: 600; text-transform: uppercase;
                  letter-spacing: .04em; font-size: 0.625rem; white-space: nowrap; }}
  table.stbl td.num, table.stbl th.num {{ text-align: right; white-space: nowrap;
                                          font-variant-numeric: tabular-nums; }}
  table.stbl td.active, table.stbl th.active {{ text-align: left; white-space: nowrap;
                                               color: var(--muted); font-variant-numeric: tabular-nums; }}
  table.stbl th.active {{ color: var(--muted); }}
  table.stbl td.name {{ max-width: 22rem; overflow: hidden; text-overflow: ellipsis;
                       white-space: nowrap; color: var(--text-strong); }}
  table.stbl td.name .nonsession {{ color: var(--muted); font-style: italic; }}
  table.stbl td.name .fork {{ display: inline-block; color: var(--text); }}
  table.stbl td.name .forkmark {{ color: var(--muted); margin-right: 0.35rem; }}
  table.stbl th:last-child, table.stbl td:last-child {{ width: 40%; min-width: 10rem; }}
  table.stbl tr.cmember td.num {{ font-style: italic; padding-right: 2em; }}
  table.stbl td.name .effort {{ font-weight: 700; }}
  table.stbl td.name .cond {{ color: var(--cond-fg); font-weight: 400; letter-spacing: 0.1em;
    font-family: 'Apple Symbols', 'Noto Music', 'Symbola', 'Segoe UI Symbol', serif; }}
  table.stbl td.name .sw {{ width: 0.6rem; height: 0.6rem; border-radius: 2px; display: inline-block; margin-right: 0.35rem; }}
  .agentbar {{ display: flex; width: 100%; height: 0.9rem; border-radius: 3px;
              overflow: hidden; background: var(--border); }}
  .agentbar .seg {{ height: 100%; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <div class="hrow">
      <h1>{heading}</h1>
      <div class="nav">
        <a href="{prev_file}" title="Previous month ({prev_name})" rel="prev">&#8592;</a>
        <a href="{next_file}" title="Next month ({next_name})" rel="next">&#8594;</a>
      </div>
    </div>
    <div class="sub"><b>Covers credit spend recorded by this gateway only (its local usage ledger). It does not include Kiro credit spend not associated with this gateway, such as the Kiro IDE, kiro-cli outside Crew, or Kiro web UIs.</b><br>Daily credit spend from the local token ledger. Continuous calendar
      x-axis &mdash; <b>gaps are days with zero spend</b>. Bars stack by category (left axis);
      the line is the running cumulative total (right axis).<br>
      <b>{total}</b> credits total &middot; {active} active of {ndays} days. Days are in {tz}.</div>

    <div class="sect"><h2>Month at a glance</h2></div>
    <div class="lab">share of the month's credits; slice colors match the bar charts below</div>
    <div class="pies">
      <div class="pie"><div class="lab">by agent</div><div class="piebox"><canvas id="agentPie" width="260" height="260"></canvas></div><div class="pielegend" id="agentPieLegend"></div></div>
      <div class="pie"><div class="lab">by surface</div><div class="piebox"><canvas id="surfacePie" width="260" height="260"></canvas></div><div class="pielegend" id="surfacePieLegend"></div></div>
      <div class="pie"><div class="lab">by model</div><div class="piebox"><canvas id="modelPie" width="260" height="260"></canvas></div><div class="pielegend" id="modelPieLegend"></div></div>
      <div class="pie"><div class="lab">by user</div><div class="piebox"><canvas id="userPie" width="260" height="260"></canvas></div><div class="pielegend" id="userPieLegend"></div></div>
    </div>

    <div class="sect"><h2>By agent &mdash; who spent it</h2></div>
    <div class="lab">credits per day, stacked by agent</div>
    <div class="chartbox"><canvas id="agentChart"></canvas></div>

    <div class="sect"><h2>By surface &mdash; where it ran</h2></div>
    <div class="lab">credits per day, stacked by surface</div>
    <div class="chartbox"><canvas id="surfaceChart"></canvas></div>

    <div class="sect"><h2>By model</h2></div>
    <div class="lab">credits per day, stacked by model (blank/auto = server-side dynamic selection)</div>
    <div class="chartbox"><canvas id="modelChart"></canvas></div>

    <div class="sect"><h2>By user &mdash; who asked for it</h2></div>
    <div class="lab">credits per day, stacked by initiating user (scheduled = cron, system = background housekeeping,
      unknown = no durable signal; children inherit their creator's user)</div>
    <div class="chartbox"><canvas id="userChart"></canvas></div>

    <div class="sect"><h2>By session &mdash; which conversation</h2></div>
    <div class="lab">one row per conversation; subagents are chained into the session that spawned them.
      The bar shows each session's spend split by agent (same colors as the by-agent chart).</div>
    <div class="legend">{agent_legend}</div>
    <table class="stbl">
      <thead><tr>
        <th class="name">Session</th><th class="active">Active</th>
        <th class="num">Credits</th><th class="num">% mo.</th>
        <th>Spend by agent</th>
      </tr></thead>
      <tbody>
{session_rows}
      </tbody>
    </table>
  </div>
</div>

<script>
const labels = {labels};
const agentData = {agent_data};
const surfaceData = {surface_data};
const modelData = {model_data};
const userData = {user_data};
const userColors = {user_colors};
const pieData = {pie_data};
const cumulative = {cumulative};
// Explicit agent -> color map (matches the Python AGENT_COLORS / session-table
// bars) so the by-agent chart colors agree regardless of which agents were
// chosen. Surface/model charts fall back to the positional palette below.
const agentColors = {agent_colors};

// Positional palette for the surface and model charts (categories with no fixed
// color map). The by-agent chart uses agentColors instead.
const palette = ['#268bd2','#cb4b16','#859900','#b58900','#6c71c4','#2aa198','#d33682','#dc322f','#2075c7','#93a1a1','#586e75'];
const css = getComputedStyle(document.documentElement);
function v(name, fallback) {{ const x = css.getPropertyValue(name); return (x && x.trim()) || fallback; }}
const grid = v('--border', '#094b5a');
const txt  = v('--muted', '#586e75');
const line = v('--text-strong', '#93a1a1');
const accent = v('--accent', '#268bd2');

// Legend font shared by the bar charts and the HTML pie legends.
const LEGEND_FONT = {{ size: 20, weight: 'normal' }};
function colorFor(c, i, colorMap) {{ return (colorMap && colorMap[c]) || palette[i % palette.length]; }}

// Pie of the month's total; categories and colors come from the same
// (ordered) dataObj and colorMap as the matching bar chart.
function pie(id, dataObj, totals, colorMap) {{
  const cats = Object.keys(dataObj);
  const sum = cats.reduce((a, c) => a + (totals[c] || 0), 0);
  const chart = new Chart(document.getElementById(id), {{
    type: 'pie',
    data: {{ labels: cats, datasets: [{{ data: cats.map(c => totals[c] || 0),
      backgroundColor: cats.map((c, i) => colorFor(c, i, colorMap)), borderColor: v('--card', '#002b36'), borderWidth: 2 }}] }},
    options: {{
      responsive: false, maintainAspectRatio: true, animation: false,
      layout: {{ padding: 0 }},
      plugins: {{
        legend: {{ display: false }},
        tooltip: {{ titleFont: {{ size: 14 }}, bodyFont: {{ size: 14 }}, callbacks: {{
          label: (ctx) => ctx.label + ': ' + ctx.parsed.toLocaleString(undefined, {{maximumFractionDigits: 1}})
            + ' credits (' + (sum ? (ctx.parsed / sum * 100).toFixed(1) : '0.0') + '%)' }} }}
      }}
    }}
  }});
  // HTML legend outside the canvas: same font/colour as the bar legends.
  const box = document.getElementById(id + 'Legend');
  cats.forEach((c, i) => {{
    const it = document.createElement('div'); it.className = 'it';
    it.style.font = LEGEND_FONT.weight + ' ' + LEGEND_FONT.size + 'px ' + Chart.defaults.font.family;
    it.style.color = txt;
    it.innerHTML = '<span class="sw" style="background:' + colorFor(c, i, colorMap) + '"></span><span class="t"></span>';
    it.lastChild.textContent = c;
    it.onclick = () => {{ chart.toggleDataVisibility(i); chart.update(); it.classList.toggle('off', !chart.getDataVisibility(i)); }};
    box.appendChild(it);
  }});
}}

function build(id, dataObj, legendSize, colorMap) {{
  const cats = Object.keys(dataObj);
  const bars = cats.map((c, i) => ({{
    type: 'bar', label: c, data: dataObj[c],
    backgroundColor: colorFor(c, i, colorMap),
    borderWidth: 0, stack: 's', yAxisID: 'y', order: 2
  }}));
  const cumds = {{
    type: 'line', label: 'cumulative', data: cumulative,
    borderColor: line, backgroundColor: line, borderWidth: 3,
    pointRadius: 0, tension: 0, spanGaps: false, yAxisID: 'y1', order: 1, fill: false
  }};
  new Chart(document.getElementById(id), {{
    data: {{ labels, datasets: [...bars, cumds] }},
    options: {{
      responsive: true, maintainAspectRatio: false, animation: false,
      interaction: {{ mode: 'index', intersect: false }},
      plugins: {{ legend: {{ labels: {{ color: txt, boxWidth: 16, font: {{ size: legendSize || LEGEND_FONT.size, weight: LEGEND_FONT.weight }} }} }},
                 tooltip: {{ mode: 'index', intersect: false, titleFont: {{ size: 16 }}, bodyFont: {{ size: 15 }} }} }},
      scales: {{
        x: {{ stacked: true, ticks: {{ color: txt, font: {{ size: 16 }}, maxRotation: 90, minRotation: 90 }},
             grid: {{ display: false }} }},
        y: {{ stacked: true, position: 'left', ticks: {{ color: txt, font: {{ size: 18 }} }},
             grid: {{ color: grid }}, title: {{ display: true, text: 'credits/day', color: txt, font: {{ size: 18 }} }} }},
        y1: {{ position: 'right', ticks: {{ color: line, font: {{ size: 18 }} }},
              grid: {{ drawOnChartArea: false }},
              title: {{ display: true, text: 'cumulative', color: line, font: {{ size: 18 }} }} }}
      }}
    }}
  }});
}}
build('agentChart', agentData, 20, agentColors);
build('surfaceChart', surfaceData);
build('modelChart', modelData);
build('userChart', userData, 20, userColors);
pie('agentPie', agentData, pieData.agent, agentColors);
pie('surfacePie', surfaceData, pieData.surface);
pie('modelPie', modelData, pieData.model);
pie('userPie', userData, pieData.user, userColors);
</script>
</body>
</html>
"""


def print_stats(data, day_user, sessions, links, who):
    """Link types, per-user totals and reconciliation checks (stdout)."""
    total = data["total"]
    print("== reconciliation (month total %s)" % f"{total:,.2f}")
    for name, series in (("agent", data["agents"]), ("surface", data["surfaces"]),
                         ("model", data["models"]), ("user", data["users"])):
        bars = sum(sum(v) for v in series.values())
        pie = sum(data["pies"][name].values())
        print(f"  {name:8s} bars {bars:,.2f}  pie {pie:,.2f}  pie% {pie / total * 100 if total else 0:.2f}")
    leaf = [r for r in data["sessions"] if not r.get("is_head")]
    print(f"  session rows (excluding effort headers) {sum(r['total'] for r in leaf):,.2f}  "
          f"({len(leaf)} rows, {len({r['key'] for r in leaf})} distinct)")
    kinds = defaultdict(lambda: [0, 0.0])
    for r in leaf:
        if r.get("link") and r.get("depth"):
            kinds[r["link"]][0] += 1
            kinds[r["link"]][1] += r["total"]
    print("== nested rows by link kind (rows, credits, own spend only)")
    for k, (n, c) in sorted(kinds.items()):
        print(f"  {k:9s} {n:4d} {c:10,.2f}")
    print("  max depth", max([r.get("depth", 0) for r in data["sessions"]] or [0]))
    print("== subagent parent source (ids):", dict(__import__("collections").Counter(SUB_SOURCE.values())))
    ul = who["user_of_slot"].label
    print("== credits / rows per user")
    tot = defaultdict(float)
    for d in day_user.values():
        for k, v in d.items():
            tot[k] += v
    for k, v in sorted(tot.items(), key=lambda kv: -kv[1]):
        print(f"  {ul(k):45s} {v:10,.2f} {v / total * 100 if total else 0:5.1f}%  rows {len(who['user_rows'][k])}")


def compute_report(year, month, agents=None, top_n=DEFAULT_TOP_N, stats=False):
    """Data step shared by the HTML report and the app's JSON endpoint: fix the
    agent set, aggregate the ledger and return build_month_data()'s dict."""
    # Fix the agent set: explicit agents win; otherwise auto-discover top-N.
    set_agents(agents, top_n)
    day_agent, day_surface, day_model, day_user, sessions, links, who = aggregate(year, month)
    data = build_month_data(year, month, day_agent, day_surface, day_model, day_user, sessions,
                            links, who["user_of_slot"].label)
    if stats:
        print_stats(data, day_user, sessions, links, who)
    return data


def set_agents(agents=None, top_n=DEFAULT_TOP_N):
    if agents:
        set_agent_set(agents)
    else:
        set_agent_set(discover_top_agents(top_n) or ["kirocrew"])  # empty ledger -- keep the chart well-formed


def view_data(agg, level, today=None):
    """Build one period's chart data from a full-fidelity aggregate, using the CURRENT agent set
    (call set_agents first). This is the read-time step: bucketing and top-N folding happen here."""
    start = datetime.date.fromisoformat(agg["start"])
    keys, labels = slot_keys(level, start)
    _, da, dsf, dm, du, sessions = _legacy_tables(agg, level)
    # Headline total and active days always come from per-DAY values, whatever the bar width.
    end = period_end(level, start)
    days = [(start + datetime.timedelta(days=i)).isoformat() for i in range((end - start).days)]
    day_totals = [round(sum(agg["day"].get(d, {}).get("agent", {}).values()), 2) for d in days]
    links = {c: tuple(v) for c, v in agg["links"].items()}
    labels_of = agg["user_labels"]
    return build_period_data(keys, labels, da, dsf, dm, du, sessions, links, lambda k: labels_of.get(k, k),
                             day_totals=day_totals, ndays=len(days), rollup=(level == "year"), today=today)


def _slot(color):
    """PALETTE index for a hex colour; -1 for the grey 'other' colour."""
    return PALETTE.index(color) if color in PALETTE else -1


def data_json(data):
    """A period's chart data as plain JSON-able data for the app UI.

    Colours are palette slots (0..9, -1 = grey "other"), not hex, so the UI can
    map them to its own theme. Session rows carry label, depth, link kind and
    flags instead of HTML.
    """
    surface_palette = PALETTE + [OTHER_COLOR]  # the report's positional palette has 11 entries

    def charts(name, series, colors):
        return {"name": name,
                "categories": [{"name": k, "slot": colors[k], "values": v,
                                "total": data["pies"][name][k]} for k, v in series.items()]}

    def positional(series):
        return {k: (-1 if i % len(surface_palette) == len(surface_palette) - 1 else i % len(surface_palette))
                for i, k in enumerate(series)}

    agent_slots = {k: _slot(agent_color(k)) for k in data["agents"]}
    user_slots = {k: _slot(c) for k, c in data["user_colors"].items()}
    rows = []
    for r in data["sessions"]:
        depth = r.get("depth", 0)
        label = r["label"].lstrip("\u21b3 ").strip() if depth else r["label"]
        parts = r.get("segs") or [(a, c, agent_color(a)) for a, c in r["agents"]]
        rows.append({
            "key": r["key"], "label": label, "depth": depth, "titled": r["titled"],
            "link": r.get("link"), "head": bool(r.get("is_head")), "emoji": r.get("emoji"),
            "conductor_sub": bool(r.get("is_conductor_sub")), "worker": bool(r.get("is_worker")),
            "component": bool(r.get("is_conductor_sub") or r.get("is_worker")),
            "slot": _slot(r["color"]) if r.get("color") else None,
            "active": r["active"], "total": r["total"], "pct": round(r["pct"], 4),
            "segs": [{"name": n, "credits": round(c, 2), "slot": _slot(col)} for n, c, col in parts],
        })
    return {
        "total": data["total"], "active": data["active"],
        "ndays": data["ndays"], "labels": data["labels"], "keys": data["keys"], "cumulative": data["cumulative"],
        "charts": [charts("agent", data["agents"], agent_slots),
                   charts("surface", data["surfaces"], positional(data["surfaces"])),
                   charts("model", data["models"], positional(data["models"])),
                   charts("user", data["users"], user_slots)],
        "agent_order": list(AGENT_ORDER),
        "sessions": rows,
    }


def report_json(year, month, agents=None, top_n=DEFAULT_TOP_N):
    """One month as plain JSON-able data (kept for callers that want a single month)."""
    out = data_json(compute_report(year, month, agents, top_n))
    first = datetime.date(year, month, 1)
    out.update({"month": f"{year:04d}-{month:02d}", "range": "month", "start": first.isoformat(),
                "end": period_end("month", first).isoformat(), "resolution": "day", "tz": zone_name()})
    return out


def render_report(year, month, agents=None, top_n=DEFAULT_TOP_N, stats=False, chart_js=None, nav=True):
    """Compute one month and return (html, data). main() and the Kiro Crew app share this.

    chart_js: JavaScript source to inline in place of the CDN <script> tag (offline use).
    nav: False drops the prev/next file links (the app has its own month picker).
    """
    data = compute_report(year, month, agents, top_n, stats)

    month_name = datetime.date(year, month, 1).strftime("%B %Y")

    # Adjacent-month filenames use the canonical naming so the arrows load the
    # neighbor reports blindly -- plain relative hrefs resolve under file:// and http://.
    prev_y, prev_m = (year - 1, 12) if month == 1 else (year, month - 1)
    next_y, next_m = (year + 1, 1) if month == 12 else (year, month + 1)
    prev_file = f"credit-usage-{prev_y:04d}-{prev_m:02d}.html"
    next_file = f"credit-usage-{next_y:04d}-{next_m:02d}.html"
    prev_name = datetime.date(prev_y, prev_m, 1).strftime("%B %Y")
    next_name = datetime.date(next_y, next_m, 1).strftime("%B %Y")

    html = HTML_TEMPLATE.format(
        title=f"Kiro Crew Credit Usage \u2014 {month_name}",
        heading=f"Kiro Crew Credit Usage \u2014 {month_name}",
        prev_file=prev_file,
        next_file=next_file,
        prev_name=prev_name,
        next_name=next_name,
        total=f"{data['total']:,.2f}",
        active=data["active"],
        ndays=data["ndays"],
        tz=zone_name(),
        labels=json.dumps(data["labels"]),
        agent_data=json.dumps(data["agents"]),
        surface_data=json.dumps(data["surfaces"]),
        model_data=json.dumps(data["models"]),
        user_data=json.dumps(data["users"]),
        user_colors=json.dumps(data["user_colors"]),
        pie_data=json.dumps(data["pies"]),
        agent_legend=render_agent_legend(),
        agent_colors=json.dumps(AGENT_COLORS),
        session_rows=render_session_rows(data["sessions"], data["total"]),
        cumulative=json.dumps(data["cumulative"]),
    )
    if chart_js is not None:
        html = html.replace('<script src="https://cdn.jsdelivr.net/npm/chart.js"></script>',
                            "<script>" + chart_js.replace("</script", "<\\/script") + "</script>", 1)
    if not nav:
        html = re.sub(r'<div class="nav">.*?</div>', "", html, count=1, flags=re.S)
    return html, data


def main():
    ap = argparse.ArgumentParser(description="Generate an HTML credit-usage report for one calendar month.")
    ap.add_argument("month", nargs="?", default=None, help="Month as YYYY-MM (default: current month)")
    ap.add_argument("-o", "--output", default=None, help="Output HTML path (default: credit-usage-YYYY-MM.html in CWD)")
    ap.add_argument("--agents", metavar="LIST", default=None,
                    help="Explicit set of agents to break out individually, as ONE comma- or "
                         "space-separated value (quote it if space-separated: "
                         "--agents 'kirocrew kirocrew-lite' or --agents kirocrew,kirocrew-lite). "
                         "Overrides auto-discovery. Any agent not listed folds into 'other'.")
    ap.add_argument("--top", type=int, default=DEFAULT_TOP_N, metavar="N",
                    help=f"When auto-discovering, break out the top N agents by spend (default {DEFAULT_TOP_N}). "
                         "Ignored when --agents is given.")
    ap.add_argument("--stats", action="store_true",
                    help="Also print link-type and per-user counts and a reconciliation to stdout.")
    args = ap.parse_args()

    year, month = parse_month(args.month)
    chosen = [a for a in re.split(r"[,\s]+", args.agents) if a] if args.agents else None
    html, data = render_report(year, month, agents=chosen, top_n=args.top, stats=args.stats)
    month_name = datetime.date(year, month, 1).strftime("%B %Y")
    out_path = args.output or os.path.join(os.getcwd(), f"credit-usage-{year:04d}-{month:02d}.html")
    with open(out_path, "w") as fh:
        fh.write(html)

    print(f"Wrote {out_path}")
    print(f"  {month_name}: {data['total']:,.2f} credits over {data['active']} active of {data['ndays']} days")
    if data["total"] == 0:
        print("  (no ledger data found for this month)")


if __name__ == "__main__":
    main()
