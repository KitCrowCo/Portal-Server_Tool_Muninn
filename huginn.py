# tools/muninn/huginn.py
"""
Huginn - the door through which someone else helps with a person's notes: a secretary, a partner, an AI with an account of its own. Who stands there makes no difference: the same things can be done by hand (the Muninn module) and by tool (NoteTools), and there is no AI in here.
The person whose notes they are (the owner) opens it for one helper at a time (grant), says which part of the notes they see, and for each thing a helper can do whether they do it, only propose it, or not at all (ACTS). stop() closes it at once; what was done stays, with the helper's name on it.
What a helper sees: the captures, next steps and cards of the threads in the scope, notes without a thread when "loose" is set, pads when "pads" is set. Everything else is not shown and cannot be named: work meetings can be arranged without seeing the evening with friends. scope "only": a note is seen when it is in one of these threads (its other threads are not named). scope "all": a note is seen unless it is in one of these threads, whatever other threads it is in.
An AI works through the door only in work its owner started: a run of somebody else's cannot read these notes with it.
Kept with the owner's notes: helpers.json (who, what, since when) and helpers_log.jsonl (what each did, by id: a note's words are never copied there, so destroying a note leaves none behind).
"""
import re, json
from datetime import datetime
from tools.muninn import muninn as MN

PASSES = "huginn"   # the helper name of the scheduled passes (an AI that goes through the notes by itself): opened and narrowed like anyone else
ACTS = {   # what a helper can do -> (label, the ways it can be allowed, how it starts)
    "note": ("Add a note", ("off", "do"), "do"),
    "thread": ("Sort a note into a thread", ("off", "propose", "do"), "propose"),
    "next": ("Add a next step (an appointment is one with a date)", ("off", "propose", "do"), "propose"),
    "date": ("Set or change a date", ("off", "propose", "do"), "propose"),
    "park": ("Set aside until a date", ("off", "propose", "do"), "propose"),
    "done": ("Mark a step done", ("off", "propose", "do"), "propose"),
    "matters": ("Say how much a step matters (your own rating wins)", ("off", "do"), "do"),
    "card": ("Update a thread's card", ("off", "propose", "do"), "propose"),
    "pad": ("Suggest what to move, shorten or delete in a pad", ("off", "propose"), "propose"),
    "moot": ("Point out notes that no longer matter", ("off", "propose"), "propose")}
NEEDS = {"note": ("text",), "thread": ("entry", "thread"), "next": ("text",), "date": ("entry", "index", "date"), "park": ("entry", "index", "date"), "done": ("entry", "index"), "matters": ("entry", "index", "level"), "card": ("thread", "body"), "pad": ("pad", "action", "block"), "moot": ("entry",)}   # what each of them cannot do without

def _path(owner: str): return MN._udir(owner) / "helpers.json"
def _load(owner: str) -> dict: return json.loads(_path(owner).read_text(encoding="utf-8")) if _path(owner).exists() else {"owner": owner, "helpers": {}}
def _save(owner: str, d: dict): _path(owner).write_text(json.dumps(d, indent=1, ensure_ascii=False), encoding="utf-8")

# --- The owner's side ---

def helpers(owner: str) -> dict: return _load(owner)["helpers"]   # helper -> {"scope", "threads", "loose", "pads", "acts", "since", "seen"}

def grant(owner: str, who: str, scope: str = "only", threads: list = (), loose: bool = False, pads: bool = False, acts: dict = None) -> dict:
    """Opens the door for one helper, or changes how far. scope "only": these threads and no others; "all": every thread but these. acts: {act: "off" | "propose" | "do"}, unnamed ones as they start."""
    who, acts = str(who).strip(), acts or {}
    if not who or who == owner: raise ValueError("name somebody else")
    if scope not in ("only", "all"): raise ValueError(f"unknown scope {scope}")
    if bad := [f"{a}: {how}" for a, how in acts.items() if a not in ACTS or how not in ACTS[a][1]]: raise ValueError(f"""not possible: {", ".join(bad)}""")
    d = _load(owner)
    was = d["helpers"].get(who) or {}
    d["helpers"][who] = {"scope": scope, "threads": sorted({MN.slug(t) for t in threads if str(t).strip()}), "loose": bool(loose), "pads": bool(pads), "acts": {a: acts.get(a, start) for a, (_, _, start) in ACTS.items()}, "since": was.get("since") or MN._now(), "seen": was.get("seen", "")}
    _save(owner, d)
    log(owner, owner, "changed" if was else "opened", helper=who)
    return d["helpers"][who]

def stop(owner: str, who: str):
    d = _load(owner)
    if d["helpers"].pop(who, None) is None: return
    _save(owner, d)
    log(owner, owner, "closed", helper=who)

def log(owner: str, who: str, what: str, **kw): MN._append(MN._udir(owner) / "helpers_log.jsonl", {"t": MN._now(), "who": who, "what": what, **kw})
def done_by(owner: str, who: str = "", n: int = 60) -> list: return [r for r in MN._jsonl(MN._udir(owner) / "helpers_log.jsonl") if not who or who in (r["who"], r.get("helper"))][-n:][::-1]

def helps(who: str) -> list:
    """Whose notes somebody helps with."""
    return sorted(d["owner"] for f in MN.DATA_DIR.glob("*/helpers.json") for d in [json.loads(f.read_text(encoding="utf-8"))] if who in d["helpers"])

# --- The helper's side ---

class Door:
    """One helper at one person's notes. Reading gives only what the scope lets through; act() does, proposes or refuses."""
    def __init__(self, owner: str, who: str):
        self.owner, self.who, self.grant = owner, who, helpers(owner).get(who)
        if not self.grant: raise PermissionError(f"{owner} has not asked {who} to help with their notes")

    def has(self, thread: str) -> bool: return (thread in self.grant["threads"]) == (self.grant["scope"] == "only")

    def sees(self, e: dict) -> bool:
        if not e["threads"]: return self.grant["loose"]
        return any(map(self.has, e["threads"])) if self.grant["scope"] == "only" else all(map(self.has, e["threads"]))

    def look(self):
        """Notes when the helper was last here (once every ten minutes at most)."""
        if self.grant["seen"] and (datetime.now() - datetime.fromisoformat(self.grant["seen"])).total_seconds() < 600: return
        d = _load(self.owner)
        if self.who in d["helpers"]: d["helpers"][self.who]["seen"] = self.grant["seen"] = MN._now(); _save(self.owner, d)

    def entries(self, thread: str = "") -> list: return [{**e, "threads": [t for t in e["threads"] if self.has(t)], "text": MN._TAG.sub(lambda m: m[0] if self.has(MN.slug(m[1])) else "", e["text"]).strip()} for e in MN.entries(self.owner, thread) if self.sees(e)] if not thread or self.has(thread) else []
    def open_next(self, thread: str = "") -> list: return [(e, i, n) for e in self.entries(thread) for i, n in enumerate(e["next"]) if i not in e["done"]]
    def signals(self) -> dict: return (lambda seen: {k: v for k, v in MN.signals(self.owner).items() if k.split(":")[0] in seen})({e["id"] for e in self.entries()})
    def threads(self) -> list: return [t for t in MN.threads(self.owner) if self.has(t["slug"])]
    def page(self, thread: str) -> dict:
        if not self.has(MN.slug(thread)): raise PermissionError(f"the thread {thread} is not part of what {self.owner} opened")
        return MN.page(self.owner, thread)
    def pads(self, status: str = "") -> list: return MN.pads(self.owner, status) if self.grant["pads"] else []

    def pending(self) -> list:
        """What this helper proposed and has no answer to yet: {"id", "act", "text"}."""
        steps = {e["id"]: e["next"] for e in self.entries()}
        words = lambda s: f"""{s["step"]["act"]} {s["step"]["value"]}: {steps[s["entry"]][s["step"]["index"]] if s["entry"] in steps else "(not open to you any more)"}""" if s.get("step") else " ".join(x for x in (f"""#{s["thread"]}""" if s["thread"] else "", f"""> {s["next"]}""" if s["next"] else "") if x)
        return [{"id": s["id"], "act": "suggestion", "text": words(s)} for s in MN.suggestions(self.owner) if s["author"] == self.who] + [{"id": r["id"], "act": "card", "text": f"""#{r["slug"]}"""} for r in MN.card_props(self.owner) if r["author"] == self.who] + \
               [{"id": r["id"], "act": "pad", "text": f"""{r["action"]}: {r["block"][:80]}"""} for m in self.pads() for r in MN.pad_notes(self.owner, m["id"]) if r.get("status") == "pending" and r["author"] == self.who] + [{"id": m["id"], "act": "moot", "text": m["why"]} for m in MN.moots(self.owner) if m["author"] == self.who]

    def _entry(self, entry: str) -> dict:
        if e := next((e for e in self.entries() if e["id"] == entry), None): return e
        raise PermissionError(f"no such note in what {self.owner} opened")

    def _step(self, entry: str, index) -> tuple:
        e, i = self._entry(entry), int(index)
        if not 0 <= i < len(e["next"]) or i in e["done"]: raise ValueError("no open next step with that number")
        return e, i

    def _text(self, text: str) -> str:
        """Text to be filed: a #tag in it files it in that thread, so each has to be in the scope."""
        for t in MN._TAG.findall(text): self._thread(t)
        return text

    def _thread(self, thread: str) -> str:
        s = MN.slug(thread)
        if not self.has(s): raise PermissionError(f"the thread {s} is not part of what {self.owner} opened")
        return s

    def act(self, act: str, **a) -> str:
        """Does or proposes one thing and says which. Raises PermissionError for what is not allowed or not in the scope, ValueError for what makes no sense.
        note (text, thread) | thread (entry, thread) | next (text, entry or thread, date) | date (entry, index, date) | park (entry, index, date) | done (entry, index) | matters (entry, index, level, why) | card (thread, body, sources) | pad (pad, action, block, target, replacement) | moot (entry); reason: why, in a few words."""
        if act not in ACTS: raise ValueError(f"unknown: {act}")
        how, me, why = self.grant["acts"].get(act, "off"), {"author": self.who}, str(a.get("reason") or "")[:200]
        if how == "off": raise PermissionError(f"""{self.owner} has not allowed this: {ACTS[act][0]}""")
        if missing := [k for k in NEEDS[act] if str(a.get(k) if a.get(k) is not None else "").strip() == ""]: raise ValueError(f"""{act} needs {" and ".join(missing)}""")
        day = str(a.get("date") or "").strip()[:10]
        if day and not re.fullmatch(r"\d{4}-\d\d-\d\d", day): raise ValueError("a date is written YYYY-MM-DD")
        if day: datetime.fromisoformat(day)
        if act == "note":
            text = self._text(str(a["text"]).strip())
            at = [self._thread(a["thread"])] if a.get("thread") else []
            if not at and not MN._TAG.findall(text) and not self.grant["loose"]: raise ValueError("name the thread it belongs to")
            made = MN.capture(self.owner, text, source="helper", threads=at, **me)["id"]
        elif act == "thread":
            e, s = self._entry(a["entry"]), self._thread(a["thread"])
            made = MN.edit(self.owner, e["id"], "thread_add", thread=s, **me) if how == "do" else MN.suggest(self.owner, e["id"], thread=s, reason=why, **me)
        elif act == "next":
            text = self._text(" ".join(str(a["text"]).replace("|", "/").split()).lstrip("> "))   # one line, one step: "|" separates parts of a note
            if day: text = f"{text} ({day})"
            e, s = self._entry(a["entry"]) if a.get("entry") else None, self._thread(a["thread"]) if a.get("thread") else ""
            if not e and not s: raise ValueError("name the note or the thread it belongs to")
            if how == "propose": made = MN.suggest(self.owner, e["id"] if e else "", thread="" if e else s, next_step=text, reason=why, **me)
            else: made = MN.edit(self.owner, e["id"], "next_add", text=text, **me) if e else MN.capture(self.owner, f"> {text}", source="helper", threads=[s], **me)
        elif act in ("date", "park", "done"):
            e, i = self._step(a["entry"], a["index"])
            made = MN.step_do(self.owner, e["id"], act, i, day, **me) if how == "do" else MN.step_propose(self.owner, e["id"], act, i, day, why, **me)
        elif act == "matters":
            e, i = self._step(a["entry"], a["index"])
            made = MN.signal_set(self.owner, MN.skey(e, i), str(a["level"]), why=str(a.get("why") or why), actionable=a.get("actionable"), **me)
        elif act == "card":
            s, body = self._thread(a["thread"]), str(a["body"]).strip()
            made = MN.save_page(self.owner, s, body, **me) if how == "do" else MN.card_propose(self.owner, s, body, reason=why, sources=[x for x in a.get("sources") or [] if self._entry(x)], **me)
        elif act == "pad":
            if a["pad"] not in {m["id"] for m in self.pads()}: raise PermissionError("no such pad in what was opened")
            if a.get("target") and a["action"] in ("move", "reduce"): self._thread(a["target"])
            made = MN.pad_propose(self.owner, a["pad"], a["action"], str(a["block"]), target=str(a.get("target") or ""), replacement=str(a.get("replacement") or ""), reason=why, **me)
        else: made = MN.moot_propose(self.owner, self._entry(a["entry"])["id"], why or "no longer needed", **me)
        log(self.owner, self.who, act, how=how, text=str(a.get("date") or a.get("level") or a.get("action") or ""), thread=a.get("thread") or "", **({"id": made["id"] if isinstance(made, dict) and "id" in made else made if isinstance(made, str) else a.get("entry", "")}))
        return "done" if how == "do" else f"proposed: {self.owner} answers it"

# --- The same by tool ---

class NoteTools:
    """An assistant's tools on the notes of the person who started the work, when that person opened the door for the assistant's account."""
    def __init__(self, cfg, ctx):
        self.who, self.owner = str(cfg.get("as") or "").removeprefix("ai:"), str(ctx.run.meta.get("owner") or "")
        self.door = Door(self.owner, self.who) if self.who in helpers(self.owner) else None   # opened by somebody else, not by the person this run works for: no tools, and nothing said about it
    @staticmethod
    def open_for(cfg: dict) -> bool: return bool(cfg.get("as")) and bool(helps(str(cfg["as"]).removeprefix("ai:")))
    def _may(self) -> list: return [a for a in ACTS if self.door.grant["acts"].get(a, "off") != "off"]
    async def open(self) -> str:
        if not self.door: return ""
        g = self.door.grant
        return f"""Notes (Muninn): {self.owner} asked you to help with their notes. You see {"only the threads " + ", ".join(g["threads"]) if g["scope"] == "only" else "every thread" + (" except " + ", ".join(g["threads"]) if g["threads"] else "")}. You may: {"; ".join(f"{a} ({g['acts'][a]})" for a in self._may()) or "only read"}. "propose" waits for their answer, "do" takes effect at once. Look with notes_see before you act; what you cannot see, say so instead of guessing."""
    async def tools(self) -> list: return self.catalog({"acts": self._may()}) if self.door else []
    @staticmethod
    def catalog(cfg: dict) -> list:
        t = lambda name, desc, props, need, ro: {"name": name, "description": desc, "inputSchema": {"type": "object", "properties": {k: {"type": "integer" if k == "index" else "string", "description": d} for k, d in props.items()}, "required": need}, "annotations": {"readOnlyHint": ro}}
        out = [t("notes_see", "What is open in the notes you help with. Without a thread: the threads, the dated and pinned next steps, notes without a thread, and what you proposed that has no answer yet. With one: its card, next steps and notes.", {"thread": "optional: a thread's name"}, [], True)]
        if acts := cfg.get("acts", list(ACTS)): out.append(t("notes_act", f"""Help with the notes. act is one of: {"; ".join(f"{a} = {ACTS[a][0]}" for a in acts)}.""", {"act": "|".join(acts), "entry": "the note's id (for thread, next, date, park, done, matters, moot)", "index": "the next step's number within its note, as notes_see shows it", "thread": "a thread's name (for note, thread, next, card)", "text": "the note or the next step", "date": "YYYY-MM-DD", "level": "high | some | low (for matters)", "body": "the whole new text of the card", "pad": "a pad's id", "action": "move | delete | reduce | wiki (for pad)", "block": "the exact text in the pad", "target": "thread or wiki page (for pad)", "replacement": "the shorter text (for pad)", "reason": "why, in a few words"}, ["act"], False))
        return out
    async def call(self, name, a):
        if name == "notes_act": return True, self.door.act(str(a.pop("act")), **a)
        self.door.look()
        return True, shown(self.door, str(a.get("thread") or ""))
    async def close(self, status) -> dict: return {}

def shown(door: Door, thread: str = "") -> str:
    """The notes as text, with the ids and numbers notes_act takes."""
    step = lambda e, i, n: f"""- [{e["id"]} {i}] {n}{f" (due {d.isoformat()})" if (d := MN.due(e, i, n)) else ""}{" (pinned)" if i in e["pinned"] else ""}{f" (parked until {e['parked'][i]})" if MN.is_parked(e, i) else ""} {" ".join("#" + t for t in e["threads"])}"""
    note = lambda e: f"""- [{e["id"]}] {e["t"][:10]} ({e.get("author", "user")}): {e["text"][:600]}"""
    if thread:
        s = MN.slug(thread)
        p, es = door.page(s), door.entries(s)
        return "\n\n".join((f"""# {p["title"]} (#{s})\n{p["body"].strip() or "(no card yet)"}""", "## Next steps\n" + ("\n".join(step(*x) for x in door.open_next(s)) or "(none)"), "## Notes\n" + ("\n".join(map(note, es[:40])) or "(none)")))
    nx = door.open_next()
    dated = sorted((x for x in nx if MN.due(*x) or x[1] in x[0]["pinned"]), key=lambda x: str(MN.due(*x) or ""))
    loose = [e for e in door.entries() if not e["threads"]][:20]
    return "\n\n".join(x for x in ("## Threads\n" + ("\n".join(f"""- {t["slug"]}: {t["title"]} ({t["open"]} next)""" for t in door.threads()) or "(none)"), f"""## Dated and pinned next steps (today is {datetime.now().strftime("%Y-%m-%d, %A")})\n""" + ("\n".join(step(*x) for x in dated) or "(none)"),
                                    "## Other next steps\n" + "\n".join(step(*x) for x in nx if x not in dated) if len(nx) > len(dated) else "", "## Notes without a thread\n" + "\n".join(map(note, loose)) if loose else "",
                                    "## Pads\n" + "\n".join(f"""- [{m["id"]}] {m["title"]}\n{MN.pad_text(door.owner, m["id"])[:3000]}""" for m in door.pads("open")) if door.pads("open") else "",
                                    "## You proposed, no answer yet\n" + "\n".join(f"""- {p["act"]}: {p["text"]}""" for p in door.pending()) if door.pending() else "") if x)
