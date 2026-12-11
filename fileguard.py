"""Parallel helpers never edit the same part of a file (OWNER DECISION 2026-12-11).

A Multi run's helpers work at the same time in one project folder. The plan gives each
helper its own files, but until now that was only an instruction. This module is the
enforcement the hub applies to the tool calls a helper's CLI receives:

* a WHOLE-FILE write (write / create / delete / an apply_patch Add or Delete) to a file
  another RUNNING helper owns in the plan or has already edited is blocked -- it would
  erase that helper's work;
* an EXACT edit (edit / str_replace / an apply_patch Update) is allowed into such a
  file only when the text it replaces does not overlap text another running helper
  wrote there ("the same file, never the same part"). The CLIs' own edit tools refuse to
  apply an exact edit whose old text is no longer in the file, so two helpers editing
  different parts cannot clobber each other;
* a helper that finished (or failed / stopped) holds nothing any more.

Pure stdlib, never raises; the hub (app.py, `_fg_*`) supplies who is running and what
they own, and turns a block into a retry (the CLI asks again, with a note naming the
busy files) or, past the retry bound, into a plain message.
"""
import json
import os
import re
import threading
import time

WRITE, EDIT, DELETE = "write", "edit", "delete"

_PATH_KEYS = ("filePath", "file_path", "path", "filename", "file", "target_file",
              "notebook_path", "absolute_path", "targetFile")
_CONTENT_KEYS = ("content", "contents", "file_text", "text", "new_source", "data")
_OLD_KEYS = ("oldString", "old_string", "old_str", "old", "search", "oldText", "old_text")
_NEW_KEYS = ("newString", "new_string", "new_str", "new", "replace", "newText", "new_text")
_PATCH_KEYS = ("input", "patch", "patchText", "patch_text", "diff")

_WRITE_NAMES = {"write", "writefile", "write_file", "create_file", "createfile", "create",
                "notebookedit", "notebook_edit", "save_file", "overwrite_file"}
_EDIT_NAMES = {"edit", "multiedit", "multi_edit", "edit_file", "editfile", "str_replace",
               "strreplacefile", "str_replace_file", "replace", "replace_in_file",
               "search_replace", "str_replace_editor", "str_replace_based_edit_tool"}
_PATCH_NAMES = {"apply_patch", "applypatch", "patch"}
_DELETE_NAMES = {"delete", "delete_file", "deletefile", "remove_file", "removefile"}

_PATCH_FILE_RE = re.compile(r"^\*\*\* (Add|Delete|Update) File: (.+?)\s*$", re.M)
_PATCH_MOVE_RE = re.compile(r"^\*\*\* Move to: (.+?)\s*$", re.M)

NOTE_MAX_CHARS = 900
MIN_LINE_CHARS = 8                  # a line shorter than this never proves an overlap


# --------------------------------------------------------------------------- #
# Reading a tool call
# --------------------------------------------------------------------------- #

def _short(name):
    n = str(name or "").strip()
    for sep in ("__", "."):
        if sep in n:
            n = n.split(sep)[-1]
    return n.lower()


def _args(arguments):
    if isinstance(arguments, dict):
        return arguments
    if isinstance(arguments, str):
        s = arguments.strip()
        if s.startswith("{"):
            try:
                obj = json.loads(s)
                if isinstance(obj, str):
                    obj = json.loads(obj)
                return obj if isinstance(obj, dict) else {}
            except (ValueError, TypeError):
                return {}
        return {"input": arguments}       # a freeform tool (codex apply_patch)
    return {}


def _first(d, keys):
    for k in keys:
        v = d.get(k)
        if isinstance(v, str) and v:
            return v
    return None


def _lines(text):
    return [ln for ln in str(text or "").splitlines()]


def _patch_targets(text):
    out = []
    blocks = list(_PATCH_FILE_RE.finditer(text or ""))
    for i, m in enumerate(blocks):
        kind, path = m.group(1), m.group(2).strip()
        body = text[m.end():blocks[i + 1].start() if i + 1 < len(blocks) else len(text)]
        old, new = [], []
        for ln in body.splitlines():
            if ln.startswith("***"):
                continue
            if ln.startswith("+"):
                new.append(ln[1:])
            elif ln.startswith("-"):
                old.append(ln[1:])
            elif ln.startswith(" "):
                old.append(ln[1:])
                new.append(ln[1:])
        if kind == "Add":
            out.append({"path": path, "kind": WRITE, "old": [], "new": new})
        elif kind == "Delete":
            out.append({"path": path, "kind": DELETE, "old": [], "new": []})
        else:
            out.append({"path": path, "kind": EDIT, "old": old, "new": new})
            mv = _PATCH_MOVE_RE.search(body)
            if mv:
                out.append({"path": mv.group(1).strip(), "kind": WRITE, "old": [], "new": new})
    return out


def edit_targets(name, arguments):
    """[{"path", "kind", "old": [lines], "new": [lines]}] for a tool call that changes
    files; [] for anything else (reads, shell commands, searches). Never raises."""
    try:
        short = _short(name)
        args = _args(arguments)
        if short in _PATCH_NAMES or (short not in _WRITE_NAMES | _EDIT_NAMES
                                     and _first(args, _PATCH_KEYS)
                                     and "*** " in (_first(args, _PATCH_KEYS) or "")):
            return _patch_targets(_first(args, _PATCH_KEYS) or "")
        path = _first(args, _PATH_KEYS)
        if not path:
            return []
        cmd = str(args.get("command") or "").lower()
        if short in ("str_replace_editor", "str_replace_based_edit_tool") and cmd:
            if cmd == "create":
                return [{"path": path, "kind": WRITE, "old": [],
                         "new": _lines(args.get("file_text"))}]
            if cmd == "str_replace":
                return [{"path": path, "kind": EDIT, "old": _lines(args.get("old_str")),
                         "new": _lines(args.get("new_str"))}]
            if cmd == "insert":
                return [{"path": path, "kind": EDIT, "old": [],
                         "new": _lines(args.get("new_str"))}]
            return []
        if short in _DELETE_NAMES:
            return [{"path": path, "kind": DELETE, "old": [], "new": []}]
        if short in ("multiedit", "multi_edit") and isinstance(args.get("edits"), list):
            old, new = [], []
            for e in args["edits"]:
                if isinstance(e, dict):
                    old += _lines(_first(e, _OLD_KEYS))
                    new += _lines(_first(e, _NEW_KEYS))
            return [{"path": path, "kind": EDIT, "old": old, "new": new}]
        old = _first(args, _OLD_KEYS)
        if short in _EDIT_NAMES or (old is not None and short not in _WRITE_NAMES):
            if old is None and not _first(args, _NEW_KEYS):
                return []
            return [{"path": path, "kind": EDIT, "old": _lines(old),
                     "new": _lines(_first(args, _NEW_KEYS))}]
        if short in _WRITE_NAMES or _first(args, _CONTENT_KEYS) is not None:
            return [{"path": path, "kind": WRITE, "old": [],
                     "new": _lines(_first(args, _CONTENT_KEYS))}]
        return []
    except Exception:                                            # noqa: BLE001
        return []


def norm_path(path, base):
    """One spelling per file: absolute, normalised, case-folded where the OS is. ""
    when there is nothing to normalise. Never raises."""
    try:
        p = str(path or "").strip().strip('"').strip("'")
        if not p:
            return ""
        if p.startswith("file://"):
            p = p[7:]
        if not os.path.isabs(p) and base:
            p = os.path.join(base, p)
        return os.path.normcase(os.path.normpath(p))
    except Exception:                                            # noqa: BLE001
        return ""


def _counted(lines):
    out = set()
    for ln in lines or ():
        s = " ".join(str(ln).split())
        if len(s) >= MIN_LINE_CHARS and sum(ch.isalnum() for ch in s) >= 3:
            out.add(s)
    return out


# --------------------------------------------------------------------------- #
# Who holds what
# --------------------------------------------------------------------------- #

class Ledger:
    """Text each helper wrote, per (run, file). Thread-safe, bounded, in memory."""

    MAX_FILES = 2000

    def __init__(self):
        self._lock = threading.Lock()
        self._claims = {}            # (run_id, path) -> {holder: set(lines)}
        self._touched = {}           # (run_id, path) -> {holder}
        self._t = {}

    def clear(self):
        with self._lock:
            self._claims.clear()
            self._touched.clear()
            self._t.clear()

    def record(self, run_id, holder, target, base):
        """An allowed call was served: what `holder` wrote is now its part."""
        try:
            path = norm_path(target.get("path"), base)
            if not (run_id and path):
                return
            key = (run_id, path)
            with self._lock:
                if len(self._t) > self.MAX_FILES:
                    for k, _t in sorted(self._t.items(), key=lambda kv: kv[1])[:200]:
                        self._claims.pop(k, None)
                        self._touched.pop(k, None)
                        self._t.pop(k, None)
                if target.get("kind") == DELETE:
                    self._claims.pop(key, None)
                    self._touched.setdefault(key, set()).add(holder)
                elif target.get("kind") == WRITE:
                    self._claims.setdefault(key, {})[holder] = _counted(target.get("new"))
                    self._touched.setdefault(key, set()).add(holder)
                else:
                    self._claims.setdefault(key, {}).setdefault(holder, set()).update(
                        _counted(target.get("new")))
                    self._touched.setdefault(key, set()).add(holder)
                self._t[key] = time.time()
        except Exception:                                        # noqa: BLE001
            pass

    def snapshot(self, run_id, path):
        with self._lock:
            return ({h: set(v) for h, v in (self._claims.get((run_id, path)) or {}).items()},
                    set(self._touched.get((run_id, path)) or ()))

    def touched_paths(self, run_id, holder):
        with self._lock:
            return [p for (r, p), hs in self._touched.items() if r == run_id and holder in hs]


def check(target, me, view, ledger):
    """None when `me` may make this change, else {"path", "holder", "title", "why"}.

    `view` = {"run_id", "project_dir", "others": [{"holder", "title", "files"}]}: the
    OTHER helpers of the run that are RUNNING now. Never raises (an error allows)."""
    try:
        base = view.get("project_dir") or ""
        path = norm_path(target.get("path"), base)
        if not path:
            return None
        run_id = view.get("run_id")
        claims, touched = ledger.snapshot(run_id, path)
        for o in view.get("others") or ():
            h = o.get("holder")
            if h is None or h == me:
                continue
            owns = any(norm_path(f, base) == path for f in (o.get("files") or ()))
            edited = h in touched
            if not (owns or edited):
                continue
            title = o.get("title") or ""
            kind = target.get("kind")
            if kind in (WRITE, DELETE):
                return {"path": path, "holder": h, "title": title, "why": "rewrite"}
            mine = _counted(target.get("old"))
            if mine & (claims.get(h) or set()):
                return {"path": path, "holder": h, "title": title, "why": "same_part"}
        return None
    except Exception:                                            # noqa: BLE001
        return None


def rel(path, base):
    try:
        if base:
            r = os.path.relpath(path, base)
            if not r.startswith(".."):
                return r.replace("\\", "/")
    except Exception:                                            # noqa: BLE001
        pass
    return path


def block_message(hit, base=""):
    who = "helper %s" % hit.get("holder")
    if hit.get("title"):
        who += " (%s)" % hit["title"]
    what = ("would rewrite the whole file and erase that helper's work"
            if hit.get("why") == "rewrite" else "touches the same part that helper changed")
    return ("The hub stopped this change: %s is being worked on by %s right now, and this "
            "change %s. Make small exact edits to parts nobody else changed, work on another "
            "file, or leave a note in PROGRESS.md for the final review."
            % (rel(hit.get("path") or "", base), who, what))


def busy_note(view, ledger, me, blocked=None):
    """One short note for a helper: the files other running helpers hold right now.
    "" when there are none. Deterministic for the same state."""
    try:
        base = view.get("project_dir") or ""
        run_id = view.get("run_id")
        rows = []
        for o in sorted(view.get("others") or (), key=lambda o: str(o.get("holder"))):
            h = o.get("holder")
            if h is None or h == me:
                continue
            files = {norm_path(f, base) for f in (o.get("files") or ())}
            files |= set(ledger.touched_paths(run_id, h))
            files.discard("")
            if files:
                rows.append("%s -- helper %s%s" % (
                    ", ".join(sorted(rel(f, base) for f in files)), h,
                    (" (%s)" % o["title"]) if o.get("title") else ""))
        if not rows:
            return ""
        head = ("FILES OTHER HELPERS ARE WORKING ON RIGHT NOW (do not rewrite these whole; "
                "if you must change one, make small exact edits to parts they did not touch): ")
        text = head + "; ".join(rows)
        if blocked:
            text = ("Your last change was stopped: %s. " % blocked) + text
        return text[:NOTE_MAX_CHARS]
    except Exception:                                            # noqa: BLE001
        return ""


# --------------------------------------------------------------------------- #
# The streamed guard: decide as soon as the path is known
# --------------------------------------------------------------------------- #

_PARTIAL_PATH_RE = re.compile(
    r'"(?:%s)"\s*:\s*"((?:[^"\\]|\\.)*)"' % "|".join(re.escape(k) for k in _PATH_KEYS))
_PARTIAL_OLD_RE = re.compile(
    r'"(?:%s)"\s*:\s*"((?:[^"\\]|\\.)*)"' % "|".join(re.escape(k) for k in _OLD_KEYS))
HOLD_MAX_BYTES = 512 * 1024


def _unescape(s):
    try:
        return json.loads('"%s"' % s)
    except (ValueError, TypeError):
        return s


def _partial_targets(name, args_text):
    """What can be decided from a call's arguments SO FAR: (targets, complete). A write
    is decided by its path alone; an edit needs its old text too. Patches and multi-edits
    wait for the whole call."""
    short = _short(name)
    if short in _PATCH_NAMES or short in ("multiedit", "multi_edit", "str_replace_editor",
                                          "str_replace_based_edit_tool"):
        return [], False
    m = _PARTIAL_PATH_RE.search(args_text or "")
    if not m:
        return [], False
    path = _unescape(m.group(1))
    if short in _WRITE_NAMES or short in _DELETE_NAMES:
        return [{"path": path, "kind": DELETE if short in _DELETE_NAMES else WRITE,
                 "old": [], "new": []}], True
    if short in _EDIT_NAMES:
        o = _PARTIAL_OLD_RE.search(args_text or "")
        if not o:
            return [], False
        return [{"path": path, "kind": EDIT, "old": _lines(_unescape(o.group(1))),
                 "new": []}], True
    return [], False


def _payload(unit):
    raw = unit if isinstance(unit, (bytes, bytearray)) else str(unit).encode("utf-8", "ignore")
    datas = [ln.strip()[5:].strip() for ln in raw.splitlines() if ln.strip().startswith(b"data:")]
    if len(datas) != 1:
        return "other", None
    if datas[0] == b"[DONE]":
        return "done", None
    try:
        obj = json.loads(datas[0].decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return "other", None
    return ("json", obj) if isinstance(obj, dict) else ("other", None)


def _units(items, framing):
    if framing == "lines":
        yield from items
        return
    buf = b""
    for chunk in items:
        if not chunk:
            continue
        if not isinstance(chunk, (bytes, bytearray)):
            chunk = str(chunk).encode("utf-8", "ignore")
        buf += chunk
        while True:
            cuts = [c for c in (buf.find(b"\n\n"), buf.find(b"\r\n\r\n")) if c >= 0]
            if not cuts:
                break
            cut = min(cuts)
            sep = 4 if buf[cut:cut + 4] == b"\r\n\r\n" else 2
            frame, buf = buf[:cut + sep], buf[cut + sep:]
            yield frame
        if len(buf) > (1 << 20):
            yield buf
            buf = b""
    if buf:
        yield buf


def guard_stream(items, framing, decide, on_block, on_allow=None):
    """Wrap an OpenAI chat SSE iterator. Frames pass untouched until a tool-call delta;
    from there they are held until every call seen so far is DECIDED -- a write as soon
    as its path is known, an edit when its old text is, anything else at the end of the
    stream -- then released, so ordinary calls pass with no wait. `decide(target)` ->
    None (allow) or a hit; for a hit, `on_block(hit)` returns the frames that end the
    stream instead (a retryable error, or a plain message). `on_allow(name, arguments)`
    is called for each complete call that went out. A hold past HOLD_MAX_BYTES is
    released unchecked. Never raises out of the callbacks."""
    calls, order, last = {}, [], [None]
    decided = {}             # key -> True (allowed)
    held, holding, nbytes = [], False, 0

    def note(tcs):
        for tc in tcs:
            if not isinstance(tc, dict):
                continue
            idx = tc.get("index")
            key = ("i", idx) if isinstance(idx, int) and not isinstance(idx, bool) else \
                ("d", tc.get("id")) if tc.get("id") else last[0] or ("i", 0)
            if key not in calls:
                calls[key] = {"name": "", "arguments": ""}
                order.append(key)
            last[0] = key
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            if fn.get("name") and not calls[key]["name"]:
                calls[key]["name"] = str(fn.get("name"))
            a = fn.get("arguments")
            if a is not None:
                calls[key]["arguments"] += a if isinstance(a, str) else json.dumps(a)

    def judge(targets):
        for t in targets:
            try:
                hit = decide(t)
            except Exception:                                    # noqa: BLE001
                hit = None
            if hit:
                return hit
        return None

    def try_decide(final):
        """None when every call is allowed so far, a hit to block, or "wait"."""
        pending = False
        for k in order:
            if decided.get(k):
                continue
            c = calls[k]
            if final:
                targets, done = edit_targets(c["name"], c["arguments"]), True
            else:
                targets, done = _partial_targets(c["name"], c["arguments"])
                if not done and c["name"] and _short(c["name"]) not in (
                        _WRITE_NAMES | _EDIT_NAMES | _PATCH_NAMES | _DELETE_NAMES):
                    targets, done = [], True     # not a file-changing tool: no wait
            if not done:
                pending = True
                continue
            hit = judge(targets)
            if hit:
                return hit
            decided[k] = True
        return "wait" if pending else None

    def allowed_out():
        if on_allow is None:
            return
        for k in order:
            try:
                on_allow(calls[k]["name"], calls[k]["arguments"])
            except Exception:                                    # noqa: BLE001
                pass

    units = _units(items, framing)
    blocked = False
    try:
        for unit in units:
            kind, obj = _payload(unit)
            tcs = None
            if kind == "json":
                ch = obj.get("choices")
                if isinstance(ch, list) and ch and isinstance(ch[0], dict):
                    d = ch[0].get("delta")
                    if isinstance(d, dict) and isinstance(d.get("tool_calls"), list):
                        tcs = d["tool_calls"]
            if tcs:
                note(tcs)
            final = kind == "done"
            if not holding and not tcs and not final:
                yield unit
                continue
            if not holding:
                holding = True
            held.append(unit)
            nbytes += len(unit or b"")
            verdict = try_decide(final)
            if verdict == "wait" and nbytes <= HOLD_MAX_BYTES and not final:
                continue
            if verdict not in (None, "wait"):
                blocked = True
                for f in on_block(verdict):
                    yield f
                return
            yield from held
            held, holding, nbytes = [], False, 0
        if held:
            verdict = try_decide(True)
            if verdict not in (None, "wait"):
                blocked = True
                for f in on_block(verdict):
                    yield f
                return
            yield from held
    finally:
        if not blocked:
            allowed_out()
        for it in (units, items):
            try:
                it.close()
            except Exception:                                    # noqa: BLE001
                pass
