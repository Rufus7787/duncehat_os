"""
model.py - the shared state and the history.

Design rule (decided 2026-12-04): every change goes through here as an action object with do/undo.
Undo, the history panel and (later) sync all come from that one list.

History entries are of two kinds:
  edit  - a change in the app (grid notes, tempo...): undoable, click it in the history to jump back/forward
  mpc   - something sent to / done on the MPC (button, pad, wheel): logged only, the MPC has no undo over MIDI
"""
import copy
import itertools
import json
import time

from PySide6.QtCore import QObject, Signal

PPQ = 96                      # ticks per quarter note, like the MPC sequencer
_ids = itertools.count(1)


class Note:
    """track = the MPC track it came from (0 = made in the app); level = the MPC's 12 LEVELS byte (0 = none).
    moved() makes a NEW note, so it gets no `ev`: it isn't that event on the MPC (yet)."""
    __slots__ = ("id", "pad", "tick", "length", "vel", "track", "level", "ev")

    def __init__(self, pad, tick, length, vel=100, nid=None, track=0, level=0, ev=None):
        self.id = nid or next(_ids)
        self.pad, self.tick, self.length, self.vel = int(pad), int(tick), max(1, int(length)), int(vel)
        self.track, self.level = int(track), int(level)
        self.ev = ev                  # SEQ + TRACK: event number in the MPC's sequence (None = not from the MPC)

    def copy(self):
        return Note(self.pad, self.tick, self.length, self.vel, self.id, self.track, self.level, self.ev)

    def moved(self, pad=None, tick=None, length=None, vel=None):
        """A NEW note (new id) like this one, with some fields changed: copies keep their MPC track and level."""
        return Note(self.pad if pad is None else pad, self.tick if tick is None else tick,
                    self.length if length is None else length, self.vel if vel is None else vel,
                    track=self.track, level=self.level)

    def to_json(self):
        j = [self.pad, self.tick, self.length, self.vel]
        return j + [self.track, self.level] if (self.track or self.level) else j

    @property
    def end(self):
        return self.tick + self.length


class Pattern(QObject):
    """One grid: notes on the 48 pads (A01..D12), a length in bars, a tempo."""
    changed = Signal()

    def __init__(self, name="Pattern 1", bars=2, tempo=92.0, beats=4):
        super().__init__()
        self.name, self.bars, self.tempo, self.beats = name, bars, tempo, beats
        self.notes = {}
        self.tracks = {}          # MPC track number -> {"name", "program", "muted"} (patterns read from the MPC)

    @property
    def length(self):
        return self.bars * self.beats * PPQ

    def set_note(self, n):
        self.notes[n.id] = n

    def remove(self, nid):
        self.notes.pop(nid, None)

    def sorted(self):
        return sorted(self.notes.values(), key=lambda n: (n.tick, n.pad))

    def is_muted(self, n):
        t = self.tracks.get(n.track)
        return bool(t and t["muted"])

    def to_json(self):
        d = {"name": self.name, "bars": self.bars, "tempo": self.tempo, "beats": self.beats,
             "notes": [n.to_json() for n in self.sorted()]}
        if self.tracks:
            d["tracks"] = {str(k): v for k, v in self.tracks.items()}
        return d

    def load_json(self, d):
        self.name, self.bars, self.tempo, self.beats = d["name"], d["bars"], d["tempo"], d.get("beats", 4)
        self.notes = {}
        for j in d["notes"]:                  # [pad, tick, length, vel] or [..., track, level]
            self.set_note(Note(*j[:4], track=j[4] if len(j) > 4 else 0, level=j[5] if len(j) > 5 else 0))
        self.tracks = {int(k): v for k, v in d.get("tracks", {}).items()}
        self.changed.emit()


# ------------------------------------------------------------------ actions
class Action:
    kind = "edit"

    def __init__(self, label):
        self.label = label

    def do(self):
        pass

    def undo(self):
        pass


class NotesEdit(Action):
    """Generic note change. before = notes as they were (removed or changed), after = as they become.
    Add: before=[], Delete: after=[], Move/resize/velocity: same ids in both."""

    def __init__(self, label, pattern, before, after):
        super().__init__(label)
        self.p = pattern
        self.before = [n.copy() for n in before]
        self.after = [n.copy() for n in after]

    def do(self):
        for n in self.before:
            self.p.remove(n.id)
        for n in self.after:
            self.p.set_note(n.copy())
        self.p.changed.emit()

    def undo(self):
        for n in self.after:
            self.p.remove(n.id)
        for n in self.before:
            self.p.set_note(n.copy())
        self.p.changed.emit()


class SetAttr(Action):
    def __init__(self, label, obj, attr, old, new, signal=None):
        super().__init__(label)
        self.obj, self.attr, self.old, self.new, self.signal = obj, attr, old, new, signal

    def do(self):
        setattr(self.obj, self.attr, self.new)
        if self.signal:
            self.signal.emit()

    def undo(self):
        setattr(self.obj, self.attr, self.old)
        if self.signal:
            self.signal.emit()


class Entry:
    __slots__ = ("label", "kind", "time", "action", "applied", "who")

    def __init__(self, label, kind, action=None, who="me", t=None):
        self.label, self.kind, self.action, self.who = label, kind, action, who
        self.time = t or time.time()
        self.applied = True


class History(QObject):
    changed = Signal()

    def __init__(self, limit=5000):
        super().__init__()
        self.entries = []
        self.limit = limit
        self.who = "me"

    # ---- undoable edits
    def push(self, action, already_done=False):
        """Run an action (unless it already happened, e.g. a drag) and put it on the history."""
        # a new edit after some undos drops the undone (redo) edits, like every editor
        self.entries = [e for e in self.entries if e.kind != "edit" or e.applied]
        if not already_done:
            action.do()
        self.entries.append(Entry(action.label, "edit", action, self.who))
        self._trim()
        self.changed.emit()

    def log(self, label, kind="mpc"):
        """Informational entry (MPC button, pad, connection...). Repeats of the same thing within 1.5 s are merged."""
        if self.entries:
            last = self.entries[-1]
            if last.kind == kind and last.label.split(" ×")[0] == label and time.time() - last.time < 1.5:
                n = int(last.label.split(" ×")[1]) + 1 if " ×" in last.label else 2
                last.label = f"{label} ×{n}"
                last.time = time.time()
                self.changed.emit()
                return
        self.entries.append(Entry(label, kind, None, self.who))
        self._trim()
        self.changed.emit()

    def _trim(self):
        if len(self.entries) > self.limit:
            self.entries = self.entries[-self.limit:]

    def can_undo(self):
        return any(e.kind == "edit" and e.applied for e in self.entries)

    def can_redo(self):
        return any(e.kind == "edit" and not e.applied for e in self.entries)

    def undo(self):
        for e in reversed(self.entries):
            if e.kind == "edit" and e.applied:
                e.action.undo()
                e.applied = False
                self.changed.emit()
                return e.label
        return None

    def redo(self):
        for e in self.entries:
            if e.kind == "edit" and not e.applied:
                e.action.do()
                e.applied = True
                self.changed.emit()
                return e.label
        return None

    def jump(self, index):
        """Make entry 'index' the last applied edit: undo everything after it, redo everything up to it."""
        if not (0 <= index < len(self.entries)):
            return
        target = self.entries[index]
        if target.kind != "edit":
            # jump to the edit state at that moment in time: the last edit at or before it
            edits = [i for i in range(index + 1) if self.entries[i].kind == "edit"]
            if not edits:
                while self.undo():
                    pass
                return
            index = edits[-1]
        for i in range(len(self.entries) - 1, index, -1):
            e = self.entries[i]
            if e.kind == "edit" and e.applied:
                e.action.undo()
                e.applied = False
        for i in range(0, index + 1):
            e = self.entries[i]
            if e.kind == "edit" and not e.applied:
                e.action.do()
                e.applied = True
        self.changed.emit()

    def clear_log(self):
        self.entries = [e for e in self.entries if e.kind == "edit"]
        self.changed.emit()

    def to_json(self):
        return [{"label": e.label, "kind": e.kind, "time": e.time, "who": e.who, "applied": e.applied}
                for e in self.entries]


class Project(QObject):
    """What gets saved: the patterns + the history (as a readable log; the undo steps live only in this session)."""
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.patterns = [Pattern()]
        self.current = 0
        self.history = History()
        self.path = None
        self.old_log = []          # history of earlier sessions (loaded from the file, read-only)

    @property
    def pattern(self):
        return self.patterns[self.current]

    def save(self, path):
        data = {"app": "duncehatOS", "version": 1, "saved": time.time(),
                "patterns": [p.to_json() for p in self.patterns], "current": self.current,
                "history": self.old_log + self.history.to_json()}
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        self.path = path

    def load(self, path):
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        self.patterns = []
        for d in data["patterns"]:
            p = Pattern()
            p.load_json(d)
            self.patterns.append(p)
        self.current = min(data.get("current", 0), len(self.patterns) - 1)
        self.old_log = data.get("history", [])
        self.history.entries = []
        self.history.changed.emit()
        self.path = path
        self.changed.emit()
