"""tools/muninn/projects.py - projects shared by users (people and AIs alike): state, issues, decisions, goals and guides as plain files, read and changed through per-user masks.
A project is a folder under data/_tools/muninn/projects/<slug>/.
  _project.json   {"name", "about", "owner", "statuses"?, "masks": {username: {"read": [globs], "write": [globs], "how": "direct" | "propose", "direct": [globs]}}}
A user is a user: masks can name any portal username directly (e.g. "tessa", "alice") as well as older "ai:<acct>" / "agent:<profile>" labels. Tool/pipeline runs never impersonate the project owner; they act strictly under their own account's mask, intersected with the starter's permissions."""
import io, re, json, time, shutil, fnmatch, zipfile
from pathlib import Path
from tools.muninn import muninn as MN

ROOT = Path("./data/_tools/muninn/projects")
PORTAL_DATA = Path("./data")
STATUSES = ["open", "built", "test", "proposal", "done"]
def statuses(slug: str) -> list: return [str(x).lower() for x in _meta(MN.slug(slug)).get("statuses") or []] or STATUSES
_SKIP = (".git", ".muninn")

def init(): ROOT.mkdir(parents=True, exist_ok=True)

# --- Projects and masks (pure user-to-user sharing) ---

def _meta(slug: str) -> dict: return json.loads(p.read_text()) if (p := ROOT / slug / "_project.json").exists() else {"name": slug, "about": "", "owner": "", "masks": {}}
def _dir(slug: str) -> Path: return ROOT / MN.slug(slug)
def _name(who) -> str: return " for ".join(who) if isinstance(who, tuple) else who

def _mask_of(m: dict, who: str) -> dict:
    """Looks up who's mask in _project.json: exact username first, then falls back between plain '<acct>' and 'ai:<acct>' so both pure-user and existing masks match cleanly."""
    masks = m.get("masks") or {}
    if who in masks: return masks[who]
    if ":" not in who and f"ai:{who}" in masks: return masks[f"ai:{who}"]
    if who.startswith("ai:") and who[3:] in masks: return masks[who[3:]]
    return {}

def exists(slug: str) -> bool:
    return (_dir(slug) / "_project.json").exists()

def _may(slug: str, who, what: str, rel: str) -> bool:
    if isinstance(who, tuple): return all(_may(slug, w, what, rel) for w in who)
    if not exists(slug): return False
    m = _meta(slug)
    if not m.get("owner") or who == m["owner"]: return True
    return any(fnmatch.fnmatch(rel, g) for g in (_mask_of(m, who).get(what) or []))

def how(slug: str, who, rel: str = "") -> str:
    if isinstance(who, tuple): return "direct" if all(how(slug, w, rel) == "direct" for w in who) else "propose"
    if not exists(slug): return "propose"
    m = _meta(slug)
    if not m.get("owner") or who == m["owner"]: return "direct"
    mask = _mask_of(m, who)
    return "direct" if mask.get("how") == "direct" or (rel and any(fnmatch.fnmatch(rel, g) for g in mask.get("direct") or [])) else "propose"

def _guard_actor(slug: str, actor: str):
    """Tool/pipeline runs act under their own user account, never impersonating a project's owner."""
    if not actor or not str(actor).strip(): raise PermissionError("a project tool run must name its own user account")
    if slug and (owner := _meta(slug).get("owner")) and actor == owner:
        raise PermissionError(f"a project tool run cannot act as the project owner ({owner}); act as the assistant's own portal account")

def projects(who) -> list:
    out = []
    for d in sorted(x for x in ROOT.iterdir() if x.is_dir()) if ROOT.exists() else []:
        if seen := files(d.name, who): out.append({"slug": d.name, **{k: _meta(d.name).get(k, "") for k in ("name", "about", "owner")}, "files": len(seen)})
    return out

def files(slug: str, who) -> list:
    d = _dir(slug)
    return [r for f in sorted(d.rglob("*")) if f.is_file() and not set(f.relative_to(d).parts) & set(_SKIP) and _may(slug, who, "read", r := f.relative_to(d).as_posix())]

def _path(slug: str, rel: str) -> Path:
    p = (_dir(slug) / rel).resolve()
    if _dir(slug).resolve() not in p.parents or set(Path(rel).parts) & set(_SKIP): raise ValueError(f"not a file of this project: {rel}")
    return p

def read(slug: str, rel: str, who) -> str:
    if not _may(slug, who, "read", rel): raise PermissionError(f"{_name(who)} may not read {rel}")
    return _path(slug, rel).read_text(encoding="utf-8")

# --- Changing files ---

def _journal(slug: str, **rec):
    (_dir(slug) / ".muninn").mkdir(exist_ok=True)
    with open(_dir(slug) / ".muninn" / "journal.jsonl", "a", encoding="utf-8") as f: f.write(json.dumps({"t": MN._now(), **rec}, ensure_ascii=False) + "\n")

def _write(slug: str, rel: str, text: str, author: str):
    p = _path(slug, rel)
    if p.exists():
        h = _dir(slug) / ".muninn" / "history" / rel
        h.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, h / f"""{len(list(h.iterdir())) + 1}{p.suffix}""")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    _journal(slug, op="write", file=rel, author=author)


# --- Staged New-Project Creation Proposals (Stakes Rule: owner approves before project is created) ---

def _pending_path() -> Path: return ROOT / "_pending_projects.jsonl"

def pending_projects(owner: str = "", status: str = "pending") -> list:
    p = _pending_path()
    rows = {r["id"]: r for r in (json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip())} if p.exists() else {}
    return [r for r in rows.values() if (not status or r.get("status") == status) and (not owner or r.get("owner") == owner)]

def _clean_rel(rel: str) -> str:
    r = str(rel or "").replace("\\", "/").lstrip("/")
    if not r or ".." in Path(r).parts or set(Path(r).parts) & set(_SKIP) or r == "_project.json":
        raise ValueError(f"invalid project file path: {rel}")
    return r

def propose_new(slug: str, name: str, about: str, who, why: str = "", init_files: dict = None, statuses_list: list = None) -> dict:
    """Proposes creating a brand-new Muninn project owned by the starter/owner, with the actor's user mask and optional initial files staged for one-click owner approval."""
    s = MN.slug(slug or name)
    if not s: raise ValueError("project slug or name is required")
    if exists(s): raise FileExistsError(f"project {s!r} already exists — use project_propose to propose files inside it")
    actor, owner = (who[0], who[1]) if isinstance(who, tuple) else (str(who), "")
    actor_key = actor[3:] if actor.startswith("ai:") else actor
    masks = {actor_key: {"read": ["*"], "write": ["*"], "how": "propose", "direct": ["LOG.md", "*/LOG.md", "*/*/LOG.md"]}}
    cleaned = {_clean_rel(k): str(v) for k, v in (init_files or {}).items()}
    earlier = [r for r in pending_projects("", "pending") if r["slug"] == s and r["by"] == _name(who)]
    merged_files = {**(earlier[-1].get("files") or {}), **cleaned} if earlier else cleaned
    rec = {
        "id": MN._new_id(), "t": MN._now(), "slug": s, "name": name or s, "about": about or "",
        "owner": owner, "actor": actor, "by": _name(who), "masks": masks,
        "statuses": [str(x).lower() for x in (statuses_list or []) if str(x).strip()],
        "files": merged_files, "why": why or f"Create new project {name or s}", "status": "pending",
    }
    ROOT.mkdir(parents=True, exist_ok=True)
    with open(_pending_path(), "a", encoding="utf-8") as f:
        f.write("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in [*({**r, "status": "superseded", "by_newer": rec["id"]} for r in earlier), rec]))
    return {"done": "proposed_project", "id": rec["id"], "slug": s, "owner": owner, "files": sorted(merged_files), "note": "Staged for owner approval in Approvals (Collab left toolbar or Muninn)."}

def answer_new(pid: str, accept: bool, who: str) -> dict:
    """Owner accepts or declines a staged new-project creation proposal (atomically creates _project.json + all bundled initial files on accept)."""
    r = next((x for x in pending_projects("", "") if x["id"] == pid), None)
    if not r: raise KeyError(f"no pending project proposal {pid}")
    if r.get("owner") and who != r["owner"]: raise PermissionError("only the project's owner answers project creation proposals")
    if accept:
        s = new(r["slug"], r["name"], r["about"], r["owner"] or who, r.get("masks"), {"statuses": r["statuses"]} if r.get("statuses") else None)
        for rel, text in (r.get("files") or {}).items():
            _write(s, rel, text, f"""{r["by"]} (accepted by {who})""")
    with open(_pending_path(), "a", encoding="utf-8") as f:
        f.write(json.dumps({**r, "status": "accepted" if accept else "declined", "answered": MN._now()}, ensure_ascii=False) + "\n")
    return {"done": "accepted" if accept else "declined", "slug": r["slug"]}

def all_pending(owner: str = "") -> dict:
    """Unified view of all pending Muninn approvals (both new-project creation proposals and file proposals inside existing projects)."""
    file_props = []
    if ROOT.exists():
        for d in sorted(x for x in ROOT.iterdir() if x.is_dir()):
            if not (d / "_project.json").exists(): continue
            m = _meta(d.name)
            if owner and m.get("owner") and m["owner"] != owner: continue
            for r in proposals(d.name, "pending"):
                file_props.append({"slug": d.name, "project_name": m.get("name") or d.name, **r})
    return {"new_projects": pending_projects(owner, "pending"), "file_proposals": file_props}

def save(slug: str, rel: str, text: str, who, why: str = "") -> dict:
    s = MN.slug(slug)
    if not exists(s):
        # If this actor already has a pending project_create proposal for `slug`, bundle this file into it!
        pend = [r for r in pending_projects("", "pending") if r["slug"] == s and r["by"] == _name(who)]
        if pend:
            cur = pend[-1]
            return propose_new(s, cur["name"], cur["about"], who, why or cur.get("why", ""), init_files={_clean_rel(rel): text}, statuses_list=cur.get("statuses"))
        raise FileNotFoundError(f"project {s!r} does not exist yet — call project_create first to propose creating it")
    if not _may(s, who, "write", rel): raise PermissionError(f"{_name(who)} may not change {rel}")
    if rel == "_project.json" and _meta(slug).get("owner") and who != _meta(slug)["owner"]: raise PermissionError("only the project's owner changes who may see and change what (_project.json)")
    if how(slug, who, rel) == "direct":
        _write(slug, rel, text, _name(who))
        return {"done": "written"}
    rec = {"id": MN._new_id(), "t": MN._now(), "file": rel, "text": text, "why": why, "by": _name(who), "status": "pending"}
    earlier = [r for r in proposals(slug) if r["file"] == rel and r["by"] == _name(who)]
    (_dir(slug) / ".muninn").mkdir(exist_ok=True)
    with open(_dir(slug) / ".muninn" / "proposals.jsonl", "a", encoding="utf-8") as f: f.write("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in [*({**r, "status": "superseded", "by_newer": rec["id"]} for r in earlier), rec]))
    return {"done": "proposed", "id": rec["id"], **({"replaces": [r["id"] for r in earlier]} if earlier else {})}

def _base_text(slug: str, rel: str, who) -> str:
    mine = [r for r in proposals(slug) if r["file"] == rel and r["by"] == _name(who)]
    return mine[-1]["text"] if mine else read(slug, rel, who)

def proposals(slug: str, status: str = "pending") -> list:
    p = _dir(slug) / ".muninn" / "proposals.jsonl"
    rows = {r["id"]: r for r in (json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip())} if p.exists() else {}
    return [r for r in rows.values() if not status or r["status"] == status]

def answer(slug: str, pid: str, accept: bool, who: str) -> dict:
    if who != _meta(slug).get("owner", who): raise PermissionError("only the project's owner answers proposals")
    r = next(x for x in proposals(slug, "") if x["id"] == pid)
    if accept: _write(slug, r["file"], r["text"], f"""{r["by"]} (accepted by {who})""")
    with open(_dir(slug) / ".muninn" / "proposals.jsonl", "a", encoding="utf-8") as f: f.write(json.dumps({**r, "status": "accepted" if accept else "declined", "answered": MN._now()}, ensure_ascii=False) + "\n")
    return {"done": "accepted" if accept else "declined"}

# --- Issues ---

_ROW = re.compile(r"^\|\s*([A-Z]+-\d+)\s*\|")
def _cells(line: str) -> list: return [c.strip() for c in line.strip().strip("|").split("|")]

def issues(slug: str, who) -> list:
    out = []
    for rel in [f for f in files(slug, who) if f.endswith(".md")]:
        head = []
        for line in _base_text(slug, rel, who).splitlines():
            if line.startswith("|") and not _ROW.match(line) and not set(line) <= set("|-: "): head = [h.lower() for h in _cells(line)]
            elif _ROW.match(line) and "status" in head: out.append({"id": _ROW.match(line)[1], "file": rel, "cells": dict(zip(head, _cells(line)))})
    return out

def set_cell(slug: str, iid: str, column: str, value: str, who) -> dict:
    it = next(i for i in issues(slug, who) if i["id"] == iid)
    lines, head = _base_text(slug, it["file"], who).splitlines(), []
    for n, line in enumerate(lines):
        if line.startswith("|") and not _ROW.match(line) and not set(line) <= set("|-: "): head = [h.lower() for h in _cells(line)]
        if _ROW.match(line) and _ROW.match(line)[1] == iid:
            cells = _cells(line)
            cells[head.index(column.lower())] = value.replace("|", "/")
            lines[n] = "| " + " | ".join(cells) + " |"
    return save(slug, it["file"], "\n".join(lines) + "\n", who, f"{iid}: {column} = {value}")

def issue_add(slug: str, rel: str, cells: dict, who) -> dict:
    lines, head, last, ids = _base_text(slug, rel, who).splitlines(), [], None, []
    for n, line in enumerate(lines):
        if line.startswith("|") and not _ROW.match(line) and not set(line) <= set("|-: "): head = [h.lower() for h in _cells(line)]
        if _ROW.match(line) and "status" in head: last, ids = n, [*ids, _ROW.match(line)[1]]
    if last is None: raise ValueError(f"{rel} has no issue table yet")
    pre, num = ids[-1].split("-")[0], max(int(i.split("-")[1]) for i in ids) + 1
    width = len(ids[-1].split("-")[1])
    iid, given = f"{pre}-{num:0{width}d}", {str(k).lower(): str(v).replace("|", "/").replace("\n", " ") for k, v in cells.items()}
    row = [iid if i == 0 else given.get(h, "open" if h == "status" else "") for i, h in enumerate(head)]
    lines.insert(last + 1, "| " + " | ".join(row) + " |")
    return {**save(slug, rel, "\n".join(lines) + "\n", who, f"""new issue {iid}: {given.get("title") or given.get(head[1] if len(head) > 1 else "", "")}"""), "id": iid}

def search(slug: str, text: str, who, most: int = 60) -> list:
    t, out = text.lower(), []
    for rel in files(slug, who):
        try: lines = read(slug, rel, who).splitlines()
        except UnicodeDecodeError: continue
        out += [{"file": rel, "line": n, "text": l[:300]} for n, l in enumerate(lines, 1) if t in l.lower()]
        if len(out) >= most: break
    return out[:most]

# --- Collaboration bridge (optional Aviary step & toolset; pure user-to-user masks) ---

CALLS = {"list": "the projects it may see (and any pending new-project proposals)", "create": "propose creating a brand-new Muninn project owned by the user (with optional initial files, staged for owner approval)", "files": "a project's files it may read", "read": "one file's text", "search": "lines holding a text", "issues": "the issue rows", "propose": "a changed or new file (proposed unless mask allows direct; also attaches files to a pending new project)", "issue_status": "an issue's status changed", "issue_add": "a new issue row in a file's issue table"}

async def step(config: dict, inputs: dict, ctx) -> dict:
    from tools.aviary import plan as AP
    actor, a = str(config.get("as") or "agent:local"), AP.render(config.get("args") or {}, inputs)
    call, slug = config["call"], MN.slug(str(a.get("project") or "")) if a.get("project") else ""
    _guard_actor(slug, actor)
    who = (actor, str(ctx.run.meta.get("owner") or ""))
    if call not in CALLS: raise ValueError(f"""no project call {call}; the calls are: {", ".join(CALLS)}""")
    if call == "list": out = [{k: p[k] for k in ("slug", "name", "about")} for p in projects(who) if actor != p.get("owner")]
    elif call == "create": out = propose_new(slug or a.get("name", ""), a.get("name", ""), a.get("about", ""), who, a.get("why", ""), a.get("files") if isinstance(a.get("files"), dict) else json.loads(a.get("files") or "{}") if a.get("files") else None)
    elif call == "files": out = files(slug, who)
    elif call == "read": out = read(slug, a["file"], who)
    elif call == "search": out = search(slug, a["text"], who)
    elif call == "issues": out = [{"id": i["id"], "file": i["file"], **i["cells"]} for i in issues(slug, who) if not a.get("status") or i["cells"].get("status", "").strip("* ").lower() == str(a["status"]).lower()]
    elif call == "propose": out = save(slug, a["file"], a["text"], who, a.get("why", ""))
    elif call == "issue_add": out = issue_add(slug, a["file"], a["columns"] if isinstance(a.get("columns"), dict) else json.loads(a.get("columns") or "{}"), who)
    else: out = set_cell(slug, a["id"], "status", a["status"], who) if a["status"] in statuses(slug) else {"done": "refused", "why": f"""status is one of {", ".join(statuses(slug))}"""}
    ctx.run.note("project", step=ctx.step["id"], call=call, project=slug, who=_name(who))
    return {config.get("give", "result"): out}

class ProjectTools:
    """Toolset over Muninn projects: acts under the assistant's own user account, intersected with the starter's permissions, never impersonating a project owner."""
    def __init__(self, cfg, ctx):
        self.actor = str(cfg.get("as") or "agent:local")
        _guard_actor("", self.actor)
        self.who, self.only = (self.actor, str(ctx.run.meta.get("owner") or "")), cfg["projects"] if isinstance(cfg["projects"], list) else None
    def _slug(self, a: dict) -> str:
        s = MN.slug(str(a.get("project") or ""))
        if self.only is not None and s not in self.only: raise PermissionError(f"""this run works on {", ".join(self.only)}, not {s}""")
        _guard_actor(s, self.actor)
        return s
    async def open(self) -> str: return f"""Projects (Muninn): shared owner projects read and changed through your user mask; proposals wait for owner approval in Approvals. Start with project_list (an empty list means Muninn is accessible and has no projects yet — call project_create to propose a new project with optional initial files, or follow up with project_propose). Acting as {self.who[0]} (bounded by {self.who[1] or "nobody"})."""
    async def tools(self) -> list: return self.catalog({})
    @staticmethod
    def catalog(cfg: dict) -> list:
        t = lambda name, desc, props, ro: {"name": name, "description": desc, "inputSchema": {"type": "object", "properties": {k: {"type": "string", "description": d} for k, d in props.items()}, "required": [k for k in props if k not in ("status", "why", "about", "files")]}, "annotations": {"readOnlyHint": ro}}
        P_ = {"project": "its short name, as project_list gives it"}
        return [t("project_list", CALLS["list"], {}, True),
                t("project_create", CALLS["create"], {"project": "short slug, e.g. projects", "name": "display name, e.g. Projects", "about": "short description", "files": "optional JSON object mapping relative file paths to initial text content, e.g. {\"OVERVIEW.md\": \"# Overview\"}", "why": "one or two sentences for the owner"}, False), t("project_files", CALLS["files"], P_, True), t("project_read", CALLS["read"], {**P_, "file": "path inside the project"}, True), t("project_search", CALLS["search"], {**P_, "text": "text to find"}, True),
                t("project_issues", CALLS["issues"], {**P_, "status": "only this status; empty for all"}, True), t("project_propose", CALLS["propose"], {**P_, "file": "path inside the project", "text": "the whole new text", "why": "one or two sentences for the owner"}, False),
                t("project_issue_status", CALLS["issue_status"], {**P_, "id": "issue id, like I-03", "status": "new status"}, False), t("project_issue_add", CALLS["issue_add"], {**P_, "file": "the file holding the issue table", "columns": "JSON object of the row's columns by header name"}, False)]
    async def call(self, name, a):
        w = self.who
        if name == "project_list":
            live = [{k: p[k] for k in ("slug", "name", "about")} for p in projects(w) if self.actor != p.get("owner") and (self.only is None or p["slug"] in self.only)]
            pend = [{"slug": r["slug"], "name": r["name"], "about": r["about"], "status": "pending_approval", "files": sorted(r.get("files") or {})} for r in pending_projects(w[1], "pending") if r["by"] == _name(w)]
            return True, json.dumps(live + pend, ensure_ascii=False)
        if name == "project_create":
            init_f = None
            if a.get("files"):
                try: init_f = a["files"] if isinstance(a["files"], dict) else json.loads(a["files"])
                except json.JSONDecodeError as e: return False, f"files must be a JSON object mapping path->content: {e}"
            return True, json.dumps(propose_new(self._slug(a), str(a.get("name") or a.get("project") or ""), str(a.get("about") or ""), w, str(a.get("why") or ""), init_f), ensure_ascii=False)
        if name == "project_files": return True, "\n".join(files(self._slug(a), w)) or "(nothing it may read)"
        if name == "project_read": return True, read(self._slug(a), a["file"], w)
        if name == "project_search": return True, "\n".join(f"""{h["file"]}:{h["line"]}: {h["text"]}""" for h in search(self._slug(a), a["text"], w)) or "(no lines)"
        if name == "project_issues": return True, json.dumps([{"id": i["id"], "file": i["file"], **i["cells"]} for i in issues(self._slug(a), w) if not a.get("status") or i["cells"].get("status", "").strip("* ").lower() == str(a["status"]).lower()], ensure_ascii=False)
        if name == "project_propose": return True, json.dumps(save(self._slug(a), a["file"], a["text"], w, a.get("why", "")))
        if name == "project_issue_add":
            try: cols = json.loads(a["columns"]) if isinstance(a["columns"], str) else a["columns"]
            except json.JSONDecodeError as e: return False, f"columns is not a JSON object: {e}"
            return True, json.dumps(issue_add(self._slug(a), a["file"], cols, w))
        s = self._slug(a)
        if a["status"] not in statuses(s): return False, f"""status is one of {", ".join(statuses(s))}"""
        return True, json.dumps(set_cell(s, a["id"], "status", a["status"], w))
    async def close(self, status) -> dict: return {}

def new(slug: str, name: str, about: str, owner: str, masks: dict = None, more: dict = None) -> str:
    d = _dir(slug)
    if d.exists(): raise FileExistsError(f"a project {d.name} exists already")
    d.mkdir(parents=True)
    (d / "_project.json").write_text(json.dumps({**(more or {}), "name": name or d.name, "about": about, "owner": owner, "masks": masks or {}}, indent=1, ensure_ascii=False))
    _journal(d.name, op="new", file="_project.json", author=owner)
    return d.name

def delete_project(slug: str, who: str) -> dict:
    """Owner-only permanent deletion of a Muninn project folder."""
    s = MN.slug(slug)
    if not exists(s): raise FileNotFoundError(f"project {s!r} not found")
    m = _meta(s)
    if m.get("owner") and who != m["owner"]: raise PermissionError("only the project's owner deletes a project")
    shutil.rmtree(_dir(s))
    return {"deleted": s}

def delete_file(slug: str, rel: str, who: str) -> dict:
    """Owner-only deletion of one file in a project (previous copy backed up in .muninn/history/)."""
    s = MN.slug(slug)
    m = _meta(s)
    if m.get("owner") and who != m["owner"]: raise PermissionError("only the project's owner deletes project files directly")
    clean = _clean_rel(rel)
    p = _path(s, clean)
    if not p.exists(): raise FileNotFoundError(f"{clean} not found")
    h = _dir(s) / ".muninn" / "history" / clean
    h.mkdir(parents=True, exist_ok=True)
    shutil.copy2(p, h / f"{len(list(h.iterdir())) + 1}{p.suffix}")
    p.unlink()
    _journal(s, op="delete", file=clean, author=who)
    return {"deleted": clean}

def placed(slug: str, who) -> list:
    return [{"file": r, "to": r, "state": "missing" if not (PORTAL_DATA.parent / r).exists() else "same" if (PORTAL_DATA.parent / r).read_bytes() == _path(slug, r).read_bytes() else "differs"} for r in files(slug, who) if r.startswith("data/")]

def put_in_place(slug: str, rel: str, who, replace: bool = False) -> dict:
    if not rel.startswith("data/") or not _may(slug, who, "read", rel): raise PermissionError(f"{_name(who)} may not place {rel}")
    to = PORTAL_DATA.parent / rel
    if to.exists() and not replace: return {"done": "exists", "note": "a file is there already; compare, then replace if you mean to"}
    if to.exists():
        k = _dir(slug) / ".muninn" / "replaced" / time.strftime("%Y%m%d-%H%M%S") / rel
        k.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(to, k)
    to.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(_path(slug, rel), to)
    _journal(slug, op="placed", file=rel, author=_name(who), replaced=bool(replace))
    return {"done": "placed"}

def export(slug: str, who) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for rel in files(slug, who): z.write(_path(slug, rel), rel)
        z.writestr("_export.json", json.dumps({"project": slug, "through": _name(who), "t": MN._now()}))
    return buf.getvalue()

def import_preview(slug: str, data: bytes, who) -> list:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return [{"file": n, "state": "refused" if not _may(slug, who, "write", n) else "new" if not (_dir(slug) / n).exists() else "same" if (_dir(slug) / n).read_bytes() == z.read(n) else "changed"} for n in z.namelist() if not n.endswith("/") and n != "_export.json"]

def new_from(data: bytes, owner: str, slug: str = "") -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as z: m = json.loads(z.read("_project.json")) if "_project.json" in z.namelist() else {}
    s = new(slug or m.get("slug") or m.get("name") or "project", m.get("name", ""), m.get("about", ""), owner, m.get("masks"), {k: v for k, v in m.items() if k not in ("name", "about", "owner", "masks", "slug")})
    import_apply(s, data, owner, [n for n in zipfile.ZipFile(io.BytesIO(data)).namelist() if n != "_project.json"])
    return s

def import_apply(slug: str, data: bytes, who, only: list = None) -> list:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return [{**r, **save(slug, r["file"], z.read(r["file"]).decode("utf-8"), who, "import")} for r in import_preview(slug, data, who) if r["state"] in ("new", "changed") and (only is None or r["file"] in only)]

