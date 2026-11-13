"""tools/muninn/projects.py - projects shared by people and AIs: state, issues, decisions, goals and guides as plain files, read and changed through masks.
A project is a folder under data/_tools/muninn/projects/<slug>/ - typically the checkout of a private repository kept in sync by Dev Studio (so the files travel by git like code).
  _project.json   {"name", "about", "owner", "masks": {who: {"read": [globs], "write": [globs], "how": "direct" | "propose"}}}
                  who: a portal user name, or "agent:<profile>" for an AI (a local model's profile, "agent:claude" for an outside one). The owner sees and changes everything; anyone else sees only what a mask gives them.
  <any>.md / .json      the project's files, in whatever folders it has (context/, data/, claude/ ...)
  data/...        files laid out as the portal's own data/ - "put in place" copies one to the same path in the portal (never over an existing file without asking)
  .muninn/history/<file>/<n>   every earlier version of a file changed here; .muninn/proposals.jsonl what an AI proposed and the answer; .muninn/journal.jsonl who changed what, when
Issues are the rows of a Markdown table whose first column is an id (I-nn) and that has a Status column: they are read and their status changed in place, so the file stays the one source.
Export gives a zip of what one mask sees; import takes such a zip back, writing only what the importer may write, each replaced file kept first."""
import io, re, json, time, shutil, fnmatch, zipfile
from pathlib import Path
from tools.muninn import muninn as MN

ROOT = Path("./data/_tools/muninn/projects")
PORTAL_DATA = Path("./data")
STATUSES = ["open", "built", "test", "proposal", "done"]
_SKIP = (".git", ".muninn")

def init():
    ROOT.mkdir(parents=True, exist_ok=True)

# --- Projects and masks ---

def _meta(slug: str) -> dict: return json.loads(p.read_text()) if (p := ROOT / slug / "_project.json").exists() else {"name": slug, "about": "", "owner": "", "masks": {}}
def _dir(slug: str) -> Path: return ROOT / MN.slug(slug)

def _may(slug: str, who: str, what: str, rel: str) -> bool:
    """Whether who may read or write one file of the project. The owner (and anyone, while a project names no owner) may do everything."""
    m = _meta(slug)
    if not m.get("owner") or who == m["owner"]: return True
    return any(fnmatch.fnmatch(rel, g) for g in (m.get("masks", {}).get(who, {}).get(what) or []))

def how(slug: str, who: str) -> str: return "direct" if not _meta(slug).get("owner") or who == _meta(slug)["owner"] else _meta(slug).get("masks", {}).get(who, {}).get("how", "propose")

def projects(who: str) -> list:
    """The projects who sees anything of: {slug, name, about, owner, files (count seen)}."""
    out = []
    for d in sorted(x for x in ROOT.iterdir() if x.is_dir()) if ROOT.exists() else []:
        seen = files(d.name, who)
        if seen: out.append({"slug": d.name, **{k: _meta(d.name).get(k, "") for k in ("name", "about", "owner")}, "files": len(seen)})
    return out

def files(slug: str, who: str) -> list:
    """The project's files who may read, as paths relative to the project."""
    d = _dir(slug)
    return [r for f in sorted(d.rglob("*")) if f.is_file() and not set(f.relative_to(d).parts) & set(_SKIP) and _may(slug, who, "read", r := f.relative_to(d).as_posix())]

def _path(slug: str, rel: str) -> Path:
    p = (_dir(slug) / rel).resolve()
    if _dir(slug).resolve() not in p.parents or set(Path(rel).parts) & set(_SKIP): raise ValueError(f"not a file of this project: {rel}")
    return p

def read(slug: str, rel: str, who: str) -> str:
    if not _may(slug, who, "read", rel): raise PermissionError(f"{who} may not read {rel}")
    return _path(slug, rel).read_text(encoding="utf-8")

# --- Changing files (kept history, journal, proposals) ---

def _journal(slug: str, **rec):
    (_dir(slug) / ".muninn").mkdir(exist_ok=True)
    with open(_dir(slug) / ".muninn" / "journal.jsonl", "a", encoding="utf-8") as f: f.write(json.dumps({"t": MN._now(), **rec}, ensure_ascii=False) + "\n")

def _write(slug: str, rel: str, text: str, author: str):
    """Writes a file, its earlier version kept first."""
    p = _path(slug, rel)
    if p.exists():
        h = _dir(slug) / ".muninn" / "history" / rel
        h.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, h / f"""{len(list(h.iterdir())) + 1}{p.suffix}""")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    _journal(slug, op="write", file=rel, author=author)

def save(slug: str, rel: str, text: str, who: str, why: str = "") -> dict:
    """A file changed by who: written when who may write it directly, kept as a proposal when who may only propose. Answers what happened."""
    if not _may(slug, who, "write", rel): raise PermissionError(f"{who} may not change {rel}")
    if how(slug, who) == "direct":
        _write(slug, rel, text, who)
        return {"done": "written"}
    rec = {"id": MN._new_id(), "t": MN._now(), "file": rel, "text": text, "why": why, "by": who, "status": "pending"}
    (_dir(slug) / ".muninn").mkdir(exist_ok=True)
    with open(_dir(slug) / ".muninn" / "proposals.jsonl", "a", encoding="utf-8") as f: f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return {"done": "proposed", "id": rec["id"]}

def proposals(slug: str, status: str = "pending") -> list:
    p = _dir(slug) / ".muninn" / "proposals.jsonl"
    rows = {r["id"]: r for r in (json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip())} if p.exists() else {}   # a later line for the same id is its answer
    return [r for r in rows.values() if not status or r["status"] == status]

def answer(slug: str, pid: str, accept: bool, who: str) -> dict:
    """The owner's answer to a proposal: accepted, it is written (the file's earlier version kept)."""
    if who != _meta(slug).get("owner", who): raise PermissionError("only the project's owner answers proposals")
    r = next(x for x in proposals(slug, "") if x["id"] == pid)
    if accept: _write(slug, r["file"], r["text"], f"""{r["by"]} (accepted by {who})""")
    with open(_dir(slug) / ".muninn" / "proposals.jsonl", "a", encoding="utf-8") as f: f.write(json.dumps({**r, "status": "accepted" if accept else "declined", "answered": MN._now()}, ensure_ascii=False) + "\n")
    return {"done": "accepted" if accept else "declined"}

# --- Issues (rows of Markdown tables, changed in place) ---

_ROW = re.compile(r"^\|\s*([A-Z]+-\d+)\s*\|")

def _cells(line: str) -> list: return [c.strip() for c in line.strip().strip("|").split("|")]

def issues(slug: str, who: str) -> list:
    """Every issue row of every Markdown file who may read: {id, file, cells: {column: value}}. Columns come from the table's header line."""
    out = []
    for rel in [f for f in files(slug, who) if f.endswith(".md")]:
        head = []
        for line in read(slug, rel, who).splitlines():
            if line.startswith("|") and not _ROW.match(line) and not set(line) <= set("|-: "): head = [h.lower() for h in _cells(line)]
            elif _ROW.match(line) and "status" in head: out.append({"id": _ROW.match(line)[1], "file": rel, "cells": dict(zip(head, _cells(line)))})
    return out

def set_cell(slug: str, iid: str, column: str, value: str, who: str) -> dict:
    """One cell of an issue row changed in place (its status, where it is handled)."""
    it = next(i for i in issues(slug, who) if i["id"] == iid)
    lines, head = read(slug, it["file"], who).splitlines(), []
    for n, line in enumerate(lines):
        if line.startswith("|") and not _ROW.match(line) and not set(line) <= set("|-: "): head = [h.lower() for h in _cells(line)]
        if _ROW.match(line) and _ROW.match(line)[1] == iid:
            cells = _cells(line)
            cells[head.index(column.lower())] = value.replace("|", "/")
            lines[n] = "| " + " | ".join(cells) + " |"
    return save(slug, it["file"], "\n".join(lines) + "\n", who, f"{iid}: {column} = {value}")

# --- Files laid out as the portal's data/ ---

def placed(slug: str, who: str) -> list:
    """The project's data/... files and where they stand in the portal: missing (can be put in place), same, or differs."""
    return [{"file": r, "to": r, "state": "missing" if not (PORTAL_DATA.parent / r).exists() else "same" if (PORTAL_DATA.parent / r).read_bytes() == _path(slug, r).read_bytes() else "differs"} for r in files(slug, who) if r.startswith("data/")]

def put_in_place(slug: str, rel: str, who: str, replace: bool = False) -> dict:
    """A data/... file copied to the same path in the portal. An existing one is replaced only when asked, and kept first beside the project (.muninn/replaced/)."""
    if not rel.startswith("data/") or not _may(slug, who, "read", rel): raise PermissionError(f"{who} may not place {rel}")
    to = PORTAL_DATA.parent / rel
    if to.exists() and not replace: return {"done": "exists", "note": "a file is there already; compare, then replace if you mean to"}
    if to.exists():
        k = _dir(slug) / ".muninn" / "replaced" / time.strftime("%Y%m%d-%H%M%S") / rel
        k.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(to, k)
    to.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(_path(slug, rel), to)
    _journal(slug, op="placed", file=rel, author=who, replaced=bool(replace))
    return {"done": "placed"}

# --- Export and import of a masked view ---

def export(slug: str, who: str) -> bytes:
    """A zip of what who sees of the project, with a note of the mask it was made through."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for rel in files(slug, who): z.write(_path(slug, rel), rel)
        z.writestr("_export.json", json.dumps({"project": slug, "through": who, "t": MN._now()}))
    return buf.getvalue()

def import_preview(slug: str, data: bytes, who: str) -> list:
    """What an import would do, file by file: new, changed, same, or refused (not writable by who)."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return [{"file": n, "state": "refused" if not _may(slug, who, "write", n) else "new" if not (_dir(slug) / n).exists() else "same" if (_dir(slug) / n).read_bytes() == z.read(n) else "changed"} for n in z.namelist() if not n.endswith("/") and n != "_export.json"]

def import_apply(slug: str, data: bytes, who: str, only: list = None) -> list:
    """Writes the new and changed files of an import that who may write (only: these of them), each earlier version kept; proposes instead where who may only propose."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return [{**r, **save(slug, r["file"], z.read(r["file"]).decode("utf-8"), who, "import")} for r in import_preview(slug, data, who) if r["state"] in ("new", "changed") and (only is None or r["file"] in only)]
