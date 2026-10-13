# tools/muninn/huginn.py
"""
Huginn - the assistant that works through Muninn. It only proposes: thread suggestions for loose captures, and move / delete / reduce proposals for pad blocks.
Nothing changes until the person accepts; declined proposals and their replies are read back on the next pass, so it learns what to leave alone.
Configuration (data/muninn/huginn.json): which chat connection and model it uses, how often it runs, and which logins have switched it on.
Per login: huginn_charter.md (what it may do, read at every pass - the person edits it), huginn_state.json (what it has already reviewed), huginn_log.jsonl (every pass and what it produced).
Runs as one background task in the portal process, a pass every interval_min; Run now starts a pass at once. A pass handles one login at a time and one model call at a time.
"""
import re, json, asyncio
from pathlib import Path
from datetime import datetime
from tools.muninn import muninn as MN

CFG_PATH = Path("./data/muninn/huginn.json")
_DEFAULTS = {"enabled": False, "conn_id": "", "model": "", "num_ctx": 16384, "temperature": 0.2, "interval_min": 30, "users": [], "max_pad_chars": 12000, "max_proposals": 4, "quiet_min": 10}
_TASK = None
_RUNNING = set()
_RUNS = set()

CHARTER = """# Huginn charter
(Read by the assistant at the start of every pass. Edit it to change what it does.)

- Propose only. Never change a pad or a thread directly; every change waits for my answer.
- Pads are my scratch space. Move a block to a thread when it is a self-contained item (a task, an idea, a draft, a decision) that belongs with that thread.
- Delete only exact duplicates, or text marked done or obsolete. When unsure, leave it.
- Reduce only long blocks that repeat themselves; keep every fact, name, number and date.
- A block I declined stays unless my reply says it can go now. Read my replies before proposing.
- At most a few proposals per pad per pass, the clearest first.
- Everything stays on this server.
"""

# --- Config, charter, state, log ---

def config() -> dict: return {**_DEFAULTS, **(json.loads(CFG_PATH.read_text(encoding="utf-8")) if CFG_PATH.exists() else {})}
def save_config(**kw): CFG_PATH.write_text(json.dumps({**config(), **kw}, indent=1), encoding="utf-8")
def charter(user: str) -> str: return (MN._udir(user) / "huginn_charter.md").read_text(encoding="utf-8") if (MN._udir(user) / "huginn_charter.md").exists() else CHARTER
def save_charter(user: str, text: str): (MN._udir(user) / "huginn_charter.md").write_text(text, encoding="utf-8")
def _state(user: str) -> dict: return json.loads((MN._udir(user) / "huginn_state.json").read_text(encoding="utf-8")) if (MN._udir(user) / "huginn_state.json").exists() else {"pads": {}, "triaged": []}
def _state_put(user: str, st: dict): (MN._udir(user) / "huginn_state.json").write_text(json.dumps(st, indent=1), encoding="utf-8")
def log(user: str, event: str, **kw): MN._append(MN._udir(user) / "huginn_log.jsonl", {"t": MN._now(), "event": event, **kw})
def recent_log(user: str, n: int = 30) -> list: return MN._jsonl(MN._udir(user) / "huginn_log.jsonl")[-n:][::-1]
def running(user: str) -> bool: return user in _RUNNING

def chat_conns() -> list:
    AIM = MN.ENV["tools"]["ai_manager"]
    return [c for c in AIM.connections.list_conns(get_all=True) if AIM.connections.has_capability(c, "chat")]

# --- Model calls ---

async def _llm(system: str, prompt: str) -> str:
    cfg, AIM = config(), MN.ENV["tools"]["ai_manager"]
    conn = AIM.connections.get_conn(cfg["conn_id"])
    if not conn or not cfg["model"]: raise RuntimeError("Huginn has no connection or model set (Muninn > Huginn)")
    return "".join([t async for t, _ in AIM.connections.stream_llm(conn, [{"role": "system", "content": system}, {"role": "user", "content": prompt}], cfg["model"], think=False, num_ctx=int(cfg["num_ctx"]), temperature=float(cfg["temperature"]))])

def _json_list(text: str) -> list:
    """The first JSON list in a reply (models often wrap it in prose or a code fence); [] when there is none."""
    m = re.search(r"\[.*\]", text, re.S)
    try: v = json.loads(m.group(0)) if m else []
    except json.JSONDecodeError: return []
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []

def _threads_text(user: str) -> str: return "\n".join(f"""- {t["slug"]}: {t["title"]}""" for t in MN.threads(user)) or "(none yet)"

# --- Triage: threads for loose captures ---

_TRIAGE_SYS = "You sort a person's quick notes into the threads (topics) they already keep. You answer with a JSON list only, no other text."

async def triage(user: str) -> int:
    st, pending = _state(user), {s["entry"] for s in MN.suggestions(user, "")}
    loose = [e for e in MN.entries(user) if not e["threads"] and e["id"] not in pending and e["id"] not in st["triaged"]][:20]
    if not loose: return 0
    notes = "\n".join(f"""[{e["id"]}] {e["text"][:400]}""" for e in loose)
    reply = await _llm(_TRIAGE_SYS, f"""{charter(user)}\n\nThreads (slug: title):\n{_threads_text(user)}\n\nNotes:\n{notes}\n\nReturn a JSON list of {{"entry": "<id in brackets>", "thread": "<slug>", "reason": "<few words>"}}.
Use an existing thread slug when one fits. Name a new thread (short, lowercase, words joined by -) only when several notes share a clear topic that no thread covers. Leave out notes that fit nothing - that is fine.""")
    ids, made = {e["id"] for e in loose}, 0
    for r in _json_list(reply):
        if r.get("entry") in ids and str(r.get("thread", "")).strip():
            MN.suggest_thread(user, r["entry"], r["thread"], str(r.get("reason", ""))[:200]); made += 1
    st["triaged"] = (st["triaged"] + sorted(ids))[-2000:]   # looked at once; a later pass does not re-ask about notes it left out
    _state_put(user, st)
    log(user, "triage", notes=len(loose), suggestions=made, raw=reply[:2000] if not made else "")
    return made

# --- Pads: move / delete / reduce proposals ---

_PAD_SYS = "You help a person reduce a scratch pad without losing anything they need. You propose changes to blocks of the pad; you never rewrite the whole pad. You answer with a JSON list only, no other text."

def _history_text(notes: list) -> str:
    rows = [f"""- note from {r["author"]}: {r["text"]}""" if r["kind"] == "note" else f"""- earlier proposal ({r["action"]}{" to " + r["target"] if r.get("target") else ""}) - {r["status"]}{": " + r["reply"] if r.get("reply") else ""}\n  block: {r["block"][:300]!r}""" for r in notes]
    return "\n".join(rows[-30:]) or "(none)"

def _valid(p: dict, text: str, notes: list, cfg: dict) -> bool:
    block, act = str(p.get("block", "")), p.get("action")
    if act not in ("move", "delete", "reduce") or len(block.strip()) < 3 or text.count(block) != 1: return False
    if any(r["kind"] == "proposal" and r["block"] == block and r["status"] in ("pending", "declined") for r in notes): return False
    if act == "move" and not str(p.get("target", "")).strip(): return False
    return not (act == "reduce" and not (0 < len(str(p.get("replacement", "")).strip()) < len(block)))

async def review_pad(user: str, m: dict) -> int:
    cfg, text, notes = config(), MN.pad_text(user, m["id"]), MN.pad_notes(user, m["id"])
    if not text.strip(): return 0
    reply = await _llm(_PAD_SYS, f"""{charter(user)}\n\nThreads (slug: title):\n{_threads_text(user)}\n\nWhat has happened with this pad before (notes, earlier proposals and the person's answers - respect them):\n{_history_text(notes)}\n\nPad "{m["title"]}":\n<<<\n{text[:int(cfg["max_pad_chars"])]}\n>>>
\nReturn a JSON list of at most {cfg["max_proposals"]} proposals, clearest first: {{"action": "move" | "delete" | "reduce", "block": "<exact text copied from the pad, character for character, including line breaks>", "target": "<thread slug for move; optional for reduce>", "replacement": "<shorter text, reduce only>", "reason": "<few words>"}}.
"block" must appear exactly once in the pad. Return [] when nothing should change.""")
    made = 0
    for p in _json_list(reply):
        if made < int(cfg["max_proposals"]) and _valid(p, text, notes, cfg):
            MN.pad_propose(user, m["id"], p["action"], p["block"], target=str(p.get("target", "")), replacement=str(p.get("replacement", "")), reason=str(p.get("reason", ""))[:200]); made += 1
    log(user, "pad_review", pad=m["id"], title=m["title"], proposals=made, raw=reply[:2000] if not made else "")
    return made

def _due_pads(user: str) -> list:
    """Pads changed since Huginn last read them, quiet for quiet_min minutes (not being typed in), with no proposal still waiting for an answer."""
    st, quiet = _state(user), int(config()["quiet_min"]) * 60
    return [m for m in MN.pads(user) if st["pads"].get(m["id"]) != m["version"] and (datetime.now() - datetime.fromisoformat(m["updated"])).total_seconds() > quiet and not any(r.get("status") == "pending" for r in MN.pad_notes(user, m["id"]))]

# --- Passes ---

async def run(user: str) -> dict:
    """One pass for one login: triage loose captures, then review changed pads. Errors are logged and end the pass."""
    if user in _RUNNING: return {"skipped": "already running"}
    _RUNNING.add(user)
    out = {"suggestions": 0, "proposals": 0, "pads": 0}
    try:
        log(user, "pass_start", model=config()["model"])
        out["suggestions"] = await triage(user)
        for m in _due_pads(user):
            out["proposals"] += await review_pad(user, m); out["pads"] += 1
            st = _state(user); st["pads"][m["id"]] = MN.pad(user, m["id"])["version"]; _state_put(user, st)
        log(user, "pass_done", **out)
    except Exception as e:
        log(user, "pass_error", error=f"{type(e).__name__}: {e}"[:500]); print(f"[huginn] {user}: {e}", flush=True)
    finally: _RUNNING.discard(user)
    return out

async def _loop():
    while True:
        cfg = config()
        if cfg["enabled"] and cfg["conn_id"] and cfg["model"]:
            for user in list(cfg["users"]): await run(user)
        await asyncio.sleep(max(1, int(cfg["interval_min"])) * 60)

def ensure_worker():
    """Starts the background loop once (called from requests, so it runs inside the server's event loop)."""
    global _TASK
    if _TASK is None or _TASK.done(): _TASK = asyncio.create_task(_loop())

def run_now(user: str):
    ensure_worker()
    t = asyncio.create_task(run(user))
    _RUNS.add(t); t.add_done_callback(_RUNS.discard)   # held: the event loop keeps only weak references to tasks