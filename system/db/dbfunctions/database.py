"""The core of docs.db: the connection, schema upgrades, status constants and meta.
Replaces the old tree.csv tracker. The rest of the reads and writes are split by
table: files.py, folders.py, batches.py, chunks.py, queries/queries.py; small
shared helpers are in helpers.py. Import each name from the module that defines it.

Lists of files come back as pandas DataFrames (pd.read_sql_query) with the
column names the rest of the app already used: id (the file's uuid),
relpath, file, status, batch_id (the Message Batches id), error.

docs.db sits on a network share, so each call opens a short-lived connection
(no WAL mode; it doesn't work over SMB). Run one copy of the app at a time.
"""

import os, shutil, sqlite3, threading
from contextlib import contextmanager
import pandas as pd

from system.db.schema import SCHEMA, ADDED_COLUMNS, INDEXES_ON_ADDED, CHUNK_SCHEMA
from system.paths import DB_PATH, DOCUMENTS_DIR, ROOTS

UNSCANNED, SCANNED, IN_PROGRESS, FAILED, DUPLICATE = "unscanned", "scanned", "in progress", "failed", "duplicate"
SKIPPED = "skipped"      # older rows: files that weren't PDFs used to be set aside; every type goes to Claude now
UNKNOWN_BATCH = "unknown"

# files.chunk_status values ('' = never chunked)
CHUNK_QUEUED, CHUNK_DONE, CHUNK_FAILED = "queued", "done", "failed"

# files.ocr_status / ocr_service values (same as migrations/add_ocr_columns.py in scan-manager)
OCR_SCANNED, NO_OCR = "scanned", "no ocr"
OCR_BY_SCANNER, OCR_BY_CLAUDE = "scanner", "claude"



def _system_version():
    """SYSTEM_VERSION from .env as an int, or None when it isn't set."""
    v = os.environ.get("SYSTEM_VERSION", "").strip()
    return int(v) if v.isdigit() else None

SYSTEM_VERSION = _system_version()


WORK_LOCK = threading.RLock()

_schema_ready = False




@contextmanager
def connect():
    """A connection that commits when the block ends (or rolls back on an error)."""
    global _schema_ready
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        if not _schema_ready:
            conn.executescript(SCHEMA)
            add_missing_columns(conn)
            migrate_folders_to_roots(conn)
            seed_root_folders(conn)
            fill_in_roots(conn)
            conn.executescript(INDEXES_ON_ADDED)
            conn.executescript(CHUNK_SCHEMA)
            _schema_ready = True
        with conn:
            yield conn
    finally:
        conn.close()


def add_missing_columns(conn) -> None:
    """Bring a docs.db made by an older version up to the current columns."""
    for table, columns in ADDED_COLUMNS.items():
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, definition in columns.items():
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
    conn.commit()


MAIN_ROOT = DOCUMENTS_DIR.name    


def _folders_relpath_is_unique(conn) -> bool:
    """True for a folders table from before roots: relpath alone is UNIQUE."""
    for idx in conn.execute("PRAGMA index_list(folders)").fetchall():
        if idx["unique"]:
            cols = [c["name"] for c in conn.execute(f"PRAGMA index_info('{idx['name']}')")]
            if cols == ["relpath"]:
                return True
    return False


def migrate_folders_to_roots(conn) -> None:
    """Older docs.db files made folders.relpath UNIQUE on its own, so the same
    folder path in two roots couldn't both have a row (INSERT OR IGNORE quietly
    merged them). Rebuild the table once with UNIQUE (root_folder, relpath),
    keeping every folder_id so files.folder_id and parent_id still point right.
    A copy of docs.db is saved next to it first."""
    if not _folders_relpath_is_unique(conn):
        return
    backup = DB_PATH.with_name(DB_PATH.stem + ".before-roots" + DB_PATH.suffix)
    conn.commit()
    if not backup.exists():
        shutil.copy2(DB_PATH, backup)
        print(f"Saved a copy of docs.db before updating the folders table: {backup}")
    cols = ("folder_id, relpath, name, parent_id, has_new_files, uploaded_to_sharepoint,"
            " sharepoint_id, root_folder, sharepoint_name")
    conn.execute("PRAGMA foreign_keys = OFF")  
    try:
        conn.executescript(f"""
            BEGIN;
            CREATE TABLE folders_new (
                folder_id     INTEGER PRIMARY KEY AUTOINCREMENT,
                relpath       TEXT NOT NULL,
                name          TEXT NOT NULL,
                parent_id     INTEGER REFERENCES folders (folder_id) ON DELETE CASCADE,
                has_new_files INTEGER NOT NULL DEFAULT 0,
                uploaded_to_sharepoint INTEGER NOT NULL DEFAULT 0,
                sharepoint_id TEXT,
                root_folder   TEXT NOT NULL DEFAULT '',
                sharepoint_name TEXT,
                UNIQUE (root_folder, relpath)
            );
            INSERT INTO folders_new ({cols}) SELECT {cols} FROM folders;
            DROP TABLE folders;
            ALTER TABLE folders_new RENAME TO folders;
            COMMIT;
        """)
        bad = conn.execute("PRAGMA foreign_key_check").fetchall()
        if bad:
            print(f"  warning: {len(bad)} rows point at a missing row after the folders update")
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    print("docs.db: folders can now have the same path in different roots")


def seed_root_folders(conn) -> None:
    """A docs.db with an empty root_folders table (a new one) gets the two
    roots from system/paths.py: the documents folder (strictness 1) and the
    others (strictness 3). A table that has rows is left alone."""
    if conn.execute("SELECT 1 FROM root_folders LIMIT 1").fetchone():
        return
    from system.db.dbfunctions.roots import root_relpath
    for root in ROOTS:
        conn.execute("INSERT OR IGNORE INTO root_folders (relpath, strictness, root_name) VALUES (?, ?, ?)",
                     (root_relpath(root), 1 if root == DOCUMENTS_DIR else 3, root.name))
    conn.commit()
    print("docs.db: root_folders was empty, added " + ", ".join(r.name for r in ROOTS))


def fill_in_roots(conn) -> None:
    """Keep root_folder (the root's name) and root_folder_id in step on files
    and folders: rows with only one of them get the other from root_folders.
    Rows with neither are left as they are (and counted), never guessed.
    Every folder's SharePoint name defaults to its own name."""
    for table in ("folders", "files"):
        conn.execute(f"UPDATE {table} SET root_folder_id = (SELECT r.id FROM root_folders r"
                     f" WHERE r.root_name = {table}.root_folder)"
                     f" WHERE root_folder_id IS NULL AND COALESCE(root_folder, '') != ''")
        conn.execute(f"UPDATE {table} SET root_folder = (SELECT r.root_name FROM root_folders r"
                     f" WHERE r.id = {table}.root_folder_id)"
                     f" WHERE COALESCE(root_folder, '') = '' AND root_folder_id IS NOT NULL")
        n = conn.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE root_folder_id IS NULL").fetchone()["n"]
        if n:
            print(f"docs.db: {n} {table} rows have no root (root_folder_id); check them")
    conn.execute("UPDATE folders SET sharepoint_name = name WHERE sharepoint_name IS NULL")
    conn.commit()


def init_db() -> None:
    with connect():
        pass


def read_df(sql: str, params=()) -> pd.DataFrame:
    with connect() as conn:
        return pd.read_sql_query(sql, conn, params=params)


# ---------- meta ----------

def get_meta(key: str, default=None):
    with connect() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(key: str, value: str, conn=None) -> None:
    sql = "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value"
    if conn is not None:
        conn.execute(sql, (key, value))
        return
    with connect() as c:
        c.execute(sql, (key, value))


# ---------- helpers ----------
# now(), rel(), sha256_of() and the other small helpers are in dbfunctions/helpers.py







# ---------- finding files ----------


def get_folder(folder_id: int):
    """One folder row as a dict (folder_id, relpath, name, parent_id, ...), or None."""
    with connect() as conn:
        row = conn.execute("SELECT * FROM folders WHERE folder_id = ?", (folder_id,)).fetchone()
    return dict(row) if row else None


def load_folders() -> list[str]:
    """Folders Claude can file documents into: the folders of roots whose
    strictness allows moving (root_folders.strictness 1). processRequest only
    moves a file that sits at the top of such a root, into a folder of that
    same root; files in the other roots stay where they are."""
    with connect() as conn:
        return [r["relpath"] for r in conn.execute(
            "SELECT DISTINCT f.relpath FROM folders f JOIN root_folders r ON r.id = f.root_folder_id"
            " WHERE COALESCE(r.strictness, 3) <= 1 ORDER BY f.relpath")]

def get_folders() -> pd.DataFrame:
    return read_df("SELECT * FROM folders ORDER BY name")


def get_folders_added_to_sharepoint() -> list[dict]:
    """[{"folder_id", "root_folder", "relpath", "name", "sharepoint_name", "sharepoint_id"}, ...]
    for folders already on SharePoint."""
    with connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT folder_id, root_folder, relpath, name, sharepoint_name, sharepoint_id FROM folders"
            " WHERE uploaded_to_sharepoint = 1")]


def status_counts() -> dict:
    with connect() as conn:
        return {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) AS n FROM files GROUP BY status")}


# ---------- updating files ----------




# ---------- SharePoint tracking (no uploading here, just the record) ----------
# A rescan (mark_processed) sets a file back to "not on SharePoint", since
# the copy there would be out of date.


#keep this here since it can be used for files and folders
def sharepoint_owner(sp_id: str):
    """("folder", folder_id) or ("file", uuid) of the docs.db row that has this
    SharePoint id, or None when no row does."""
    with connect() as conn:
        row = conn.execute("SELECT folder_id FROM folders WHERE sharepoint_id = ?", (sp_id,)).fetchone()
        if row:
            return "folder", row["folder_id"]
        row = conn.execute("SELECT uuid FROM files WHERE sharepoint_id = ?", (sp_id,)).fetchone()
        return ("file", row["uuid"]) if row else None





def clear_sharepoint(file_ids=(), folder_ids=()) -> None:
    """Mark files (uuids) and folders (folder_ids) as not on SharePoint again."""
    with connect() as conn:
        conn.executemany("UPDATE files SET uploaded_to_sharepoint = 0, sharepoint_id = NULL,"
                         " sharepoint_tagged = 0 WHERE uuid = ?",
                         [(i,) for i in file_ids])
        conn.executemany("UPDATE folders SET uploaded_to_sharepoint = 0, sharepoint_id = NULL WHERE folder_id = ?",
                         [(i,) for i in folder_ids])









# ---------- OCR pages (see processing/ocr.py) ----------

#I have files for doc intel now so idk if i even need this

def files_for_ocr() -> pd.DataFrame:
    """Unscanned files with their current OCR stamp ('' when never read)."""
    return read_df("SELECT uuid AS id, relpath, root_folder, root_folder_id, ocr_stamp FROM files"
                   " WHERE status = ? AND COALESCE(tracked, 1) = 1 ORDER BY relpath", (UNSCANNED,))







# ---------- file list for the UI: LIST_COLUMNS and list_files() are in queries/queries.py ----------





# ---------- search chunks: see chunks.py; record_run_usage() is in batches.py ----------


