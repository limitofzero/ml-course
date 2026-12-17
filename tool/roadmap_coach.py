#!/usr/bin/env python3
"""roadmap-coach — степпер по обучающему вольту.

Детерминированная часть занятий: разбор заметок, дерево, выбор следующего пункта,
чекпоинты с закрытым ключом, расписание повторений, построчные правки заметок.

Только стандартная библиотека, Python 3.9+. Агент вызывает это, а не правит вольт сам.
Каждая команда понимает --json.
"""

import argparse
import difflib
import json
import os
import random
import re
import secrets
import subprocess
import sys
import unicodedata
from datetime import date, datetime, timedelta

LADDER = [1, 3, 7, 14, 30]
ROLLUP = {"Progress", "Progress board", "Ladder", "Habits", "Прогресс", "Доска прогресса"}
SCHEMA = 1
TOKEN_TTL_MIN = 30


# ──────────────────────────────── вольт: поиск и разбор ────────────────────────────────

def find_vault(explicit):
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    env = os.environ.get("ROADMAP_COACH_VAULT")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    here = os.getcwd()
    for cfg in (os.path.join(here, ".roadmap-coach.toml"),
                os.path.expanduser("~/.config/roadmap-coach/config.toml")):
        if os.path.exists(cfg):
            m = re.search(r'^\s*vault\s*=\s*"([^"]+)"', open(cfg, encoding="utf-8").read(), re.M)
            if m:
                return os.path.abspath(os.path.expanduser(m.group(1)))
    if os.path.isdir(os.path.join(here, "vault")):
        return os.path.join(here, "vault")
    die("вольт не найден: передай --vault или положи .roadmap-coach.toml в текущую папку", 2)


def die(msg, code=1):
    print(json.dumps({"error": msg, "code": code}, ensure_ascii=False))
    sys.exit(code)


ITEM_RE = re.compile(r"^(\s*)-\s\[( |x|X)\]\s(.*)$")
ANSWER_RE = re.compile(r"^\s{2,}>")
HEAD_RE = re.compile(r"^(#{1,6})\s+(.*)$")
LINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]")


def strip_markup(text):
    text = LINK_RE.sub(r"\1", text)
    text = re.sub(r"[`*_~]", "", text)
    text = re.sub(r"→\s*$", "", text)
    return " ".join(text.split())


class Item:
    def __init__(self, note, text, line, ticked, section):
        self.note = note
        self.text = strip_markup(text)
        self.raw = text
        self.line = line              # 0-based index of the "- [ ]" line
        self.ticked = ticked
        self.section = section
        self.answer_lines = []

    @property
    def state(self):
        if self.ticked:
            return "ticked"
        return "answered" if any(l.strip() not in (">", "") for l in self.answer_lines) else "empty"

    @property
    def id(self):
        return "%s::%s" % (self.note.name, self.text)

    def to_json(self):
        return {"id": self.id, "note": self.note.rel, "text": self.text, "state": self.state,
                "section": self.section, "answer": "\n".join(
                    l.strip()[1:].strip() for l in self.answer_lines if l.strip() != ">")}


class Note:
    def __init__(self, vault, path):
        self.vault = vault
        self.path = path
        self.rel = os.path.relpath(path, vault.root)
        self.name = os.path.splitext(os.path.basename(path))[0]
        self.lines = open(path, encoding="utf-8").read().split("\n")
        self.front = {}
        self.items = []
        self.links = []           # [[links]] in headings/list lines, in order
        self.parent = None
        self.sections = {}        # heading -> [first_link,...]
        self._parse()

    def _parse(self):
        i = 0
        if self.lines and self.lines[0].strip() == "---":
            i = 1
            while i < len(self.lines) and self.lines[i].strip() != "---":
                m = re.match(r"^([A-Za-z_]+):\s*(.*)$", self.lines[i])
                if m:
                    self.front[m.group(1)] = m.group(2).strip()
                i += 1
            i += 1
        section = None
        while i < len(self.lines):
            line = self.lines[i]
            h = HEAD_RE.match(line)
            if h:
                if len(h.group(1)) == 2:
                    section = strip_markup(h.group(2))
                    self.sections.setdefault(section, [])
                for lk in LINK_RE.findall(line):
                    self.links.append(lk.strip())
                    if section:
                        self.sections[section].append(lk.strip())
                i += 1
                continue
            if line.startswith("Parent:"):
                m = LINK_RE.search(line)
                if m:
                    self.parent = m.group(1).strip()
            it = ITEM_RE.match(line)
            if it:
                item = Item(self, it.group(3), i, it.group(2).lower() == "x", section)
                j = i + 1
                while j < len(self.lines) and ANSWER_RE.match(self.lines[j]):
                    item.answer_lines.append(self.lines[j])
                    j += 1
                if section not in ROLLUP:
                    self.items.append(item)
                for lk in LINK_RE.findall(line):
                    self.links.append(lk.strip())
                    if section:
                        self.sections[section].append(lk.strip())
                i = j
                continue
            if line.lstrip().startswith(("-", "*")):
                for lk in LINK_RE.findall(line):
                    self.links.append(lk.strip())
                    if section:
                        self.sections[section].append(lk.strip())
            i += 1

    @property
    def is_folder_note(self):
        d = os.path.dirname(self.path)
        return os.path.basename(d) == self.name

    @property
    def status(self):
        return self.front.get("status", "todo")

    def write(self, lines):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))


class Vault:
    def __init__(self, root):
        self.root = root
        self.notes = {}
        if not os.path.exists(os.path.join(root, "Roadmaps.md")):
            die("Roadmaps.md не найден в %s: корень вольта должен перечислять цели и роадмапы" % root, 2)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for fn in sorted(filenames):
                if fn.endswith(".md"):
                    n = Note(self, os.path.join(dirpath, fn))
                    self.notes[n.name] = n
        self.sidecar_path = os.path.join(root, ".roadmap-coach", "state.json")
        self.state = self._load_state()

    def _load_state(self):
        if os.path.exists(self.sidecar_path):
            return json.load(open(self.sidecar_path, encoding="utf-8"))
        return {"schema": SCHEMA, "pointer": {}, "items": {}, "active_days": []}

    def save_state(self):
        os.makedirs(os.path.dirname(self.sidecar_path), exist_ok=True)
        with open(self.sidecar_path, "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=1, sort_keys=True)

    def note(self, ref):
        if ref in self.notes:
            return self.notes[ref]
        base = os.path.splitext(os.path.basename(ref))[0]
        if base in self.notes:
            return self.notes[base]
        die("заметка не найдена: %s" % ref)

    def children(self, note):
        """Дети папочной заметки: остальные заметки её папки и папочные заметки подпапок."""
        if not note.is_folder_note:
            return []
        d = os.path.dirname(note.path)
        kids = []
        for entry in sorted(os.listdir(d)):
            p = os.path.join(d, entry)
            if entry.startswith("."):
                continue
            if os.path.isdir(p):
                fn = os.path.join(p, entry + ".md")
                if os.path.exists(fn):
                    kids.append(self.notes[entry])
            elif entry.endswith(".md") and entry != note.name + ".md":
                kids.append(self.notes[os.path.splitext(entry)[0]])
        order = [l for l in note.links if l in {k.name for k in kids}]
        kids.sort(key=lambda k: order.index(k.name) if k.name in order else len(order))
        return kids

    def item(self, item_id):
        if "::" not in item_id:
            die("идентификатор пункта — это \"<заметка>::<начало текста>\"")
        noteref, prefix = item_id.split("::", 1)
        note = self.note(noteref)
        hits = [i for i in note.items if i.text.startswith(prefix.strip())]
        if not hits:
            die("пункт не найден: %s" % item_id)
        if len(hits) > 1:
            die("начало текста неоднозначно, подходит %d пунктов" % len(hits))
        return hits[0]

    def istate(self, item):
        return self.state["items"].setdefault(item.id, {})


# ──────────────────────────────────── дерево ────────────────────────────────────

class Node:
    def __init__(self, kind, name, note=None, label=None):
        self.kind = kind          # root | goal | roadmap | group | note
        self.name = name
        self.note = note
        self.label = label
        self.children = []
        self.own = []             # собственные пункты узла

    # ── счёт
    def items(self):
        out = []
        for c in self.children:
            out.extend(c.items())
        out.extend(self.own)
        return out

    @property
    def total(self):
        return len(self.items())

    @property
    def ticked(self):
        return sum(1 for i in self.items() if i.ticked)

    @property
    def percent(self):
        return 0 if not self.total else round(100 * self.ticked / self.total)

    def to_json(self, depth=99):
        d = {"kind": self.kind, "name": self.name, "label": self.label,
             "note": self.note.rel if self.note else None,
             "total": self.total, "ticked": self.ticked, "percent": self.percent}
        if depth > 0:
            d["children"] = [c.to_json(depth - 1) for c in self.children]
        return d


GOAL_RE = re.compile(r"^##\s+Goal\s+[—-]\s+(.*)$")
STAGE_RE = re.compile(r"^##\s+(?:Stage|Этап)\s+(\S+)\s*[—-]\s*(.*)$")


def build_tree(vault):
    root_note = vault.note("Roadmaps")
    root = Node("root", "Roadmaps", root_note)
    current = None
    for i, line in enumerate(root_note.lines):
        m = GOAL_RE.match(line)
        if m:
            heading = strip_markup(line[3:])
            current = Node("goal", strip_markup(m.group(1)), root_note)
            current.own = [it for it in root_note.items if it.section == heading]
            root.children.append(current)
            continue
        if current is not None and line.lstrip().startswith(("-", "*")):
            for lk in LINK_RE.findall(line):
                if lk.strip() in vault.notes and not line.strip().startswith("- [ ]"):
                    current.children.append(build_note_node(vault, vault.notes[lk.strip()], "roadmap"))
    return root


def build_note_node(vault, note, kind="note"):
    node = Node(kind, note.name, note)
    kids = vault.children(note)
    if not kids:
        node.own = list(note.items)
        return node

    by_name = {k.name: k for k in kids}
    placed = set()
    groups = []
    for heading, links in note.sections.items():
        if heading in ROLLUP or not links:
            continue
        linked = [l for l in links if l in by_name]
        if not linked or len(set(linked)) >= len(kids):
            continue                      # перечисляет всех детей — это просто список
        if re.search(LINK_RE, heading or ""):
            continue
        groups.append((heading, [l for l in dict.fromkeys(linked)]))

    for heading, linked in groups:
        g = Node("group", heading, note)
        for name in linked:
            if name not in placed:
                g.children.append(build_note_node(vault, by_name[name]))
                placed.add(name)
        if g.children:
            node.children.append(g)

    direct = [k for k in kids if k.name not in placed]
    stage_labels = {}
    for line in note.lines:
        m = STAGE_RE.match(line)
        if m:
            for lk in LINK_RE.findall(line):
                stage_labels[lk.strip()] = "Stage %s" % m.group(1)
    rest = []
    for k in direct:
        child = build_note_node(vault, k)
        child.label = stage_labels.get(k.name)
        rest.append(child)
    node.children = rest + node.children
    node.own = list(note.items)
    return node


def find_node(node, name):
    if node.name == name or (node.note and node.note.name == name):
        return node
    for c in node.children:
        hit = find_node(c, name)
        if hit:
            return hit
    return None


def bar(percent, width=20):
    full = round(width * percent / 100)
    return "█" * full + "░" * (width - full)


def display_width(s):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def draw(node, vault, here_name=None, depth=99, prefix="", is_last=True, out=None, top=True):
    out = [] if out is None else out
    title = ("%s  %s" % (node.label, node.name)) if node.label else node.name
    mark = "  ◀ here" if here_name and node.note and node.note.name == here_name else ""
    if top:
        line = title
    else:
        line = prefix + ("└── " if is_last else "├── ") + title
    pad = max(1, 56 - display_width(line))
    if node.total:
        line += " " * pad + "%s %3d%%   %3d/%d" % (bar(node.percent), node.percent,
                                                   node.ticked, node.total)
    if mark:
        line += mark
    out.append(line)
    if depth > 0:
        kids = node.children
        for n, c in enumerate(kids):
            child_prefix = "" if top else prefix + ("    " if is_last else "│   ")
            draw(c, vault, here_name, depth - 1, child_prefix, n == len(kids) - 1, out, False)
    return out


# ──────────────────────────── выбор пункта и повторения ────────────────────────────

def ordered_items(node):
    out = []
    for c in node.children:
        out.extend(ordered_items(c))
    out.extend(node.own)              # "## Done when" узла — последними
    return out


def roadmap_of(root, note_name):
    for goal in root.children:
        for rm in goal.children:
            if find_node(rm, note_name):
                return rm
    return None


def pointer_key(roadmap):
    return roadmap.note.rel


def next_items(vault, root, in_note=None, count=1):
    picks = []
    scopes = []
    if in_note:
        n = find_node(root, vault.note(in_note).name)
        if n:
            scopes.append(n)
    else:
        for goal in root.children:
            for rm in goal.children:
                ptr = vault.state["pointer"].get(pointer_key(rm))
                start = find_node(rm, os.path.splitext(os.path.basename(ptr))[0]) if ptr else None
                scopes.append(start or rm)
                if start is not None:
                    scopes.append(rm)
    for scope in scopes:
        for it in ordered_items(scope):
            if it.ticked:
                continue
            st = vault.state["items"].get(it.id, {})
            if st.get("skipped"):
                continue
            if any(p["id"] == it.id for p in picks):
                continue
            picks.append({"id": it.id, "note": it.note.rel, "text": it.text,
                          "state": it.state, "node": scope.name})
            if len(picks) >= count:
                return picks
    return picks


def due_items(vault, today=None):
    today = today or date.today().isoformat()
    out = []
    for item_id, st in vault.state["items"].items():
        rv = st.get("review")
        if rv and rv.get("due") and rv["due"] <= today:
            out.append({"id": item_id, "due": rv["due"], "passes": rv.get("passes", 0),
                        "misses": rv.get("misses", 0)})
    return sorted(out, key=lambda x: x["due"])


def schedule(st, outcome):
    rv = st.setdefault("review", {"interval_days": 0, "due": None, "passes": 0, "misses": 0,
                                  "consecutive_misses": 0})
    if outcome == "pass":
        rv["passes"] = rv.get("passes", 0) + 1
        rv["consecutive_misses"] = 0
        cur = rv.get("interval_days", 0)
        nxt = next((d for d in LADDER if d > cur), LADDER[-1])
    else:
        rv["misses"] = rv.get("misses", 0) + 1
        rv["consecutive_misses"] = rv.get("consecutive_misses", 0) + 1
        nxt = LADDER[0]
    rv["interval_days"] = nxt
    rv["due"] = (date.today() + timedelta(days=nxt)).isoformat()
    return rv


def mark_active_day(vault):
    today = date.today().isoformat()
    days = vault.state.setdefault("active_days", [])
    if today not in days:
        days.append(today)
        days.sort()


def streak(vault):
    days = set(vault.state.get("active_days", []))
    if not days:
        return 0
    cur = date.today()
    if cur.isoformat() not in days:
        cur = cur - timedelta(days=1)
        if cur.isoformat() not in days:
            return 0
    n = 0
    while cur.isoformat() in days:
        n += 1
        cur -= timedelta(days=1)
    return n


# ──────────────────────────────── записи в заметки ────────────────────────────────

def git_tracked(path):
    try:
        r = subprocess.run(["git", "ls-files", "--error-unmatch", path],
                           cwd=os.path.dirname(path) or ".",
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return r.returncode == 0
    except OSError:
        return False


def guard(note):
    if not git_tracked(note.path):
        die("заметка не под git: %s. Сначала `git add`, иначе правку нечем откатить" % note.rel)


def emit_write(note, old_lines, new_lines, summary, dry_run):
    diff = "\n".join(difflib.unified_diff(old_lines, new_lines,
                                          fromfile="a/" + note.rel, tofile="b/" + note.rel,
                                          lineterm="", n=2))
    if not dry_run:
        note.write(new_lines)
    return {"applied": not dry_run, "dry_run": dry_run, "summary": summary, "diff": diff}


def read_text(path):
    if path == "-":
        return sys.stdin.read()
    return open(os.path.expanduser(path), encoding="utf-8").read()


def answer_block(text):
    out = []
    for line in text.rstrip("\n").split("\n"):
        out.append("  > " + line if line.strip() else "  >")
    out.append("  >")
    return out


def cmd_answer(vault, args):
    item = vault.item(args.item)
    note = item.note
    guard(note)
    if item.state == "answered" and not args.replace:
        die("у пункта уже есть ответ; нужен --replace, и только по её просьбе")
    old = list(note.lines)
    new = list(note.lines)
    start = item.line + 1
    end = start + len(item.answer_lines)
    new[start:end] = answer_block(read_text(args.text_file))
    if args.tick:
        new[item.line] = new[item.line].replace("- [ ]", "- [x]", 1)
    res = emit_write(note, old, new, "ответ записан" + (" и пункт затикан" if args.tick else ""),
                     args.dry_run)
    if not args.dry_run:
        st = vault.istate(item)
        st.setdefault("history", []).append({"date": date.today().isoformat(), "event": "answer"})
        if args.tick:
            st["history"].append({"date": date.today().isoformat(), "event": "tick"})
            schedule(st, "pass")
            rm = roadmap_of(build_tree(vault), note.name)
            if rm:
                vault.state["pointer"][pointer_key(rm)] = note.rel
            mark_active_day(vault)
        vault.save_state()
    return res


def cmd_tick(vault, args):
    item = vault.item(args.item)
    if item.ticked:
        die("пункт уже затикан")
    if item.state != "answered":
        die("нельзя тикать пункт без написанного ответа")
    guard(item.note)
    old = list(item.note.lines)
    new = list(item.note.lines)
    new[item.line] = new[item.line].replace("- [ ]", "- [x]", 1)
    res = emit_write(item.note, old, new, "пункт затикан", args.dry_run)
    if not args.dry_run:
        st = vault.istate(item)
        st.setdefault("history", []).append({"date": date.today().isoformat(), "event": "tick"})
        schedule(st, "pass")
        rm = roadmap_of(build_tree(vault), item.note.name)
        if rm:
            vault.state["pointer"][pointer_key(rm)] = item.note.rel
        mark_active_day(vault)
        vault.save_state()
    return res


def cmd_untick(vault, args):
    item = vault.item(args.item)
    guard(item.note)
    old = list(item.note.lines)
    new = list(item.note.lines)
    new[item.line] = new[item.line].replace("- [x]", "- [ ]", 1).replace("- [X]", "- [ ]", 1)
    res = emit_write(item.note, old, new, "тик снят", args.dry_run)
    if not args.dry_run:
        vault.istate(item).pop("review", None)
        vault.save_state()
    return res


def cmd_append(vault, args):
    note = vault.note(args.note)
    guard(note)
    text = read_text(args.text_file).rstrip("\n").split("\n")
    old = list(note.lines)
    new = list(note.lines)
    if args.section:
        idx = None
        for i, line in enumerate(new):
            h = HEAD_RE.match(line)
            if h and len(h.group(1)) == 2 and strip_markup(h.group(2)) == args.section:
                idx = i
                break
        if idx is None:
            while new and not new[-1].strip():
                new.pop()
            new += ["", "## " + args.section, ""] + text + [""]
        else:
            end = len(new)
            for j in range(idx + 1, len(new)):
                h = HEAD_RE.match(new[j])
                if h and len(h.group(1)) == 2:
                    end = j
                    break
            while end > idx + 1 and not new[end - 1].strip():
                end -= 1
            new[end:end] = text
    else:
        while new and not new[-1].strip():
            new.pop()
        new += [""] + text + [""]
    return emit_write(note, old, new, "дописано в %s" % (args.section or "конец файла"),
                      args.dry_run)


def cmd_create(vault, args):
    path = os.path.join(vault.root, args.path)
    if os.path.exists(path):
        die("заметка уже существует: %s" % args.path)
    text = read_text(args.text_file)
    diff = "\n".join(difflib.unified_diff([], text.split("\n"), fromfile="/dev/null",
                                          tofile="b/" + args.path, lineterm="", n=0))
    if not args.dry_run:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    return {"applied": not args.dry_run, "dry_run": args.dry_run,
            "summary": "новая заметка %s" % args.path, "diff": diff}


def cmd_status_set(vault, args):
    note = vault.note(args.note)
    if args.value not in ("todo", "in-progress", "solid"):
        die("status: todo | in-progress | solid")
    guard(note)
    old = list(note.lines)
    new = list(note.lines)
    for i, line in enumerate(new[:20]):
        if re.match(r"^status:\s*", line):
            new[i] = "status: " + args.value
            break
    else:
        die("во фронтматтере нет строки status:")
    return emit_write(note, old, new, "status: %s" % args.value, args.dry_run)


# ──────────────────────────────────── чекпоинты ────────────────────────────────────

def cmd_checkpoint_frame(vault, args):
    item = vault.item(args.item)
    st = vault.istate(item)
    if args.review:
        spec = st.get("checkpoint")
        if not spec:
            die("для этого пункта нет сохранённого чекпоинта")
    else:
        spec = json.loads(read_text(args.spec))
        st["checkpoint"] = spec
    choices = list(spec["choices"])
    random.shuffle(choices)
    letters = "abcdefghij"
    mapping = {}
    shown = []
    for n, ch in enumerate(choices):
        mapping[letters[n]] = ch["key"]
        shown.append({"key": letters[n], "text": ch["text"]})
    escape = letters[len(shown)]
    shown.append({"key": escape, "text": "Не знаю / не уверена"})
    mapping[escape] = "__escape__"
    token = secrets.token_hex(8)
    vault.state.setdefault("tokens", {})[token] = {
        "item": item.id, "mapping": mapping, "expected": spec["expected"],
        "rationale": spec.get("rationale", ""), "review": bool(args.review),
        "created": datetime.now().isoformat(timespec="seconds"),
    }
    vault.save_state()
    return {"token": token, "prompt": spec["prompt"], "choices": shown,
            "escape_key": escape, "multi": len(spec["expected"]) > 1,
            "review": bool(args.review), "expires_in_minutes": TOKEN_TTL_MIN}


def cmd_checkpoint_assess(vault, args):
    tok = vault.state.get("tokens", {}).get(args.token)
    if not tok:
        die("токен не найден или уже использован")
    created = datetime.fromisoformat(tok["created"])
    if datetime.now() - created > timedelta(minutes=TOKEN_TTL_MIN):
        vault.state["tokens"].pop(args.token, None)
        vault.save_state()
        die("токен истёк, собери чекпоинт заново")
    picked = [tok["mapping"].get(k.strip()) for k in args.selected.split(",") if k.strip()]
    if "__escape__" in picked:
        outcome = "knowledge-gap"
    elif sorted(picked) == sorted(tok["expected"]):
        outcome = "accurate"
    else:
        outcome = "needs-repair"
    item = vault.item(tok["item"])
    st = vault.istate(item)
    st.setdefault("history", []).append({"date": date.today().isoformat(),
                                         "event": "checkpoint", "outcome": outcome})
    review_state = None
    if tok["review"]:
        review_state = schedule(st, "pass" if outcome == "accurate" else "miss")
        mark_active_day(vault)
    vault.state["tokens"].pop(args.token, None)
    vault.save_state()
    return {"item": item.id, "outcome": outcome, "expected": tok["expected"],
            "selected": picked, "rationale": tok["rationale"], "review": tok["review"],
            "review_state": review_state}


def cmd_review_done(vault, args):
    item = vault.item(args.item)
    st = vault.istate(item)
    rv = schedule(st, args.outcome)
    st.setdefault("history", []).append({"date": date.today().isoformat(),
                                         "event": "review", "outcome": args.outcome})
    mark_active_day(vault)
    vault.save_state()
    return {"item": item.id, "outcome": args.outcome, "review": rv}


def cmd_flag(vault, args, flag):
    item = vault.item(args.item)
    st = vault.istate(item)
    if flag == "skipped":
        st["skipped"] = not args.undo
    else:
        st["touched"] = date.today().isoformat()
    vault.save_state()
    return {"item": item.id, flag: st.get(flag)}


# ─────────────────────────────── команды чтения и CLI ───────────────────────────────

def cmd_status(vault, args):
    root = build_tree(vault)
    goals = []
    for goal in root.children:
        rms = []
        for rm in goal.children:
            ptr = vault.state["pointer"].get(pointer_key(rm))
            rms.append({"name": rm.name, "percent": rm.percent, "ticked": rm.ticked,
                        "total": rm.total, "pointer": ptr})
        goals.append({"name": goal.name, "percent": goal.percent, "ticked": goal.ticked,
                      "total": goal.total, "roadmaps": rms})
    return {"goals": goals, "next": next_items(vault, root, count=args.count),
            "due": due_items(vault), "streak": streak(vault),
            "active_days": len(vault.state.get("active_days", []))}


def cmd_tree(vault, args):
    root = build_tree(vault)
    node = root
    here = None
    if args.focus:
        node = find_node(root, vault.note(args.focus).name) or root
    for goal in root.children:
        for rm in goal.children:
            ptr = vault.state["pointer"].get(pointer_key(rm))
            if ptr:
                here = os.path.splitext(os.path.basename(ptr))[0]
    if args.json:
        return node.to_json(args.depth)
    nxt = next_items(vault, root, count=1)
    lines = draw(node, vault, here, args.depth)
    lines.append("")
    lines.append("повторений на сегодня: %d     стрик: %d дней" % (len(due_items(vault)),
                                                                  streak(vault)))
    if nxt:
        lines.append('следующий пункт в %s: "%s"' % (os.path.basename(nxt[0]["note"])[:-3],
                                                     nxt[0]["text"]))
    return "\n".join(lines)


def cmd_next(vault, args):
    return next_items(vault, build_tree(vault), args.in_note, args.count)


def cmd_item(vault, args):
    item = vault.item(args.item)
    st = vault.state["items"].get(item.id, {})
    d = item.to_json()
    d.update({"status": item.note.status, "history": st.get("history", []),
              "review": st.get("review"), "skipped": bool(st.get("skipped")),
              "touched": st.get("touched"), "has_checkpoint": "checkpoint" in st,
              "links": [{"target": l, "resolved": l in vault.notes} for l in item.note.links],
              "siblings": [{"text": s.text, "state": s.state} for s in item.note.items]})
    return d


def cmd_find(vault, args):
    words = [w.lower() for w in args.words]
    out = []
    for note in vault.notes.values():
        for it in note.items:
            low = it.text.lower()
            if all(w in low for w in words):
                out.append({"id": it.id, "note": note.rel, "text": it.text, "state": it.state})
    return out


def cmd_here(vault, args):
    root = build_tree(vault)
    if args.set:
        note = vault.note(args.set)
        rm = roadmap_of(root, note.name)
        if not rm:
            die("заметка не принадлежит ни одному роадмапу")
        vault.state["pointer"][pointer_key(rm)] = note.rel
        vault.save_state()
    return {"pointer": vault.state["pointer"]}


def cmd_doctor(vault, args):
    root = build_tree(vault)
    all_ids = set()
    warnings = []
    for note in vault.notes.values():
        for it in note.items:
            all_ids.add(it.id)
        for link in note.links:
            if link not in vault.notes:
                warnings.append("нерезолвленная ссылка [[%s]] в %s" % (link, note.rel))
    orphans = [i for i in vault.state.get("items", {}) if i not in all_ids]
    return {"notes": len(vault.notes), "items": root.total, "ticked": root.ticked,
            "answered": sum(1 for n in vault.notes.values() for i in n.items
                            if i.state == "answered"),
            "orphans": orphans, "warnings": warnings,
            "git": "ok" if git_tracked(os.path.join(vault.root, "Roadmaps.md")) else "не под git",
            "sidecar": vault.sidecar_path}


def cmd_commit_line(vault, args):
    today = date.today().isoformat()
    learned, reviewed = [], 0
    for item_id, st in vault.state.get("items", {}).items():
        for h in st.get("history", []):
            if h.get("date") != today:
                continue
            if h.get("event") == "tick":
                note = item_id.split("::")[0]
                if note not in learned:
                    learned.append(note)
            elif h.get("event") == "review":
                reviewed += 1
    scope = args.scope
    parts = []
    if learned:
        parts.append("learn " + ", ".join(learned))
    if reviewed:
        parts.append("review %d" % reviewed)
    body = "; ".join(parts) or "progress note"
    return 'gcm "feat(%s): %s"' % (scope, body)


def main():
    p = argparse.ArgumentParser(prog="roadmap-coach", description=__doc__)
    p.add_argument("--vault")
    p.add_argument("--json", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, **kw):
        sp = sub.add_parser(name, **kw)
        sp.set_defaults(fn=fn)
        return sp

    s = add("status", cmd_status); s.add_argument("--count", type=int, default=1)
    s = add("tree", cmd_tree)
    s.add_argument("--focus"); s.add_argument("--depth", type=int, default=99)
    s = add("next", cmd_next)
    s.add_argument("--in", dest="in_note"); s.add_argument("--count", type=int, default=1)
    s = add("item", cmd_item); s.add_argument("item")
    s = add("find", cmd_find); s.add_argument("words", nargs="+")
    s = add("here", cmd_here); s.add_argument("--set")
    add("doctor", cmd_doctor)
    s = add("commit-line", cmd_commit_line); s.add_argument("--scope", default="ml")

    def writer(name, fn):
        sp = add(name, fn)
        sp.add_argument("--dry-run", action="store_true")
        return sp

    s = writer("answer", cmd_answer)
    s.add_argument("--item", required=True); s.add_argument("--text-file", required=True)
    s.add_argument("--tick", action="store_true"); s.add_argument("--replace", action="store_true")
    s = writer("tick", cmd_tick); s.add_argument("--item", required=True)
    s = writer("untick", cmd_untick); s.add_argument("--item", required=True)
    s = writer("append", cmd_append)
    s.add_argument("--note", required=True); s.add_argument("--text-file", required=True)
    s.add_argument("--section")
    s = writer("create", cmd_create)
    s.add_argument("--path", required=True); s.add_argument("--text-file", required=True)
    s = writer("status-set", cmd_status_set)
    s.add_argument("--note", required=True); s.add_argument("value")

    cp = add("checkpoint", None)
    cps = cp.add_subparsers(dest="sub", required=True)
    f = cps.add_parser("frame"); f.set_defaults(fn=cmd_checkpoint_frame)
    f.add_argument("--item", required=True); f.add_argument("--spec", default="-")
    f.add_argument("--review", action="store_true")
    a = cps.add_parser("assess"); a.set_defaults(fn=cmd_checkpoint_assess)
    a.add_argument("--token", required=True); a.add_argument("--selected", required=True)

    rv = add("review", None)
    rvs = rv.add_subparsers(dest="sub", required=True)
    rd = rvs.add_parser("done"); rd.set_defaults(fn=cmd_review_done)
    rd.add_argument("--item", required=True)
    rd.add_argument("--outcome", required=True, choices=["pass", "miss"])

    s = add("skip", lambda v, a: cmd_flag(v, a, "skipped"))
    s.add_argument("--item", required=True); s.add_argument("--undo", action="store_true")
    s = add("touch", lambda v, a: cmd_flag(v, a, "touched"))
    s.add_argument("--item", required=True)

    args = p.parse_args()
    vault = Vault(find_vault(args.vault))
    result = args.fn(vault, args)
    if isinstance(result, str):
        print(result)
    else:
        print(json.dumps(result, ensure_ascii=False, indent=1, sort_keys=True))


if __name__ == "__main__":
    main()
