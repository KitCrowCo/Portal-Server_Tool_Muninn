# tools/muninn/muninn.py
"""
Muninn - memory service. Per login: a raw capture pile (L0, append-only), curated thread pages (L1, Markdown), and a journal of every write.
Other tools and modules call capture() / entries() / threads() / page() / save_page() / search(); the Muninn module is the UI over the same functions.
Storage: data/muninn/users/<username>/
  inbox.jsonl    L0 - one capture per line, never rewritten
  edits.jsonl    later changes to captures (thread links, next-step done marks), folded in when read - the captures themselves stay as written
  pages/<slug>.md          L1 - one page per thread: a small front-matter block, then the card text you curate
  pages/.history/<slug>/   every earlier version of a page
  pads/<id>.txt  scratch pads - free text with no syntax and no structure, kept until their content has been moved somewhere or is known not to be needed
  pads/<id>.json           pad title, status (open / closed = in the pile), version, last editor
  pads/<id>.notes.jsonl    notes about the pad (yours or the assistant's) and proposals to move, delete or reduce a block of it, with your answers
  pads/.history/<id>/      earlier versions of each pad (before every proposal applied, and at most every 10 minutes while typing)
  suggestions.jsonl        threads the assistant suggests for unthreaded captures, and your answers
  state.json     small per-person state (last visit, for the "since you were here" line)
  huginn_charter.md / huginn_state.json / huginn_log.jsonl - what the assistant may do, what it has already reviewed, and everything it did (huginn.py)
  journal.jsonl  id, layer, operation, author, time for every write (no content) - what the reconciler and later layers build on
Capture syntax (all optional): #thread anywhere; a line starting with > is a next step, ? an open question, tried: / nope: something attempted and not liked. Leading #tags do not count as the line start, and " | " starts a new part within a line ("fix sync #finance | > test the window").
"""
import re, json, time, secrets, threading
from html import escape
from pathlib import Path
from datetime import datetime
from collections import defaultdict
from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse

TOOL_META = {"label": "Muninn", "icon": "&#x1F426;", "description": "Memory service: capture, thread pages, journal"}
router = APIRouter()
ENV = {}
DATA_DIR = Path("./data/muninn/users")   # under users/ so no username can land in data/muninn/static, which the loader serves publicly
_LOCKS = defaultdict(threading.RLock)   # re-entrant: applying a proposal captures to a thread while holding the pad's lock
_TAG = re.compile(r"(?<![\w&])#([A-Za-z0-9][\w-]*)")   # (?<!&) keeps HTML entities such as &#x2713; from reading as tags
_TRIED = re.compile(r"^(?:tried|nope)\s*:\s*", re.I)

def init_module(env: dict):
    ENV.update(env)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if "register_bridge_slot" in ENV: ENV["register_bridge_slot"]("muninn", bridge_slot)

# --- Files ---

def _now() -> str: return datetime.now().isoformat(timespec="seconds")
def _new_id() -> str: return f"mn_{time.time_ns() // 1000:x}{secrets.token_hex(2)}"   # time-sortable, unique per capture
def slug(name: str) -> str: return re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")[:60] or "untitled"

def _udir(user: str) -> Path:
    d = DATA_DIR / slug(user)
    if not (d / "pads").is_dir():
        for sub in ("pages", "pads"): (d / sub).mkdir(parents=True, exist_ok=True)
    return d

def _append(path: Path, rec: dict):
    with open(path, "a", encoding="utf-8") as f: f.write(json.dumps(rec, ensure_ascii=False) + "\n")

def _jsonl(path: Path) -> list: return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()] if path.exists() else []
def _journal(user: str, op: str, item: str, layer: str, author: str = "user", **extra): _append(_udir(user) / "journal.jsonl", {"t": _now(), "op": op, "id": item, "layer": layer, "author": author, **extra})

# --- L0: captures ---

def line_kind(line: str) -> str:
    """next / question / tried / text - how a capture line reads once leading #tags are set aside."""
    c = _TAG.sub("", line).strip()
    return "next" if c.startswith(">") else "question" if c.startswith("?") else "tried" if _TRIED.match(c) else "text"

def _marks(text: str) -> dict:
    """Next steps, questions and tried-items: lines whose first non-tag character is >, ? or tried:/nope:."""
    lines = [_TAG.sub("", part).strip() for l in text.splitlines() for part in l.split(" | ")]   # " | " separates parts within one line, for single-line capture boxes
    return {"next": [l[1:].strip() for l in lines if l.startswith(">")], "questions": [l[1:].strip() for l in lines if l.startswith("?")], "tried": [_TRIED.sub("", l) for l in lines if _TRIED.match(l)]}

def capture(user: str, text: str, source: str = "", ctx: dict = None, refs: list = None, threads: list = None, author: str = "user", plain: bool = False) -> dict:
    """Stores one capture. Threads come from #tags in the text plus any given; each gets a page if it has none.
    plain: text written by a program (an agent's summary) - stored as is, with no #tags, next steps or questions read from it; threads only from the threads argument."""
    text = str(text or "").strip()
    if not text: raise ValueError("empty capture")
    tags = sorted(({slug(t) for t in _TAG.findall(text)} if not plain else set()) | {slug(t) for t in threads or [] if str(t).strip()})
    e = {"id": _new_id(), "t": _now(), "text": text, "source": source, "author": author, "ctx": ctx or {}, "refs": refs or [], "threads": tags, **({"next": [], "questions": [], "tried": [], "plain": True} if plain else _marks(text))}
    with _LOCKS[user]:
        _append(_udir(user) / "inbox.jsonl", e)
        for t in tags: _ensure_page(user, t)
        _journal(user, "capture", e["id"], "L0", author, threads=tags)
    return e

def edit(user: str, entry_id: str, op: str, author: str = "user", **kw):
    """op: thread_add / thread_remove (thread=slug), next_done / next_open / next_pin / next_unpin (index=n). Recorded beside the capture, which stays as written."""
    if op not in ("thread_add", "thread_remove", "next_done", "next_open", "next_pin", "next_unpin"): raise ValueError(f"unknown edit {op}")
    if op.startswith("thread"): kw["thread"] = slug(kw["thread"])
    with _LOCKS[user]:
        _append(_udir(user) / "edits.jsonl", {"t": _now(), "id": entry_id, "op": op, "author": author, **kw})
        if op == "thread_add": _ensure_page(user, kw["thread"])
        _journal(user, op, entry_id, "L0", author, **kw)

def entries(user: str, thread: str = "", limit: int = 0) -> list:
    """Captures with their edits applied, newest first; thread narrows to one thread."""
    es = {e["id"]: {**e, "threads": list(e["threads"]), "done": [], "pinned": []} for e in _jsonl(_udir(user) / "inbox.jsonl")}
    for x in _jsonl(_udir(user) / "edits.jsonl"):
        e = es.get(x["id"])
        if not e: continue
        if x["op"] == "thread_add" and x["thread"] not in e["threads"]: e["threads"].append(x["thread"])
        elif x["op"] == "thread_remove" and x["thread"] in e["threads"]: e["threads"].remove(x["thread"])
        elif x["op"] == "next_done" and x["index"] not in e["done"]: e["done"].append(x["index"])
        elif x["op"] == "next_open" and x["index"] in e["done"]: e["done"].remove(x["index"])
        elif x["op"] == "next_pin" and x["index"] not in e["pinned"]: e["pinned"].append(x["index"])
        elif x["op"] == "next_unpin" and x["index"] in e["pinned"]: e["pinned"].remove(x["index"])
    out = [e for e in reversed(list(es.values())) if not thread or thread in e["threads"]]
    return out[:limit] if limit else out

def open_next(user: str, thread: str = "") -> list:
    """Next steps not marked done: (entry, index, text), newest capture first."""
    return [(e, i, n) for e in entries(user, thread) for i, n in enumerate(e["next"]) if i not in e["done"]]

# --- Dates and Today ---

_MONTHS = {m: i + 1 for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))}
_DATE_RES = [re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b"), re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b"), re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b", re.I)]

def due_of(text: str):
    """The first date written in a text (2026-10-20, 10/20, 10/20/26, Oct 20th), or None. A date without a year is this year, or next year if it is more than two months past."""
    today = datetime.now().date()
    for i, rx in enumerate(_DATE_RES):
        m = rx.search(text)
        if not m: continue
        try:
            if i == 0: return datetime(int(m[1]), int(m[2]), int(m[3])).date()
            y, mo, d = (int(m[3]) if m[3] else None, int(m[1]), int(m[2])) if i == 1 else (None, _MONTHS[m[1][:3].lower()], int(m[2]))
            y = (y + 2000 if y and y < 100 else y) or today.year
            dt = datetime(y, mo, d).date()
            return dt.replace(year=dt.year + 1) if not (i == 1 and m[3]) and (today - dt).days > 60 else dt
        except ValueError: continue
    return None

def _ustate(user: str) -> dict: return json.loads((_udir(user) / "state.json").read_text(encoding="utf-8")) if (_udir(user) / "state.json").exists() else {}
def _ustate_put(user: str, **kw): (_udir(user) / "state.json").write_text(json.dumps({**_ustate(user), **kw}, indent=1), encoding="utf-8")

def today(user: str, mark_visit: bool = True) -> dict:
    """What deserves attention now: pinned next steps (focus, up to 3), dated next steps due within 2 days or overdue (now), due within 14 days (soon),
    suggestions and proposals waiting, and - after a day away - what arrived since the last visit."""
    d0, nx, st = datetime.now().date(), open_next(user), _ustate(user)
    dated = sorted(((due_of(n), e, i, n) for e, i, n in nx if due_of(n)), key=lambda x: x[0])
    since = st.get("last_visit", "")
    away = since and (datetime.now() - datetime.fromisoformat(since)).total_seconds() > 86400
    out = {"focus": [(e, i, n) for e, i, n in nx if i in e["pinned"]][:3], "now": [(d, e, i, n) for d, e, i, n in dated if (d - d0).days <= 2], "soon": [(d, e, i, n) for d, e, i, n in dated if 2 < (d - d0).days <= 14],
           "suggestions": suggestions(user), "proposals": [(m, sum(1 for r in pad_notes(user, m["id"]) if r.get("status") == "pending")) for m in pads(user)],
           "since": [e for e in entries(user) if e["t"] > since and e.get("author") != "user" or (e["t"] > since and e.get("source") in ("share", "agent"))] if away else []}
    out["proposals"] = [(m, c) for m, c in out["proposals"] if c]
    if mark_visit: _ustate_put(user, last_visit=_now())
    return out

# --- Thread suggestions for captures ---

def suggest_thread(user: str, entry_id: str, thread: str, reason: str = "", author: str = "huginn") -> dict:
    r = {"id": _new_id(), "t": _now(), "kind": "suggestion", "entry": entry_id, "thread": slug(thread), "reason": reason, "author": author, "status": "pending"}
    _append(_udir(user) / "suggestions.jsonl", r)
    return r

def suggestions(user: str, status: str = "pending") -> list:
    """Thread suggestions with their answers folded in, oldest first; status narrows (pending / accepted / declined, "" = all)."""
    by_id = {}
    for r in _jsonl(_udir(user) / "suggestions.jsonl"):
        if r["kind"] == "answer" and r["to"] in by_id: by_id[r["to"]]["status"] = r["status"]
        elif r["kind"] == "suggestion": by_id[r["id"]] = r
    return [r for r in by_id.values() if not status or r["status"] == status]

def answer_suggestion(user: str, sid: str, accept: bool, author: str = "user"):
    s = next((r for r in suggestions(user) if r["id"] == sid), None)
    if not s: raise ValueError("no pending suggestion with that id")
    if accept: edit(user, s["entry"], "thread_add", author=author, thread=s["thread"])
    _append(_udir(user) / "suggestions.jsonl", {"id": _new_id(), "t": _now(), "kind": "answer", "to": sid, "status": "accepted" if accept else "declined", "author": author})

# --- L1: thread pages ---

def _page_path(user: str, s: str) -> Path: return _udir(user) / "pages" / f"{slug(s)}.md"

def _parse_page(text: str) -> tuple:
    m = re.match(r"^---\n(.*?)\n---\n?", text, re.S)
    meta = dict(l.split(": ", 1) for l in m.group(1).splitlines() if ": " in l) if m else {}
    return meta, text[m.end():] if m else text

def _write_page(user: str, s: str, meta: dict, body: str): _page_path(user, s).write_text("---\n" + "\n".join(f"{k}: {v}" for k, v in meta.items()) + "\n---\n" + body.strip() + "\n", encoding="utf-8")

def _ensure_page(user: str, s: str):
    if not _page_path(user, s).exists(): _write_page(user, s, {"id": _new_id(), "title": s, "class": "private", "created": _now()}, ""); _journal(user, "page_create", s, "L1")

def page(user: str, s: str) -> dict:
    """{slug, title, meta, body}; an empty page for a thread that has none yet."""
    p = _page_path(user, s)
    meta, body = _parse_page(p.read_text(encoding="utf-8")) if p.exists() else ({}, "")
    return {"slug": slug(s), "title": meta.get("title", slug(s)), "meta": meta, "body": body}

def save_page(user: str, s: str, body: str, title: str = "", author: str = "user"):
    """Replaces a page's text (and title if given); the previous version is kept under pages/.history/<slug>/."""
    with _LOCKS[user]:
        _ensure_page(user, s)
        p, cur = _page_path(user, s), page(user, s)
        hist = p.parent / ".history" / slug(s)
        hist.mkdir(parents=True, exist_ok=True)
        (hist / f"""{datetime.now().strftime("%Y%m%d-%H%M%S")}.md""").write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
        _write_page(user, s, {**cur["meta"], "title": title.strip() or cur["title"], "updated": _now()}, body)
        _journal(user, "page_save", slug(s), "L1", author)

def threads(user: str) -> list:
    """Every thread with its title, capture count, open next steps and last activity, most recent first."""
    es, out = entries(user), []
    for p in sorted((_udir(user) / "pages").glob("*.md")):
        mine = [e for e in es if p.stem in e["threads"]]
        out.append({"slug": p.stem, "title": page(user, p.stem)["title"], "count": len(mine), "open": sum(len(e["next"]) - len(e["done"]) for e in mine), "last": max([e["t"] for e in mine] + [datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")])})
    return sorted(out, key=lambda t: t["last"], reverse=True)

def import_markdown(user: str, text: str, author: str = "user") -> list:
    """Splits a Markdown document at its ## headings: each section becomes (or is appended to) the page of the thread named by its heading. Text before the first heading is stored as a capture."""
    parts, made = re.split(r"(?m)^##\s+(.+?)\s*$", text), []
    if parts[0].strip(): capture(user, parts[0], source="import", author=author)
    for title, body in zip(parts[1::2], parts[2::2]):
        title = re.sub(r"^\d+[.)]\s*", "", title)   # "## 3. Manga library" -> thread "manga-library"
        s, cur = slug(title), page(user, title)
        save_page(user, s, f"""{cur["body"].strip()}\n\n## Imported {_now()[:10]}\n\n{body.strip()}""" if cur["body"].strip() else body, title=title, author=author)
        made.append(s)
    return made

# --- Pads: scratch space ---

_SNAP_S = 600   # while typing, a pad's history gets a copy at most every 10 minutes (and always before a large deletion or an applied proposal)

def _pid(pid: str) -> str: return re.sub(r"[^\w-]", "", str(pid))   # pad ids are generated (mn_...); this only keeps a crafted id from leaving the folder
def _pad_p(user: str, pid: str, ext: str) -> Path: return _udir(user) / "pads" / f"{_pid(pid)}{ext}"
def _pad_meta(user: str, pid: str) -> dict: return json.loads(_pad_p(user, pid, ".json").read_text(encoding="utf-8"))
def _pad_put(user: str, meta: dict): _pad_p(user, meta["id"], ".json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
def pad_text(user: str, pid: str) -> str: return _pad_p(user, pid, ".txt").read_text(encoding="utf-8")

def _snapshot(user: str, pid: str):
    h = _udir(user) / "pads" / ".history" / _pid(pid)
    h.mkdir(parents=True, exist_ok=True)
    (h / f"""{datetime.now().strftime("%Y%m%d-%H%M%S")}.txt""").write_text(pad_text(user, pid), encoding="utf-8")

def _last_snap(user: str, pid: str) -> float:
    h = _udir(user) / "pads" / ".history" / _pid(pid)
    return max((f.stat().st_mtime for f in h.glob("*.txt")), default=0.0) if h.is_dir() else 0.0

def pads(user: str, status: str = "") -> list:
    """Pad metadata, most recently changed first; status narrows to open or closed."""
    ms = [json.loads(f.read_text(encoding="utf-8")) for f in (_udir(user) / "pads").glob("*.json")]
    return sorted((m for m in ms if not status or m["status"] == status), key=lambda m: m["updated"], reverse=True)

def pad_new(user: str, title: str = "", text: str = "", author: str = "user") -> dict:
    meta = {"id": _new_id(), "title": title.strip() or f"""Pad {datetime.now().strftime("%m-%d %H:%M")}""", "status": "open", "created": _now(), "updated": _now(), "version": 1, "editor": ""}
    with _LOCKS[user]:
        _pad_p(user, meta["id"], ".txt").write_text(text, encoding="utf-8")
        _pad_put(user, meta)
        _journal(user, "pad_new", meta["id"], "L0", author)
    return meta

def pad(user: str, pid: str) -> dict: return {**_pad_meta(user, pid), "text": pad_text(user, pid)}

def pad_save(user: str, pid: str, text: str, base_version: int, editor: str = "", author: str = "user") -> dict:
    """Saves typed text. If the pad changed since this editor loaded it (another device, or a proposal applied), nothing is overwritten:
    the incoming text is saved as a new pad and returned as conflict, so no version of anything typed is lost."""
    with _LOCKS[user]:
        meta, cur = _pad_meta(user, pid), pad_text(user, pid)
        if text == cur: return {"meta": meta, "conflict": None}
        if int(base_version) != meta["version"] and not (editor and editor == meta.get("editor")):
            c = {"id": _new_id(), "title": f"""{meta["title"]} (other copy {datetime.now().strftime("%H:%M")})""", "status": "open", "created": _now(), "updated": _now(), "version": 1, "editor": editor}
            _pad_p(user, c["id"], ".txt").write_text(text, encoding="utf-8")
            _pad_put(user, c)
            _journal(user, "pad_conflict_copy", c["id"], "L0", author, of=pid)
            return {"meta": meta, "conflict": c}
        if time.time() - _last_snap(user, pid) > _SNAP_S or len(cur) - len(text) > 200: _snapshot(user, pid)
        _pad_p(user, pid, ".txt").write_text(text, encoding="utf-8")
        meta.update(updated=_now(), version=meta["version"] + 1, editor=editor)
        _pad_put(user, meta)
        _journal(user, "pad_save", pid, "L0", author, chars=len(text))
    return {"meta": meta, "conflict": None}

def pad_set(user: str, pid: str, author: str = "user", **fields):
    """title, or status: open / closed (closed = moved to the pile; still kept until its content is dealt with)."""
    with _LOCKS[user]:
        meta = _pad_meta(user, pid)
        meta.update({k: v for k, v in fields.items() if k in ("title", "status") and v}, updated=_now())
        _pad_put(user, meta)
        _journal(user, "pad_set", pid, "L0", author, **{k: v for k, v in fields.items() if k == "status"})

def pad_delete(user: str, pid: str, author: str = "user"):
    """Removes a pad, its history and its notes. The UI asks first for a pad that still has text."""
    with _LOCKS[user]:
        for ext in (".txt", ".json", ".notes.jsonl"): _pad_p(user, pid, ext).unlink(missing_ok=True)
        h = _udir(user) / "pads" / ".history" / _pid(pid)
        if h.is_dir():
            for f in h.iterdir(): f.unlink()
            h.rmdir()
        _journal(user, "pad_delete", pid, "L0", author)

# --- Pads: notes and proposals ---

def pad_notes(user: str, pid: str) -> list:
    """Notes and proposals for a pad, oldest first, with each proposal's latest answer folded in."""
    out, by_id = [], {}
    for r in _jsonl(_pad_p(user, pid, ".notes.jsonl")):
        if r["kind"] == "answer" and r["to"] in by_id: by_id[r["to"]].update(status=r["status"], reply=r.get("reply", ""), answered=r["t"])
        elif r["kind"] != "answer": by_id[r["id"]] = r; out.append(r)
    return out

def pad_note(user: str, pid: str, text: str, author: str = "user") -> dict:
    """Context about a pad - from you (what a block is for, why it stays) or from the assistant (what it moved where, what it is unsure of)."""
    r = {"id": _new_id(), "t": _now(), "kind": "note", "author": author, "text": text.strip()}
    _append(_pad_p(user, pid, ".notes.jsonl"), r)
    return r

def pad_propose(user: str, pid: str, action: str, block: str, target: str = "", replacement: str = "", reason: str = "", author: str = "huginn") -> dict:
    """A proposed change to one block of a pad, applied only when accepted:
    move - the block becomes a capture on thread `target` and leaves the pad; delete - the block leaves the pad;
    reduce - the block is replaced by `replacement` (the original goes to thread `target` as a capture when one is given)."""
    if action not in ("move", "delete", "reduce"): raise ValueError(f"unknown proposal {action}")
    r = {"id": _new_id(), "t": _now(), "kind": "proposal", "author": author, "action": action, "block": block, "target": slug(target) if target else "", "replacement": replacement, "reason": reason, "status": "pending"}
    _append(_pad_p(user, pid, ".notes.jsonl"), r)
    return r

def pad_answer(user: str, pid: str, prop_id: str, accept: bool, reply: str = "", author: str = "user") -> str:
    """Accept (apply the change - the pad's history keeps the version before it) or decline with a reply the assistant reads next time.
    A block that no longer appears exactly once in the pad is not applied; the proposal is marked stale."""
    p = next((r for r in pad_notes(user, pid) if r["id"] == prop_id and r["kind"] == "proposal"), None)
    if not p or p["status"] != "pending": raise ValueError("no pending proposal with that id")
    with _LOCKS[user]:
        text, meta, status = pad_text(user, pid), _pad_meta(user, pid), "declined"
        if accept and text.count(p["block"]) != 1: status = "stale"
        elif accept:
            if p["target"] and p["action"] != "delete": capture(user, p["block"], source=f"""pad:{pid}""", threads=[p["target"]], author=author)
            _snapshot(user, pid)
            _pad_p(user, pid, ".txt").write_text(text.replace(p["block"], p["replacement"] if p["action"] == "reduce" else "", 1), encoding="utf-8")
            meta.update(updated=_now(), version=meta["version"] + 1, editor="")
            _pad_put(user, meta)
            _journal(user, f"""pad_{p["action"]}""", pid, "L0", author, proposal=prop_id)
            status = "accepted"
        _append(_pad_p(user, pid, ".notes.jsonl"), {"id": _new_id(), "t": _now(), "kind": "answer", "to": prop_id, "status": status, "reply": reply.strip(), "author": author})
    return status

# --- Search ---

def search(user: str, q: str) -> dict:
    """Case-insensitive text match over captures and pages."""
    ql = q.strip().lower()
    if not ql: return {"entries": [], "pages": []}
    return {"entries": [e for e in entries(user) if ql in e["text"].lower()], "pages": [t for t in threads(user) if ql in t["title"].lower() or ql in page(user, t["slug"])["body"].lower()]}

# --- Capture surfaces ---

async def context(request: Request) -> dict:
    """Where the person was: the portal tab open at capture time (the portal keeps it per login)."""
    nav = await ENV["get_state"](request, scope="user", namespace="_nav") or {}
    tab = (nav.get("tabs") or {}).get(nav.get("active", ""), {})
    return {"tab": tab.get("label", ""), "path": tab.get("path", "")}

def bridge_slot(user) -> str:
    """Capture box in the Input Bridge row. Plain form post (works without JS); htmx keeps the page in place; Alt+M opens the bar and focuses the box."""
    if not user: return ""
    return """<form id="mn-cap" class="row grow" action="/tool/muninn/capture" method="post" hx-post="/tool/muninn/capture" hx-target="#mn-cap-status" hx-swap="innerHTML" hx-on::after-request="if(event.detail.successful) this.reset()" style="flex-wrap:nowrap;padding:0 .3rem;margin:0">
                   <button type="button" class="btn-icon" title="Pads (Alt+P)" hx-get="/tool/muninn/bp" hx-target="#accessibility_toolbar" hx-swap="afterbegin" hx-on::before-request="if (document.getElementById('mnb-panel')) { mnbClose(); event.preventDefault(); }">&#x1F4DD;</button>
                   <input name="text" class="module-select grow" style="margin:0" placeholder="Muninn (Alt+M): anything - #thread | &gt; next | ? question | tried: ..." autocomplete="off" required>
                   <input type="hidden" name="source" value="bridge"><span id="mn-cap-status" class="status-label" style="white-space:nowrap"></span>
               </form>
               <script>document.addEventListener('keydown', function(e) { if (!e.altKey || e.key.toLowerCase() !== 'm') return; e.preventDefault(); var bar = document.getElementById('accessibility_toolbar'), btn = document.getElementById('btn-accessibility_toolbar'); if (bar && btn && !bar.classList.contains('active')) btn.click(); setTimeout(function() { var i = document.querySelector('#mn-cap [name=text]'); if (i) i.focus(); }, 60); });
                       document.addEventListener('keydown', function(e) { if (!e.altKey || e.key.toLowerCase() !== 'p') return; e.preventDefault(); var b = document.querySelector('#mn-cap .btn-icon'); if (b) htmx.trigger(b, 'click'); });
                       /* The pad panel lives inside the bottom (Input Bridge) toolbar, which grows to hold it - the page above shrinks instead of being covered, so side bars stay reachable */
                       window.mnbOpen = function() { var b = document.getElementById('accessibility_toolbar'); if (!b) return; if (!b.classList.contains('active')) document.getElementById('btn-accessibility_toolbar').click(); if (!b.dataset.mnbPrev) b.dataset.mnbPrev = b.dataset.size || '3rem'; b.dataset.size = 'min(60vh, 34rem)'; updateLayout(b.closest('[data-shell]')); };
                       window.mnbClose = function() { var p = document.getElementById('mnb-panel'), b = document.getElementById('accessibility_toolbar'); if (p) p.remove(); if (b && b.dataset.mnbPrev) { b.dataset.size = b.dataset.mnbPrev; delete b.dataset.mnbPrev; updateLayout(b.closest('[data-shell]')); } };</script>
               <style>
                   #mnb-panel { flex:1; min-height:0; display:flex; flex-direction:column; gap:.2rem; padding:.3rem; }
                   #accessibility_toolbar:has(#mnb-panel) > .toolbar-internal { flex:0 0 auto; }   /* the panel takes the grown height; the bridge row keeps its own */
                   #mnb-panel textarea { flex:1; min-height:0; max-height:none; resize:none; font-family:var(--font-mono); font-variant-ligatures:none; font-feature-settings:"liga" 0, "calt" 0; }
               </style>"""

# --- Bridge pad panel (a pad editor that opens from the Input Bridge on any page - one tab on a phone) ---

async def _bp_pid(request, pid: str = "") -> str:
    """The pad to show: the one asked for, else the last one used from the bridge, else the newest open pad, else a new one."""
    user, ids = request.state.user.username, [m["id"] for m in pads(request.state.user.username, "open")]
    last = await ENV["get_state"](request, scope="user", namespace="muninn", key="bridge_pad")
    pid = pid if pid in ids else last if last in ids else ids[0] if ids else pad_new(user)["id"]
    await ENV["set_state"](request, pid, scope="user", namespace="muninn", key="bridge_pad")
    return pid

def _bp_html(user: str, pid: str, note: str = "") -> str:
    p = pad(user, pid)
    opts = "".join(f"""<option value="{m["id"]}"{" selected" if m["id"] == pid else ""}>{escape(m["title"])}</option>""" for m in pads(user, "open"))
    return f"""<div id="mnb-panel">
                   <div class="row" style="flex-wrap:nowrap">
                       <select name="pid" class="module-select grow" style="margin:0" hx-get="/tool/muninn/bp" hx-target="#mnb-panel" hx-swap="outerHTML" hx-trigger="change">{opts}</select>
                       <button type="button" class="btn-icon" title="New pad" hx-post="/tool/muninn/bp_new" hx-target="#mnb-panel" hx-swap="outerHTML">+</button>
                       <button type="button" class="btn-icon" title="Close the panel (the pad stays open)" onclick="mnbClose()">&#x2715;</button>
                   </div>
                   <form id="mnb-form" class="node-form grow" style="min-height:0" hx-post="/tool/muninn/bp_save" hx-target="#mnb-meta" hx-swap="innerHTML">
                       <input type="hidden" name="pid" value="{pid}"><input type="hidden" name="editor" value="{secrets.token_hex(4)}">
                       <textarea name="text" class="cm-input" placeholder="Anything - it stays in this pad until it has been moved somewhere or you know it is not needed." hx-post="/tool/muninn/bp_save" hx-target="#mnb-meta" hx-swap="innerHTML" hx-trigger="keyup changed delay:1500ms, blur" hx-include="#mnb-form">{escape(p["text"])}</textarea>
                       <div class="row"><span id="mnb-meta" class="row grow"><input type="hidden" name="version" value="{p["version"]}"><span class="status-label">{escape(note) or "saved " + p["updated"][5:16].replace("T", " ")}</span></span><button type="submit" class="ui-btn">Save</button></div>
                   </form>
                   <script>mnbOpen()</script>
               </div>"""

@router.get("/bp")
async def bp_route(request: Request, pid: str = ""): return HTMLResponse(_bp_html(request.state.user.username, await _bp_pid(request, pid)))

@router.post("/bp_new")
async def bp_new_route(request: Request): return HTMLResponse(_bp_html(request.state.user.username, await _bp_pid(request, pad_new(request.state.user.username)["id"])))

@router.post("/bp_save")
async def bp_save_route(request: Request, pid: str = Form(...), text: str = Form(""), version: int = Form(0), editor: str = Form("")):
    """Saves the bridge editor. On a conflict the whole panel is replaced by the copy that now holds the typed text (pad_save never overwrites a changed pad)."""
    user = request.state.user.username
    r = pad_save(user, pid, text, version, editor=editor)
    if r["conflict"]:
        await _bp_pid(request, r["conflict"]["id"])
        return HTMLResponse(_bp_html(user, r["conflict"]["id"], "This pad changed elsewhere - your text continues in this copy"), headers={"HX-Retarget": "#mnb-panel", "HX-Reswap": "outerHTML"})
    return HTMLResponse(f"""<input type="hidden" name="version" value="{r["meta"]["version"]}"><span class="status-label">saved {r["meta"]["updated"][5:16].replace("T", " ")}</span>""")

def _saved_note(e: dict) -> str: return " ".join(["&#x2713; saved", *("#" + t for t in e["threads"]), *([f"""({len(e["next"])} next)"""] if e["next"] else [])])

@router.post("/capture")
async def capture_route(request: Request, text: str = Form(...), source: str = Form("form"), thread: str = Form("")):
    e = capture(request.state.user.username, text, source=source, ctx=await context(request), threads=[thread] if thread else None)
    if request.headers.get("HX-Request"): return HTMLResponse(_saved_note(e))
    return RedirectResponse(request.headers.get("referer") or "/", status_code=303)

@router.post("/share")
async def share_route(request: Request, title: str = Form(""), text: str = Form(""), url: str = Form("")):
    """PWA share target (static/manifest.json share_target): anything shared from another app on the phone becomes a capture."""
    e = capture(request.state.user.username, "\n".join(x for x in (title, text, url) if x.strip()), source="share", refs=[url] if url.strip() else None)
    return HTMLResponse(f"""<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="2;url=/"><body style="font-family:sans-serif;background:#020408;color:#ddd;padding:2rem">{_saved_note(e)} - back to the portal in a moment. <a href="/" style="color:#00d4ff">Go now</a></body>""")

from tools.muninn import huginn   # the assistant (Huginn) works through the functions above; imported last because it imports this module