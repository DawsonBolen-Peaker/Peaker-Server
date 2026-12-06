r"""Clean up the rows the old relpath-based duplicate check made.

The old check marked a file "duplicate" by relpath, which made rows whose file
doesn't exist (e.g. a Locomotive_Scans file listed again under Product Info
Library). For every tracked row with status duplicate whose file is NOT on disk:
  1. find the real file: a row with the same relpath in another root whose file
     is on disk (Locomotive_Scans first)
  2. mark the real copies of that file (same sha256, still unscanned / failed /
     skipped, tracked) as duplicate of it; scanned files are never touched
  3. untrack the stale row (tracked = 0); nothing is deleted

Paths come from the root_folders table: \\<ip>\ + root_folders.relpath + files.relpath.

Run from the Peaker-Server folder (DB is docs_db/docs.db there; ip comes from .env):
    python -m other.integrations.correct_old_duplicates            # dry run: only prints
    python -m other.integrations.correct_old_duplicates --apply    # writes
or anywhere, with them given:
    python correct_old_duplicates.py --db C:\path\to\Peaker-Server\docs_db\docs.db --ip 192.0.0.200 [--apply]
or from another program:
    conn = connect(db_path); correct_old_duplicates(conn, ip, apply=True)
"""
import argparse, sqlite3
from pathlib import Path

MAIN_ROOT_NAME = "Locomotive_Scans"
CAN_MARK = ("unscanned", "failed", "skipped")      # statuses a copy may be changed from


def connect(db_path) -> sqlite3.Connection:
    """A connection whose rows can be read by column name (row["relpath"])."""
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def full_path(ip: str, root_relpath: str, relpath: str) -> Path:
    root = str(root_relpath).replace("/", "\\").strip("\\")
    rel = str(relpath).replace("/", "\\").strip("\\")
    return Path(rf"\\{ip}\{root}\{rel}")


def _check_columns(conn) -> None:
    have = {r["name"] for r in conn.execute("PRAGMA table_info(files)")}
    missing = {"tracked", "root_folder_id"} - have
    if missing:
        raise SystemExit(f"files has no {', '.join(sorted(missing))} column yet; run the server once"
                         " (init_db adds it) or add it first")


def missing_duplicates(conn, ip: str) -> list[dict]:
    """Tracked duplicate rows whose file isn't on disk, with their full path."""
    rows = conn.execute(
        "SELECT f.file_id, f.relpath, f.root_folder, f.sha256, r.relpath AS root_relpath"
        " FROM files f LEFT JOIN root_folders r ON r.id = f.root_folder_id"
        " WHERE f.status = ? AND COALESCE(f.tracked, 1) = 1 ORDER BY f.file_id",
        ("duplicate",)).fetchall()
    out = []
    for row in rows:
        if row["root_relpath"] is None:
            print(f"[no root] file_id {row['file_id']} {row['root_folder']}/{row['relpath']}: no root_folder_id, skipped")
            continue
        path = full_path(ip, row["root_relpath"], row["relpath"])
        if not path.is_file():
            out.append({**dict(row), "path": path})
    return out


def get_original(conn, ip: str, ghost: dict):
    """The row with the same relpath in another root whose file is on disk
    (Locomotive_Scans first), or None."""
    rows = conn.execute(
        "SELECT f.file_id, f.relpath, f.root_folder, f.sha256, f.status, r.relpath AS root_relpath"
        " FROM files f JOIN root_folders r ON r.id = f.root_folder_id"
        " WHERE f.relpath = ? AND f.file_id != ?"
        " ORDER BY (r.root_name = ?) DESC, f.file_id",
        (ghost["relpath"], ghost["file_id"], MAIN_ROOT_NAME)).fetchall()
    for row in rows:
        if full_path(ip, row["root_relpath"], row["relpath"]).is_file():
            return dict(row)
    return None


def mark_copies(conn, original: dict, ghost_id: int, apply: bool) -> int:
    """Mark the original's copies (same sha256, not yet scanned) as duplicates of it."""
    if not original["sha256"]:
        print(f"    original has no sha256, no copies marked")
        return 0
    copies = conn.execute(
        f"SELECT file_id, root_folder, relpath, status FROM files WHERE sha256 = ? AND file_id NOT IN (?, ?)"
        f" AND status IN ({','.join('?' * len(CAN_MARK))}) AND COALESCE(tracked, 1) = 1",
        (original["sha256"], original["file_id"], ghost_id, *CAN_MARK)).fetchall()
    for c in copies:
        print(f"    copy -> duplicate: file_id {c['file_id']} {c['root_folder']}/{c['relpath']} (was {c['status']})")
        if apply:
            conn.execute("UPDATE files SET status = 'duplicate', error = ? WHERE file_id = ?",
                         (f"same content as {original['root_folder']}/{original['relpath']}", c["file_id"]))
    return len(copies)


def untrack(conn, file_id: int, path: Path, apply: bool) -> None:
    """Set tracked = 0 instead of deleting the row."""
    if apply:
        conn.execute("UPDATE files SET tracked = 0, error = ? WHERE file_id = ?",
                     (f"untracked: old duplicate row, no file at {path}", file_id))


def correct_old_duplicates(conn, ip: str, apply: bool = False) -> dict:
    """Dry run unless apply=True. Returns counts."""
    _check_columns(conn)
    ghosts = missing_duplicates(conn, ip)
    counts = {"missing": len(ghosts), "originals_found": 0, "copies_marked": 0, "untracked": 0}
    for g in ghosts:
        print(f"[missing] file_id {g['file_id']} {g['root_folder']}/{g['relpath']}  ({g['path']})")
        original = get_original(conn, ip, g)
        if original is None:
            print("    no file with that relpath found in another root")
        else:
            counts["originals_found"] += 1
            print(f"    original: file_id {original['file_id']} {original['root_folder']}/{original['relpath']}"
                  f" ({original['status']})")
            if original["status"] == "duplicate":
                print("    note: the original is marked duplicate itself; check it by hand")
            counts["copies_marked"] += mark_copies(conn, original, g["file_id"], apply)
        untrack(conn, g["file_id"], g["path"], apply)
        counts["untracked"] += 1
    if apply:
        conn.commit()
    print(("Applied: " if apply else "Dry run (nothing written; use --apply): ")
          + f"{counts['missing']} duplicate rows with no file, {counts['originals_found']} originals found,"
          f" {counts['copies_marked']} copies marked duplicate, {counts['untracked']} rows untracked")
    return counts


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", help="docs.db path (default: docs_db/docs.db in the server folder)")
    ap.add_argument("--ip", help="network ip (default: NETWORK_IP from the server's .env)")
    ap.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    args = ap.parse_args()
    db, ip = args.db, args.ip
    if not db or not ip:
        from system.paths import DB_PATH, NETWORK_IP
        db, ip = db or DB_PATH, ip or NETWORK_IP
    conn = connect(db)
    try:
        correct_old_duplicates(conn, ip, apply=args.apply)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
