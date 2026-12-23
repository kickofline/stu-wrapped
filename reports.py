"""Error reports from the Better INFO iPhone app: an INFO page changed and the app can't read it.
They say which page and what its tables look like, never what is on it or who sent it."""
import re
import threading
import time
from contextlib import closing

import state

LIMIT, WINDOW = 120, 600     # reports across everyone
MAX_KINDS = 500              # different problems kept; the oldest go first
_FIELDS = {
    "page": re.compile(r"[a-z0-9-]{1,40}"),
    "problem": re.compile(r"[A-Za-z0-9 -]{1,60}"),
    "app": re.compile(r"[0-9.]{1,12} \([0-9]{1,14}\)"),
    "ios": re.compile(r"[0-9.]{1,10}"),
    "layout": re.compile(r"[A-Za-z0-9 :;,#/&-]{0,400}"),
}
_recent: list[float] = []
_lock = threading.Lock()


def add(data) -> bool:
    """Count one report. False when it isn't one, or there are too many right now."""
    if not isinstance(data, dict):
        return False
    values = {name: data.get(name) for name in _FIELDS}
    if not all(isinstance(value, str) and _FIELDS[name].fullmatch(value) for name, value in values.items()):
        return False
    now = time.time()
    with _lock:
        _recent[:] = [t for t in _recent if t > now - WINDOW]
        if len(_recent) >= LIMIT:
            return False
        _recent.append(now)
    with closing(state.connect()) as con:
        con.execute("""INSERT INTO app_reports (page, problem, app, ios, layout, first_seen, last_seen, count)
                       VALUES (:page, :problem, :app, :ios, :layout, :now, :now, 1)
                       ON CONFLICT (page, problem, app, layout) DO UPDATE SET last_seen = :now, ios = :ios, count = count + 1""",
                    {**values, "now": now})
        con.execute("DELETE FROM app_reports WHERE rowid NOT IN (SELECT rowid FROM app_reports ORDER BY last_seen DESC LIMIT ?)", (MAX_KINDS,))
    return True


def latest() -> list[dict]:
    with closing(state.connect()) as con:
        return [dict(row) for row in con.execute("SELECT * FROM app_reports ORDER BY last_seen DESC LIMIT 100")]
