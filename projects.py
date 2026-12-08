"""tools/muninn/projects.py - project file helpers and masks over Portal Server's user and common spaces.

Ownership & permission boundaries:
  - Personal projects (data/_users/<owner>/projects/<slug>/, ref "<owner>/<slug>"):
    Owned solely by <owner>. Opening a personal project as active focus in Collab grants read-only visibility to that Collab space's collaborator while focused. All changes by non-owners are proposed for owner acceptance (unless the owner explicitly adds direct globs in _project.json).
  - Common projects (data/_common/projects/<slug>/, ref "common/<slug>"):
    Owned by the portal admin (server owner); NOT owned by Muninn - any module may read/edit files here within the user's scope.
    Default for human portal users: open read + direct edit/create/move/delete (restrictable by admin via masks).
    Default for AI accounts: read + propose (requires admin approval; admin may open up to direct or revoke).
  - Legacy read fallback: data/_tools/muninn/projects/<slug>/ (ref "legacy/<slug>"; migrate_legacy() moves cleanly).
  - Operational staging log: data/_tools/muninn/_pending_projects.jsonl."""
import io, re, json, time, shutil, fnmatch, zipfile
from pathlib import Path
from tools.muninn import muninn as MN

PORTAL_DATA = Path("./data")
USERS_ROOT = PORTAL_DATA / "_users"
COMMON_ROOT = PORTAL_DATA / "_common" / "projects"
LEGACY_ROOT = PORTAL_DATA / "_tools" / "muninn" / "projects"
STATE_DIR = PORTAL_DATA / "_tools" / "muninn"
ROOT = COMMON_ROOT   # alias kept for any caller inspecting module root

STATUSES = ["open", "built", "test", "proposal", "done"]
_SKIP = (".git", ".muninn")

def init():
    COMMON_ROOT.mkdir(parents=True, exist_ok=True)
    USERS_ROOT.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)

# --- Scoped project resolution (<owner>/<slug>, common/<slug>, legacy/<slug>, or plain <slug>) ---

def _clean_user(u: str) -> str:
    s = str(u or "").strip()
    if s.startswith("ai:"): s = s[3:]
    s = re.sub(r"[^A-Za-z0-9._-]", "", s)
    return "" if s in ("", ".", "..") else s

def _split_ref(ref: str) -> tuple:
    """Splits a project ref into (ns, leaf_slug). Supports 'joshua/books', 'joshua:books', 'common/house', or plain 'books'."""
    raw = str(ref or "").strip().replace("\\", "/").strip("/")
    if "/" in raw:
        ns, leaf = raw.split("/", 1)
        return _clean_user(ns), MN.slug(leaf.replace("/", "-"))
    if ":" in raw and not raw.startswith(("ai:", "agent:")):
        ns, leaf = raw.split(":", 1)
        return _clean_user(ns), MN.slug(leaf)
    return "", MN.slug(raw)

def _user_projects_dir(user: str) -> Path:
    return USERS_ROOT / _clean_user(user) / "projects"

def _all_project_dirs() -> list:
    """Yields (canonical_ref, scope, path) across all user project folders, common projects, and any legacy folders."""
    out, seen = [], set()
    if USERS_ROOT.exists():
        for udir in sorted(x for x in USERS_ROOT.iterdir() if x.is_dir() and not x.name.startswith(".")):
            pdir = udir / "projects"
            if not pdir.is_dir(): continue
            for d in sorted(x for x in pdir.iterdir() if x.is_dir() and (x / "_project.json").exists()):
                ref = f"{udir.name}/{d.name}"
                if ref not in seen:
                    seen.add(ref)
                    out.append((ref, "user", d))
    if COMMON_ROOT.exists():
        for d in sorted(x for x in COMMON_ROOT.iterdir() if x.is_dir() and (x / "_project.json").exists()):
            ref = f"common/{d.name}"
            if ref not in seen:
                seen.add(ref)
                out.append((ref, "common", d))
    if LEGACY_ROOT.exists():
        for d in sorted(x for x in LEGACY_ROOT.iterdir() if x.is_dir() and (x / "_project.json").exists()):
            ref = f"legacy/{d.name}"
            if ref not in seen:
                seen.add(ref)
                out.append((ref, "legacy", d))
    return out

def _who_users(who) -> list:
    """Ordered portal usernames extracted from who (starter/owner first, then actor) for plain-slug disambiguation."""
    if not who: return []
    raw = [who[1], who[0]] if isinstance(who, tuple) else [who]
    out = []
    for x in raw:
        u = _clean_user(str(x))
        if u and u not in out and not str(x).startswith("agent:"): out.append(u)
    return out

def _resolve(ref: str, who=None) -> tuple:
    """Resolves ref to (canonical_ref, Path). Existing projects are found across user/common/legacy roots cleanly."""
    ns, leaf = _split_ref(ref)
    if not leaf: return "", COMMON_ROOT / "_invalid_"
    if ns == "common": return f"common/{leaf}", COMMON_ROOT / leaf
    if ns == "legacy": return f"legacy/{leaf}", LEGACY_ROOT / leaf
    if ns: return f"{ns}/{leaf}", _user_projects_dir(ns) / leaf
    # Plain slug: check caller's user space first, then common, then any other user's project, then legacy
    for u in _who_users(who):
        p = _user_projects_dir(u) / leaf
        if (p / "_project.json").exists(): return f"{u}/{leaf}", p
    if (COMMON_ROOT / leaf / "_project.json").exists(): return f"common/{leaf}", COMMON_ROOT / leaf
    if USERS_ROOT.exists():
        for udir in sorted(x for x in USERS_ROOT.iterdir() if x.is_dir() and not x.name.startswith(".")):
            p = udir / "projects" / leaf
            if (p / "_project.json").exists():
                return f"{udir.name}/{leaf}", p
    if (LEGACY_ROOT / leaf / "_project.json").exists(): return f"legacy/{leaf}", LEGACY_ROOT / leaf
    # Not yet on disk: default target path for checks
    us = _who_users(who)
    return (f"{us[0]}/{leaf}", _user_projects_dir(us[0]) / leaf) if us else (f"common/{leaf}", COMMON_ROOT / leaf)

def _dir(slug: str, who=None) -> Path: return _resolve(slug, who)[1]
def _canon(slug: str, who=None) -> str: return _resolve(slug, who)[0]
def _name(who) -> str: return " for ".join(who) if isinstance(who, tuple) else who

def _rel_data_path(d: Path) -> str:
    try: return d.resolve().relative_to(PORTAL_DATA.resolve()).as_posix()
    except Exception: return d.as_posix()

def _meta(slug: str, who=None) -> dict:
    ref, d = _resolve(slug, who)
    p = d / "_project.json"
    if not p.exists(): return {"name": slug, "about": "", "owner": "", "scope": "common" if ref.startswith("common/") else "user", "masks": {}}
    m = json.loads(p.read_text(encoding="utf-8"))
    if "scope" not in m:
        m["scope"] = "common" if ref.startswith("common/") else ("legacy" if ref.startswith("legacy/") else "user")
    return m

def statuses(slug: str, who=None) -> list: return [str(x).lower() for x in _meta(slug, who).get("statuses") or []] or STATUSES

# Live in-memory Collab focus read grants: (owner_user, face_id) -> {"acct": collaborator, "ref": canonical_ref}
# Opening a personal project in a Collab space automatically grants read-only access to the collaborator while focused.
COLLAB_FOCUS: dict = {}

def set_collab_focus(owner: str, face_id: str, collaborator: str, ref: str = ""):
    """Registers or clears ephemeral Collab-focus read visibility for `collaborator` on `owner`'s focused project."""
    key = (_clean_user(owner), str(face_id or ""))
    if not ref or not collaborator:
        COLLAB_FOCUS.pop(key, None)
        return
    COLLAB_FOCUS[key] = {"acct": _clean_user(collaborator), "ref": _canon(ref, owner)}

def has_collab_focus(slug: str, collaborator: str, who=None) -> bool:
    """True if this project's owner currently has it loaded as active focus in Collab with `collaborator`."""
    ref = _canon(slug, who)
    m = _meta(ref, who)
    u = _clean_user(collaborator)
    owner = _clean_user(m.get("owner") or "")
    if not (u and ref): return False
    return any(v.get("ref") == ref and v.get("acct") == u and (not owner or k[0] == owner) for k, v in COLLAB_FOCUS.items())

def _scope_svc() -> dict:
    try: return (getattr(MN, "ENV", None) or {}).get("services", {}).get("scope") or {}
    except Exception: return {}

def _is_admin_user(who_str: str) -> bool:
    s = str(who_str or "")
    if not s or s.startswith(("ai:", "agent:")): return False
    sc = _scope_svc()
    if sc and "admin" in sc:
        try: return bool(sc["admin"](s))
        except Exception: pass
    return False

def _is_ai_user(who_str: str) -> bool:
    s = str(who_str or "")
    if s.startswith(("ai:", "agent:")): return True
    u = _clean_user(s)
    if not u: return False
    sc = _scope_svc()
    if sc and "kind" in sc:
        try: return sc["kind"](u) == "ai"
        except Exception: pass
    return False

def _scope_of(ref: str, m: dict = None) -> str:
    if ref.startswith("common/"): return "common"
    if ref.startswith("legacy/"): return "legacy"
    return (m or {}).get("scope") or "user"

def _is_governor(ref: str, m: dict, who_str: str) -> bool:
    """Who governs a project (accepts proposals, manages masks, deletes project):
    - Personal project: solely its owner (<user>).
    - Common project: portal admin (server owner)."""
    sc = _scope_of(ref, m)
    if sc == "common":
        return _is_admin_user(who_str) or (bool(m.get("owner")) and who_str == m["owner"]) or (not m.get("owner") and not _scope_svc())
    return (not m.get("owner")) or (who_str == m["owner"])

def _has_explicit_mask(m: dict, who: str) -> bool:
    masks = m.get("masks") or {}
    if who in masks: return True
    if ":" not in who and f"ai:{who}" in masks: return True
    if who.startswith("ai:") and who[3:] in masks: return True
    return False

def _mask_of(m: dict, who: str) -> dict:
    """Looks up who's explicit mask in _project.json: exact username first, then falls back between plain '<acct>' and 'ai:<acct>'."""
    masks = m.get("masks") or {}
    if who in masks: return masks[who]
    if ":" not in who and f"ai:{who}" in masks: return masks[f"ai:{who}"]
    if who.startswith("ai:") and who[3:] in masks: return masks[who[3:]]
    return {}

MASK_PRESETS = {
    "none": None,
    "see": {"read": ["*"], "write": [], "how": "propose"},
    "take part": {"read": ["*"], "write": ["*"], "how": "propose"},
    "organize": {"read": ["*"], "write": ["*"], "how": "direct"},
}

def mask_level(slug: str, target_user: str, who=None) -> str:
    """Returns a user's effective collaborator level ('owner' | 'none' | 'see' | 'take part' | 'organize' | 'custom') from _project.json + space defaults."""
    ref = _canon(slug, who)
    m = _meta(ref, who)
    sc = _scope_of(ref, m)
    u = _clean_user(target_user)
    if not u: return "none"
    if sc == "user" and m.get("owner") and u == m["owner"]: return "owner"
    if sc == "common" and _is_admin_user(u): return "owner"
    if _has_explicit_mask(m, u):
        mk = _mask_of(m, u)
        r, w, h = list(mk.get("read") or []), list(mk.get("write") or []), mk.get("how", "propose")
        if not r and not w: return "none"
        if r == ["*"] and not w: return "see"
        if r == ["*"] and w == ["*"] and h == "direct": return "organize"
        if r == ["*"] and w == ["*"] and h == "propose": return "take part"
        return "custom"
    # No explicit mask: apply space default
    if sc == "common":
        return "take part" if _is_ai_user(u) else "organize"
    return "none"

def set_mask(slug: str, target_user: str, level: str, who: str) -> dict:
    """Owner/admin update of any portal user's collaborator mask (pure user-to-user: identical for people, PAs, and AI accounts)."""
    ref, d = _resolve(slug, who)
    if not (d / "_project.json").exists(): raise FileNotFoundError(f"project {ref!r} not found")
    m = _meta(ref, who)
    sc = _scope_of(ref, m)
    if not _is_governor(ref, m, who): raise PermissionError("only the project's owner (or portal admin for common projects) changes collaborator permissions")
    u = _clean_user(target_user)
    if not u: raise ValueError("collaborator username is required")
    if sc == "user" and m.get("owner") and u == m["owner"]: raise ValueError("cannot set a mask for the project's own owner")
    lvl = str(level or "none").strip().lower()
    if lvl == "custom": return {"slug": ref, "user": u, "level": mask_level(ref, u, who)}
    if lvl not in MASK_PRESETS: raise ValueError(f"level must be one of {', '.join(MASK_PRESETS)}")
    masks = dict(m.get("masks") or {})
    masks.pop(f"ai:{u}", None)
    if lvl == "none":
        if sc == "common":
            # Common projects default open (humans) / read+propose (AI), so explicit revoke stores an empty deny mask
            masks[u] = {"read": [], "write": [], "how": "propose"}
        else:
            masks.pop(u, None)
    else:
        masks[u] = dict(MASK_PRESETS[lvl])
    m["masks"] = masks
    _write(ref, "_project.json", json.dumps(m, indent=1, ensure_ascii=False), who, who=who)
    return {"slug": ref, "user": u, "level": lvl}

def update_meta(slug: str, who: str, name: str = None, about: str = None) -> dict:
    """Owner/admin update of project display name and description in _project.json."""
    ref, d = _resolve(slug, who)
    if not (d / "_project.json").exists(): raise FileNotFoundError(f"project {ref!r} not found")
    m = _meta(ref, who)
    if not _is_governor(ref, m, who): raise PermissionError("only the project's owner (or portal admin for common projects) changes project details")
    if name is not None and str(name).strip(): m["name"] = str(name).strip()
    if about is not None: m["about"] = str(about).strip()
    _write(ref, "_project.json", json.dumps(m, indent=1, ensure_ascii=False), who, who=who)
    return m

def exists(slug: str, who=None) -> bool:
    return (_dir(slug, who) / "_project.json").exists()

def _may(slug: str, who, what: str, rel: str) -> bool:
    if isinstance(who, tuple): return all(_may(slug, w, what, rel) for w in who)
    if not exists(slug, who): return False
    ref = _canon(slug, who)
    m = _meta(ref, who)
    sc = _scope_of(ref, m)
    if sc == "common":
        if _is_admin_user(who): return True
        if rel == "_project.json": return what == "read"
        if _has_explicit_mask(m, who):
            return any(fnmatch.fnmatch(rel, g) for g in (_mask_of(m, who).get(what) or []))
        if "*" in (m.get("masks") or {}):
            return any(fnmatch.fnmatch(rel, g) for g in (m["masks"]["*"].get(what) or []))
        # Common defaults: humans open for read/write; AI read + propose (governed by how())
        return True
    # Personal / legacy project: owned solely by m["owner"]
    if not m.get("owner") or who == m["owner"]: return True
    if _has_explicit_mask(m, who) and any(fnmatch.fnmatch(rel, g) for g in (_mask_of(m, who).get(what) or [])):
        return True
    if what == "read" and rel != "_project.json" and has_collab_focus(ref, who, who=who):
        return True
    return False

def how(slug: str, who, rel: str = "") -> str:
    if isinstance(who, tuple): return "direct" if all(how(slug, w, rel) == "direct" for w in who) else "propose"
    if not exists(slug, who): return "propose"
    ref = _canon(slug, who)
    m = _meta(ref, who)
    sc = _scope_of(ref, m)
    if sc == "common":
        if _is_admin_user(who): return "direct"
        if _has_explicit_mask(m, who):
            mk = _mask_of(m, who)
            return "direct" if mk.get("how") == "direct" or (rel and any(fnmatch.fnmatch(rel, g) for g in mk.get("direct") or [])) else "propose"
        if "*" in (m.get("masks") or {}):
            mk = m["masks"]["*"]
            return "direct" if mk.get("how") == "direct" or (rel and any(fnmatch.fnmatch(rel, g) for g in mk.get("direct") or [])) else "propose"
        # Common defaults: human users direct edit; AI accounts propose (requires admin approval unless opened up)
        return "propose" if _is_ai_user(who) else "direct"
    # Personal / legacy project: owner writes directly; non-owners propose for owner acceptance (unless explicit direct glob)
    if not m.get("owner") or who == m["owner"]: return "direct"
    mask = _mask_of(m, who)
    return "direct" if mask.get("how") == "direct" or (rel and any(fnmatch.fnmatch(rel, g) for g in mask.get("direct") or [])) else "propose"

def _guard_actor(slug: str, actor: str, who=None):
    """Tool/pipeline runs act under their own user account, never impersonating a project's owner."""
    if not actor or not str(actor).strip(): raise PermissionError("a project tool run must name its own user account")
    if slug and exists(slug, who) and (owner := _meta(slug, who).get("owner")) and actor == owner:
        raise PermissionError(f"a project tool run cannot act as the project owner ({owner}); act as the assistant's own portal account")

def _can_see_project(ref: str, scope: str, who) -> bool:
    if isinstance(who, tuple): return all(_can_see_project(ref, scope, w) for w in who)
    m = _meta(ref, who)
    if scope == "common":
        if _is_admin_user(who): return True
        if _has_explicit_mask(m, who): return bool(_mask_of(m, who).get("read"))
        return True
    if not m.get("owner") or who == m["owner"]: return True
    if _has_explicit_mask(m, who) and bool(_mask_of(m, who).get("read")): return True
    return has_collab_focus(ref, who, who=who)

def projects(who) -> list:
    out = []
    for ref, scope, d in _all_project_dirs():
        if not _can_see_project(ref, scope, who): continue
        seen = files(ref, who)
        m = _meta(ref, who)
        out.append({
            "slug": ref,
            "leaf": d.name,
            "scope": scope,
            "path": _rel_data_path(d),
            **{k: m.get(k, "") for k in ("name", "about", "owner")},
            "files": len(seen),
        })
    return out

def files(slug: str, who) -> list:
    ref, d = _resolve(slug, who)
    if not (d / "_project.json").exists(): return []
    return [r for f in sorted(d.rglob("*")) if f.is_file() and not set(f.relative_to(d).parts) & set(_SKIP) and _may(ref, who, "read", r := f.relative_to(d).as_posix())]

def _path(slug: str, rel: str, who=None) -> Path:
    d = _dir(slug, who)
    p = (d / rel).resolve()
    if d.resolve() not in p.parents or set(Path(rel).parts) & set(_SKIP): raise ValueError(f"not a file of this project: {rel}")
    return p

def read(slug: str, rel: str, who) -> str:
    ref = _canon(slug, who)
    if not _may(ref, who, "read", rel): raise PermissionError(f"{_name(who)} may not read {rel}")
    return _path(ref, rel, who).read_text(encoding="utf-8")

# --- Changing files ---

def _journal(slug: str, who=None, **rec):
    d = _dir(slug, who)
    (d / ".muninn").mkdir(exist_ok=True)
    with open(d / ".muninn" / "journal.jsonl", "a", encoding="utf-8") as f: f.write(json.dumps({"t": MN._now(), **rec}, ensure_ascii=False) + "\n")

def _write(slug: str, rel: str, text: str, author: str, who=None):
    ref, d = _resolve(slug, who)
    p = _path(ref, rel, who)
    if p.exists():
        h = d / ".muninn" / "history" / rel
        h.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, h / f"""{len(list(h.iterdir())) + 1}{p.suffix}""")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    _journal(ref, who, op="write", file=rel, author=author)

# --- Staged New-Project Creation Proposals (operational queue under data/_tools/muninn/) ---

def _pending_path() -> Path: return STATE_DIR / "_pending_projects.jsonl"

def _pending_files() -> list:
    ps = [_pending_path()]
    leg = LEGACY_ROOT / "_pending_projects.jsonl"
    if leg.exists() and leg.resolve() != _pending_path().resolve(): ps.insert(0, leg)
    return [p for p in ps if p.exists()]

def pending_projects(owner: str = "", status: str = "pending") -> list:
    rows = {}
    for p in _pending_files():
        for l in p.read_text(encoding="utf-8").splitlines():
            if l.strip():
                r = json.loads(l)
                rows[r["id"]] = r
    return [r for r in rows.values() if (not status or r.get("status") == status) and (not owner or r.get("owner") == owner)]

def _clean_rel(rel: str) -> str:
    r = str(rel or "").replace("\\", "/").lstrip("/")
    if not r or ".." in Path(r).parts or set(Path(r).parts) & set(_SKIP) or r == "_project.json":
        raise ValueError(f"invalid project file path: {rel}")
    return r

def propose_new(slug: str, name: str, about: str, who, why: str = "", init_files: dict = None, statuses_list: list = None, scope: str = "user") -> dict:
    """Proposes creating a brand-new Muninn project in the owner's personal space (_users/<owner>/projects/<slug>/) or common space (_common/projects/<slug>/), staged for owner approval."""
    ns, leaf = _split_ref(slug or name)
    if not leaf: raise ValueError("project slug or name is required")
    actor, owner = (who[0], who[1]) if isinstance(who, tuple) else (str(who), "")
    eff_scope = "common" if (str(scope or "").strip().lower() == "common" or ns == "common" or not owner) else "user"
    target_owner = "" if eff_scope == "common" else (ns if ns and ns == owner else owner)
    ref = f"common/{leaf}" if eff_scope == "common" else f"{_clean_user(target_owner)}/{leaf}"
    if exists(ref, who): raise FileExistsError(f"project {ref!r} already exists - use project_propose to propose files inside it")
    actor_key = actor[3:] if actor.startswith("ai:") else actor
    masks = {actor_key: {"read": ["*"], "write": ["*"], "how": "propose"}}
    cleaned = {_clean_rel(k): str(v) for k, v in (init_files or {}).items()}
    earlier = [r for r in pending_projects("", "pending") if r["slug"] in (ref, leaf) and r["by"] == _name(who)]
    merged_files = {**(earlier[-1].get("files") or {}), **cleaned} if earlier else cleaned
    rec = {
        "id": MN._new_id(), "t": MN._now(), "slug": ref, "leaf": leaf, "scope": eff_scope,
        "name": name or leaf, "about": about or "",
        "owner": owner, "actor": actor, "by": _name(who), "masks": masks,
        "statuses": [str(x).lower() for x in (statuses_list or []) if str(x).strip()],
        "files": merged_files, "why": why or f"Create new {eff_scope} project {name or leaf}", "status": "pending",
    }
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(_pending_path(), "a", encoding="utf-8") as f:
        f.write("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in [*({**r, "status": "superseded", "by_newer": rec["id"]} for r in earlier), rec]))
    target_hint = f"_common/projects/{leaf}" if eff_scope == "common" else f"_users/{_clean_user(owner)}/projects/{leaf}"
    return {"done": "proposed_project", "id": rec["id"], "slug": ref, "scope": eff_scope, "path": target_hint, "owner": owner, "files": sorted(merged_files), "note": "Staged for owner approval in Approvals (Collab left toolbar or Muninn)."}

def answer_new(pid: str, accept: bool, who: str) -> dict:
    """Owner accepts or declines a staged new-project creation proposal (atomically creates _project.json + all bundled initial files in _users/<owner>/projects/ or _common/projects/)."""
    r = next((x for x in pending_projects("", "") if x["id"] == pid), None)
    if not r: raise KeyError(f"no pending project proposal {pid}")
    scope_chk = r.get("scope") or ("common" if str(r["slug"]).startswith("common/") else "user")
    if scope_chk == "common":
        if not _is_admin_user(who) and (r.get("owner") and who != r["owner"]): raise PermissionError("only a portal admin approves new common-space projects")
    elif r.get("owner") and who != r["owner"]: raise PermissionError("only the project's owner answers project creation proposals")
    created_ref = r["slug"]
    scope = r.get("scope") or ("common" if str(r["slug"]).startswith("common/") else "user")
    if accept:
        leaf = r.get("leaf") or _split_ref(r["slug"])[1]
        created_ref = new(leaf, r["name"], r["about"], r["owner"] or who, r.get("masks"), {"statuses": r["statuses"]} if r.get("statuses") else None, scope=scope)
        for rel, text in (r.get("files") or {}).items():
            _write(created_ref, rel, text, f"""{r["by"]} (accepted by {who})""", who=who)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(_pending_path(), "a", encoding="utf-8") as f:
        f.write(json.dumps({**r, "slug": created_ref, "status": "accepted" if accept else "declined", "answered": MN._now()}, ensure_ascii=False) + "\n")
    return {"done": "accepted" if accept else "declined", "slug": created_ref, "scope": scope}

def all_pending(owner: str = "") -> dict:
    """Unified view of all pending Muninn approvals (both new-project creation proposals and file proposals inside existing projects across user, common, and legacy spaces)."""
    file_props = []
    for ref, scope, d in _all_project_dirs():
        m = _meta(ref)
        if owner and m.get("owner") and m["owner"] != owner: continue
        for r in proposals(ref, "pending"):
            file_props.append({"slug": ref, "scope": scope, "project_name": m.get("name") or d.name, **r})
    return {"new_projects": pending_projects(owner, "pending"), "file_proposals": file_props}

def save(slug: str, rel: str, text: str, who, why: str = "") -> dict:
    ref, d = _resolve(slug, who)
    if not (d / "_project.json").exists():
        ns, leaf = _split_ref(slug)
        pend = [r for r in pending_projects("", "pending") if (r["slug"] in (ref, leaf) or r.get("leaf") == leaf) and r["by"] == _name(who)]
        if pend:
            cur = pend[-1]
            return propose_new(cur["slug"], cur["name"], cur["about"], who, why or cur.get("why", ""), init_files={_clean_rel(rel): text}, statuses_list=cur.get("statuses"), scope=cur.get("scope", "user"))
        raise FileNotFoundError(f"project {ref!r} does not exist yet - call project_create first to propose creating it")
    if not _may(ref, who, "write", rel): raise PermissionError(f"{_name(who)} may not change {rel}")
    if rel == "_project.json" and _meta(ref, who).get("owner") and who != _meta(ref, who)["owner"]: raise PermissionError("only the project's owner changes who may see and change what (_project.json)")
    if how(ref, who, rel) == "direct":
        _write(ref, rel, text, _name(who), who=who)
        return {"done": "written"}
    rec = {"id": MN._new_id(), "t": MN._now(), "file": rel, "text": text, "why": why, "by": _name(who), "status": "pending"}
    earlier = [r for r in proposals(ref, who=who) if r["file"] == rel and r["by"] == _name(who)]
    (d / ".muninn").mkdir(exist_ok=True)
    with open(d / ".muninn" / "proposals.jsonl", "a", encoding="utf-8") as f: f.write("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in [*({**r, "status": "superseded", "by_newer": rec["id"]} for r in earlier), rec]))
    return {"done": "proposed", "id": rec["id"], **({"replaces": [r["id"] for r in earlier]} if earlier else {})}

def _base_text(slug: str, rel: str, who) -> str:
    ref = _canon(slug, who)
    mine = [r for r in proposals(ref, who=who) if r["file"] == rel and r["by"] == _name(who)]
    return mine[-1]["text"] if mine else read(ref, rel, who)

def proposals(slug: str, status: str = "pending", who=None) -> list:
    p = _dir(slug, who) / ".muninn" / "proposals.jsonl"
    rows = {r["id"]: r for r in (json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip())} if p.exists() else {}
    return [r for r in rows.values() if not status or r["status"] == status]

def answer(slug: str, pid: str, accept: bool, who: str) -> dict:
    ref, d = _resolve(slug, who)
    m = _meta(ref, who)
    if not _is_governor(ref, m, who): raise PermissionError("only the project's owner (or portal admin for common projects) answers proposals")
    r = next(x for x in proposals(ref, "", who=who) if x["id"] == pid)
    if accept: _write(ref, r["file"], r["text"], f"""{r["by"]} (accepted by {who})""", who=who)
    with open(d / ".muninn" / "proposals.jsonl", "a", encoding="utf-8") as f: f.write(json.dumps({**r, "status": "accepted" if accept else "declined", "answered": MN._now()}, ensure_ascii=False) + "\n")
    return {"done": "accepted" if accept else "declined"}

# --- Issues ---

_ROW = re.compile(r"^\|\s*([A-Z]+-\d+)\s*\|")
def _cells(line: str) -> list: return [c.strip() for c in line.strip().strip("|").split("|")]

def issues(slug: str, who) -> list:
    ref, out = _canon(slug, who), []
    for rel in [f for f in files(ref, who) if f.endswith(".md")]:
        head = []
        for line in _base_text(ref, rel, who).splitlines():
            if line.startswith("|") and not _ROW.match(line) and not set(line) <= set("|-: "): head = [h.lower() for h in _cells(line)]
            elif _ROW.match(line) and "status" in head: out.append({"id": _ROW.match(line)[1], "file": rel, "cells": dict(zip(head, _cells(line)))})
    return out

def set_cell(slug: str, iid: str, column: str, value: str, who) -> dict:
    ref = _canon(slug, who)
    it = next(i for i in issues(ref, who) if i["id"] == iid)
    lines, head = _base_text(ref, it["file"], who).splitlines(), []
    for n, line in enumerate(lines):
        if line.startswith("|") and not _ROW.match(line) and not set(line) <= set("|-: "): head = [h.lower() for h in _cells(line)]
        if _ROW.match(line) and _ROW.match(line)[1] == iid:
            cells = _cells(line)
            cells[head.index(column.lower())] = value.replace("|", "/")
            lines[n] = "| " + " | ".join(cells) + " |"
    return save(ref, it["file"], "\n".join(lines) + "\n", who, f"{iid}: {column} = {value}")

def issue_add(slug: str, rel: str, cells: dict, who) -> dict:
    ref = _canon(slug, who)
    lines, head, last, ids = _base_text(ref, rel, who).splitlines(), [], None, []
    for n, line in enumerate(lines):
        if line.startswith("|") and not _ROW.match(line) and not set(line) <= set("|-: "): head = [h.lower() for h in _cells(line)]
        if _ROW.match(line) and "status" in head: last, ids = n, [*ids, _ROW.match(line)[1]]
    if last is None: raise ValueError(f"{rel} has no issue table yet")
    pre, num = ids[-1].split("-")[0], max(int(i.split("-")[1]) for i in ids) + 1
    width = len(ids[-1].split("-")[1])
    iid, given = f"{pre}-{num:0{width}d}", {str(k).lower(): str(v).replace("|", "/").replace("\n", " ") for k, v in cells.items()}
    row = [iid if i == 0 else given.get(h, "open" if h == "status" else "") for i, h in enumerate(head)]
    lines.insert(last + 1, "| " + " | ".join(row) + " |")
    return {**save(ref, rel, "\n".join(lines) + "\n", who, f"""new issue {iid}: {given.get("title") or given.get(head[1] if len(head) > 1 else "", "")}"""), "id": iid}

def search(slug: str, text: str, who, most: int = 60) -> list:
    ref, t, out = _canon(slug, who), text.lower(), []
    for rel in files(ref, who):
        try: lines = read(ref, rel, who).splitlines()
        except UnicodeDecodeError: continue
        out += [{"file": rel, "line": n, "text": l[:300]} for n, l in enumerate(lines, 1) if t in l.lower()]
        if len(out) >= most: break
    return out[:most]

# --- Collaboration bridge (optional Aviary step & toolset; pure user-to-user masks) ---

CALLS = {
    "list": "the projects it may see (user projects under _users/<owner>/projects/ and common projects under _common/projects/, plus pending new-project proposals)",
    "create": "propose creating a brand-new project (personal under _users/<owner>/projects/<slug>/ by default, or scope='common' under _common/projects/<slug>/), staged for owner approval",
    "files": "a project's files it may read",
    "read": "one file's text",
    "search": "lines holding a text",
    "issues": "the issue rows",
    "propose": "a changed or new file (proposed unless mask allows direct; also attaches files to a pending new project)",
    "issue_status": "an issue's status changed",
    "issue_add": "a new issue row in a file's issue table",
}

async def step(config: dict, inputs: dict, ctx) -> dict:
    from tools.aviary import plan as AP
    actor, a = str(config.get("as") or "agent:local"), AP.render(config.get("args") or {}, inputs)
    who = (actor, str(ctx.run.meta.get("owner") or ""))
    call = config["call"]
    slug = str(a.get("project") or "").strip()
    if slug and call != "create": slug = _canon(slug, who)
    _guard_actor(slug, actor, who)
    if call not in CALLS: raise ValueError(f"""no project call {call}; the calls are: {", ".join(CALLS)}""")
    if call == "list": out = [{k: p[k] for k in ("slug", "scope", "owner", "path", "name", "about")} for p in projects(who) if actor != p.get("owner")]
    elif call == "create": out = propose_new(slug or a.get("name", ""), a.get("name", ""), a.get("about", ""), who, a.get("why", ""), a.get("files") if isinstance(a.get("files"), dict) else json.loads(a.get("files") or "{}") if a.get("files") else None, scope=str(a.get("scope") or "user"))
    elif call == "files": out = files(slug, who)
    elif call == "read": out = read(slug, a["file"], who)
    elif call == "search": out = search(slug, a["text"], who)
    elif call == "issues": out = [{"id": i["id"], "file": i["file"], **i["cells"]} for i in issues(slug, who) if not a.get("status") or i["cells"].get("status", "").strip("* ").lower() == str(a["status"]).lower()]
    elif call == "propose": out = save(slug, a["file"], a["text"], who, a.get("why", ""))
    elif call == "issue_add": out = issue_add(slug, a["file"], a["columns"] if isinstance(a.get("columns"), dict) else json.loads(a.get("columns") or "{}"), who)
    else: out = set_cell(slug, a["id"], "status", a["status"], who) if a["status"] in statuses(slug, who) else {"done": "refused", "why": f"""status is one of {", ".join(statuses(slug, who))}"""}
    ctx.run.note("project", step=ctx.step["id"], call=call, project=slug, who=_name(who))
    return {config.get("give", "result"): out}

class ProjectTools:
    """Toolset over Muninn projects: acts under the assistant's own user account, intersected with the starter's permissions, never impersonating a project owner."""
    def __init__(self, cfg, ctx):
        self.actor = str(cfg.get("as") or "agent:local")
        _guard_actor("", self.actor)
        self.who, self.only = (self.actor, str(ctx.run.meta.get("owner") or "")), cfg["projects"] if isinstance(cfg["projects"], list) else None
    def _allowed_only(self, ref: str) -> bool:
        if self.only is None: return True
        _, leaf = _split_ref(ref)
        return ref in self.only or leaf in self.only
    def _slug(self, a: dict, creating: bool = False) -> str:
        raw = str(a.get("project") or "").strip()
        s = raw if creating else _canon(raw, self.who)
        if not self._allowed_only(s): raise PermissionError(f"""this run works on {", ".join(self.only)}, not {s}""")
        if not creating: _guard_actor(s, self.actor, self.who)
        return s
    async def open(self) -> str:
        return f"""Projects (Muninn): user projects live under _users/<owner>/projects/<slug>/ (ref '<owner>/<slug>') and common projects under _common/projects/<slug>/ (ref 'common/<slug>'). Proposals wait for owner approval in Approvals. Start with project_list (an empty list means Muninn is accessible and has no projects yet - call project_create with scope='user' [default, personal] or scope='common' [shared] and optional initial files). Acting as {self.who[0]} (bounded by {self.who[1] or "nobody"})."""
    async def tools(self) -> list: return self.catalog({})
    @staticmethod
    def catalog(cfg: dict) -> list:
        t = lambda name, desc, props, ro: {"name": name, "description": desc, "inputSchema": {"type": "object", "properties": {k: {"type": "string", "description": d} for k, d in props.items()}, "required": [k for k in props if k not in ("status", "why", "about", "files", "scope")]}, "annotations": {"readOnlyHint": ro}}
        P_ = {"project": "project ref as project_list gives it (e.g. joshua/portal-server, common/household, or short slug)"}
        return [
            t("project_list", CALLS["list"], {}, True),
            t("project_create", CALLS["create"], {"project": "short slug, e.g. portal-server or sunken-glass", "name": "display name, e.g. Portal Server", "scope": "'user' (default: owner's personal _users/<owner>/projects/) or 'common' (shared _common/projects/)", "about": "short description", "files": "optional JSON object mapping relative file paths to initial text content, e.g. {\"OVERVIEW.md\": \"# Overview\"}", "why": "one or two sentences for the owner"}, False),
            t("project_files", CALLS["files"], P_, True),
            t("project_read", CALLS["read"], {**P_, "file": "path inside the project"}, True),
            t("project_search", CALLS["search"], {**P_, "text": "text to find"}, True),
            t("project_issues", CALLS["issues"], {**P_, "status": "only this status; empty for all"}, True),
            t("project_propose", CALLS["propose"], {**P_, "file": "path inside the project", "text": "the whole new text", "why": "one or two sentences for the owner"}, False),
            t("project_issue_status", CALLS["issue_status"], {**P_, "id": "issue id, like I-03", "status": "new status"}, False),
            t("project_issue_add", CALLS["issue_add"], {**P_, "file": "the file holding the issue table", "columns": "JSON object of the row's columns by header name"}, False),
        ]
    async def call(self, name, a):
        w = self.who
        if name == "project_list":
            live = [{k: p[k] for k in ("slug", "scope", "owner", "path", "name", "about")} for p in projects(w) if self.actor != p.get("owner") and self._allowed_only(p["slug"])]
            pend = [{"slug": r["slug"], "scope": r.get("scope", "user"), "name": r["name"], "about": r["about"], "status": "pending_approval", "files": sorted(r.get("files") or {})} for r in pending_projects(w[1], "pending") if r["by"] == _name(w)]
            return True, json.dumps(live + pend, ensure_ascii=False)
        if name == "project_create":
            init_f = None
            if a.get("files"):
                try: init_f = a["files"] if isinstance(a["files"], dict) else json.loads(a["files"])
                except json.JSONDecodeError as e: return False, f"files must be a JSON object mapping path->content: {e}"
            return True, json.dumps(propose_new(self._slug(a, creating=True), str(a.get("name") or a.get("project") or ""), str(a.get("about") or ""), w, str(a.get("why") or ""), init_f, scope=str(a.get("scope") or "user")), ensure_ascii=False)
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
        if a["status"] not in statuses(s, w): return False, f"""status is one of {", ".join(statuses(s, w))}"""
        return True, json.dumps(set_cell(s, a["id"], "status", a["status"], w))
    async def close(self, status) -> dict: return {}

def new(slug: str, name: str, about: str, owner: str, masks: dict = None, more: dict = None, scope: str = "user") -> str:
    ns, leaf = _split_ref(slug or name)
    if not leaf: raise ValueError("project slug or name is required")
    eff_scope = "common" if (str(scope or "").strip().lower() == "common" or ns == "common" or not owner) else "user"
    if eff_scope == "common":
        ref, d, rec_owner = f"common/{leaf}", COMMON_ROOT / leaf, ""
    else:
        u = _clean_user(owner)
        ref, d, rec_owner = f"{u}/{leaf}", _user_projects_dir(u) / leaf, owner
    if d.exists(): raise FileExistsError(f"a project {ref} exists already")
    d.mkdir(parents=True)
    (d / "_project.json").write_text(json.dumps({**(more or {}), "name": name or leaf, "about": about, "owner": rec_owner, "scope": eff_scope, "masks": masks or {}}, indent=1, ensure_ascii=False))
    _journal(ref, owner, op="new", file="_project.json", author=owner)
    return ref

def migrate_legacy(slug: str, owner: str, scope: str = "user") -> dict:
    """Moves a legacy project from data/_tools/muninn/projects/<leaf>/ to data/_users/<owner>/projects/<leaf>/ or data/_common/projects/<leaf>/."""
    _, leaf = _split_ref(slug)
    src = LEGACY_ROOT / leaf
    if not (src / "_project.json").exists(): raise FileNotFoundError(f"legacy project {leaf!r} not found")
    m = json.loads((src / "_project.json").read_text(encoding="utf-8"))
    if m.get("owner") and owner != m["owner"]: raise PermissionError("only the project's owner migrates this project")
    eff_scope = "common" if str(scope or "").strip().lower() == "common" else "user"
    dst = COMMON_ROOT / leaf if eff_scope == "common" else _user_projects_dir(owner) / leaf
    ref = f"common/{leaf}" if eff_scope == "common" else f"{_clean_user(owner)}/{leaf}"
    if dst.exists(): raise FileExistsError(f"destination project {ref} already exists")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    m["scope"] = eff_scope
    if eff_scope == "user" and not m.get("owner"): m["owner"] = owner
    (dst / "_project.json").write_text(json.dumps(m, indent=1, ensure_ascii=False), encoding="utf-8")
    _journal(ref, owner, op="migrate", from_path=str(src), to_path=str(dst), author=owner)
    return {"migrated": ref, "scope": eff_scope, "path": _rel_data_path(dst)}

def delete_project(slug: str, who: str) -> dict:
    """Owner-only permanent deletion of a Muninn project folder."""
    ref, d = _resolve(slug, who)
    if not (d / "_project.json").exists(): raise FileNotFoundError(f"project {ref!r} not found")
    m = _meta(ref, who)
    if not _is_governor(ref, m, who): raise PermissionError("only the project's owner (or portal admin for common projects) deletes a project")
    shutil.rmtree(d)
    return {"deleted": ref}

def delete_file(slug: str, rel: str, who: str) -> dict:
    """Owner-only deletion of one file in a project (previous copy backed up in .muninn/history/)."""
    ref, d = _resolve(slug, who)
    m = _meta(ref, who)
    can_del = _is_governor(ref, m, who) or (_scope_of(ref, m) == "common" and _may(ref, who, "write", rel) and how(ref, who, rel) == "direct")
    if not can_del: raise PermissionError("only the project's owner (or users with direct edit access on common projects) deletes files directly")
    clean = _clean_rel(rel)
    p = _path(ref, clean, who)
    if not p.exists(): raise FileNotFoundError(f"{clean} not found")
    h = d / ".muninn" / "history" / clean
    h.mkdir(parents=True, exist_ok=True)
    shutil.copy2(p, h / f"{len(list(h.iterdir())) + 1}{p.suffix}")
    p.unlink()
    _journal(ref, who, op="delete", file=clean, author=who)
    return {"deleted": clean}

def placed(slug: str, who) -> list:
    ref = _canon(slug, who)
    return [{"file": r, "to": r, "state": "missing" if not (PORTAL_DATA.parent / r).exists() else "same" if (PORTAL_DATA.parent / r).read_bytes() == _path(ref, r, who).read_bytes() else "differs"} for r in files(ref, who) if r.startswith("data/")]

def put_in_place(slug: str, rel: str, who, replace: bool = False) -> dict:
    ref, d = _resolve(slug, who)
    if not rel.startswith("data/") or not _may(ref, who, "read", rel): raise PermissionError(f"{_name(who)} may not place {rel}")
    to = PORTAL_DATA.parent / rel
    if to.exists() and not replace: return {"done": "exists", "note": "a file is there already; compare, then replace if you mean to"}
    if to.exists():
        k = d / ".muninn" / "replaced" / time.strftime("%Y%m%d-%H%M%S") / rel
        k.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(to, k)
    to.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(_path(ref, rel, who), to)
    _journal(ref, who, op="placed", file=rel, author=_name(who), replaced=bool(replace))
    return {"done": "placed"}

def export(slug: str, who) -> bytes:
    ref = _canon(slug, who)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for rel in files(ref, who): z.write(_path(ref, rel, who), rel)
        z.writestr("_export.json", json.dumps({"project": ref, "through": _name(who), "t": MN._now()}))
    return buf.getvalue()

def import_preview(slug: str, data: bytes, who) -> list:
    ref, d = _resolve(slug, who)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return [{"file": n, "state": "refused" if not _may(ref, who, "write", n) else "new" if not (d / n).exists() else "same" if (d / n).read_bytes() == z.read(n) else "changed"} for n in z.namelist() if not n.endswith("/") and n != "_export.json"]

def new_from(data: bytes, owner: str, slug: str = "", scope: str = "user") -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as z: m = json.loads(z.read("_project.json")) if "_project.json" in z.namelist() else {}
    s = new(slug or m.get("slug") or m.get("name") or "project", m.get("name", ""), m.get("about", ""), owner, m.get("masks"), {k: v for k, v in m.items() if k not in ("name", "about", "owner", "masks", "slug", "scope")}, scope=scope)
    import_apply(s, data, owner, [n for n in zipfile.ZipFile(io.BytesIO(data)).namelist() if n != "_project.json"])
    return s

def import_apply(slug: str, data: bytes, who, only: list = None) -> list:
    ref = _canon(slug, who)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return [{**r, **save(ref, r["file"], z.read(r["file"]).decode("utf-8"), who, "import")} for r in import_preview(ref, data, who) if r["state"] in ("new", "changed") and (only is None or r["file"] in only)]
