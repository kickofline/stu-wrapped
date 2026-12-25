#!/usr/bin/env python3
"""Delete everything saved about one student: guest logins, phones, statements, Wrappeds and their
pictures, campus stats, runs and analytics.

Dry run by default; --apply deletes for good, with no backup. Prints counts only. Records are
matched on the student ID Flex Bucks gave. An inbox that also served another student only loses
this student's part.
"""
import argparse
import json
import os
import re
import sys
from contextlib import closing

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import analytics  # noqa: E402
import app  # noqa: E402
import mailbox  # noqa: E402
import nightly  # noqa: E402
import state  # noqa: E402


def _load(folder: str) -> dict[str, dict]:
    """{path: contents} of a folder's JSON files."""
    found = {}
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if name.endswith(".json"):
            path = os.path.join(folder, name)
            try:
                with open(path, encoding="utf-8") as f:
                    value = json.load(f)
            except (OSError, ValueError):
                continue
            if isinstance(value, dict):
                found[path] = value
    return found


def forget(student: str, apply: bool = False) -> dict[str, int]:
    """What was (or would be) deleted, by kind."""
    if not re.fullmatch(r"\d{5}", student):
        raise ValueError("invalid student ID")
    logins, runs, results = _load(mailbox.CREDENTIALS_DIR), _load(app.ARCHIVE_DIR), _load(app.RESULTS_DIR)
    owner = lambda result: (result.get("metadata") or {}).get("student_id")
    tag_of = lambda path: os.path.basename(path).removesuffix(".json")
    with closing(state.connect()) as con:
        phones = [(row["tag"], row["student"]) for row in con.execute("SELECT tag, student FROM devices")]
        read = [(row["tag"], row["student"]) for row in con.execute("SELECT tag, student FROM dining")]
    used = {(tag_of(path), login.get("student_id")) for path, login in logins.items()}
    used |= {(run.get("inbox"), run.get("student_id")) for run in runs.values()} | {*phones, *read}
    tags = {tag for tag, who in used if tag and who == student} - {tag for tag, who in used if who and who != student}
    shares = {tag_of(path) for path, result in results.items() if owner(result) == student}
    pictures = [os.path.join(app.OG_DIR, name) for name in (os.listdir(app.OG_DIR) if os.path.isdir(app.OG_DIR) else [])
                if name[:12] in shares]  # a share ID is always 12 characters
    files = {
        "logins": [path for path, login in logins.items()
                   if login.get("student_id") == student or (not login.get("student_id") and tag_of(path) in tags)],
        "archived runs": [path for path, run in runs.items() if run.get("student_id") == student],
        "wrappeds": [path for path, result in results.items() if owner(result) == student],
        "pictures": pictures,
        "latest statements": [path for path in _load(nightly.LATEST_DIR) if path.endswith(f"-{student}.json")],
    }
    counts = {kind: len(paths) for kind, paths in files.items()}
    if apply:
        for path in sum(files.values(), []):
            os.remove(path)

    with app._stats_lock:
        stats = app._read_stats()
        counts["campus stats"] = sum(group.pop(student, None) is not None
                                     for group in (stats["students"], *stats.get("past", {}).values()))
        if apply and counts["campus stats"]:
            app._save_stats(stats)

    marks = lambda values: ",".join("?" * len(values))
    tags, shares = sorted(tags), sorted(shares)
    visitors = [analytics.visitor_id(tag) for tag in tags]
    inbox, shared = f"tag IN ({marks(tags)})", f"share_id IN ({marks(shares)})"
    for connect, table, where, args in [
        (state.connect, "jobs", f"{inbox} OR {shared}", [*tags, *shares]),
        (state.connect, "handoffs", inbox, tags),
        (state.connect, "devices", f"student = ? OR (student IS NULL AND {inbox})", [student, *tags]),
        (state.connect, "dining", f"student = ? OR (student IS NULL AND {inbox})", [student, *tags]),
        (state.connect, "nightly", inbox, tags),
        (analytics.connect, "events", f"student = ? OR {shared} OR (student IS NULL AND visitor IN ({marks(visitors)}))",
         [student, *shares, *visitors]),
        (analytics.connect, "students", "student_id = ?", [student]),
    ]:
        with closing(connect()) as con:
            con.execute("PRAGMA secure_delete = ON")
            counts[table] = con.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", args).fetchone()[0]
            if apply:
                con.execute(f"DELETE FROM {table} WHERE {where}", args)
                con.commit()
                con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("student", help="five-digit student ID")
    parser.add_argument("--apply", action="store_true", help="delete for good")
    args = parser.parse_args()
    for kind, count in forget(args.student, args.apply).items():
        print(f"{kind}: {count}")
    print("deleted" if args.apply else "dry run only; run again with --apply")


if __name__ == "__main__":
    main()
