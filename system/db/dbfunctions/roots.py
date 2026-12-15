r"""The root folders (the root_folders table): where each one is and what
processing may do to its files. The table is read once and cached; call
refresh_roots() after changing it (add_new_items() does at the start of
every scan for new files).

A root's relpath is the path after \\<NETWORK_IP>\ (e.g.
PSIMain\PSI_Files\Locomotive_Scans). A file is at
\\<ip>\ + root_folders.relpath + files.relpath.
"""
import os, threading
from pathlib import Path, PureWindowsPath

# strictness: what processing may do to a root's files (root_folders.strictness)
MOVE_AND_RENAME = 1      # Claude may rename scanner default names and file top-level files into folders
RENAME_ONLY = 2          # scanner default names may be renamed; nothing is moved
NO_CHANGES = 3           # never renamed or moved (the table's default)

_lock = threading.Lock()
_roots = None            # list of dicts, see load_roots()


def network_ip() -> str:
    return os.environ.get("NETWORK_IP", "").strip()


def root_relpath(path) -> str:
    r"""The part of a full \\<ip>\... path after the ip, with backslashes."""
    parts = PureWindowsPath(str(path)).parts
    # parts[0] is the UNC anchor \\<ip>\<share>\ ; keep the share name
    anchor = parts[0].strip("\\").split("\\", 1)
    rest = ([anchor[1]] if len(anchor) > 1 and anchor[1] else []) + list(parts[1:])
    return "\\".join(p.strip("\\") for p in rest if p.strip("\\"))


def full_root_path(relpath: str) -> Path:
    r"""\\<ip>\ + a root's relpath."""
    rel = str(relpath).replace("/", "\\").strip("\\")
    return Path(rf"\\{network_ip()}\{rel}")


def _read() -> list[dict]:
    from system.db.dbfunctions.database import connect
    from system.db.dbfunctions.helpers import parse_tracked_types
    with connect() as conn:
        # SELECT *: file_types_tracked may not be there in an older docs.db
        rows = conn.execute("SELECT * FROM root_folders ORDER BY id").fetchall()
    out = []
    for r in rows:
        name = r["root_name"] or PureWindowsPath(str(r["relpath"]).replace("/", "\\")).name
        tracked = r["file_types_tracked"] if "file_types_tracked" in r.keys() else None
        out.append({"id": r["id"], "relpath": r["relpath"], "root_name": name,
                    "strictness": NO_CHANGES if r["strictness"] is None else int(r["strictness"]),
                    # extensions ingest picks up here (".pdf", ...); None = every accepted type
                    "file_types": parse_tracked_types(tracked),
                    "path": full_root_path(r["relpath"])})
    return out


def refresh_roots() -> list[dict]:
    global _roots
    with _lock:
        _roots = _read()
        return list(_roots)


def load_roots() -> list[dict]:
    """[{"id", "relpath", "root_name", "strictness", "file_types", "path"}, ...] from root_folders."""
    global _roots
    with _lock:
        if _roots is None:
            _roots = _read()
        return list(_roots)


def _find(match):
    """The first cached root that matches; when none does, the table is read
    again once (a root added since the cache was filled, e.g. by /manager/add_root)."""
    root = next((r for r in load_roots() if match(r)), None)
    if root is None:
        root = next((r for r in refresh_roots() if match(r)), None)
    return root


def root_by_id(root_id):
    try:
        root_id = int(root_id)
    except (TypeError, ValueError):
        return None
    return _find(lambda r: r["id"] == root_id)


def root_by_name(name):
    if not isinstance(name, str) or not name:
        return None
    return _find(lambda r: r["root_name"].casefold() == name.casefold())


def root_of_row(row):
    """The root of a files/folders row (dict, Series or sqlite3.Row): by
    root_folder_id when the row has one, else by its root_folder name."""
    keys = row.keys() if hasattr(row, "keys") else ()
    root = None
    if "root_folder_id" in keys:
        value = row["root_folder_id"]
        if value is not None and value == value:          # NaN from pandas
            root = root_by_id(value)
    if root is None and "root_folder" in keys:
        root = root_by_name(row["root_folder"])
    return root


def strictness_of(root_name=None, root_id=None) -> int:
    """A root's strictness; NO_CHANGES when the root isn't in the table."""
    root = root_by_id(root_id) if root_id is not None else root_by_name(root_name)
    return root["strictness"] if root else NO_CHANGES


def can_rename(strictness) -> bool:
    return strictness is not None and int(strictness) <= RENAME_ONLY


def can_move(strictness) -> bool:
    return strictness is not None and int(strictness) <= MOVE_AND_RENAME
