import asyncio
import sqlite3
import traceback
from contextlib import closing
from pathlib import Path

# The repo's top folder is the import root (main.py runs "services.api.api:app" from there),
# so imports start at services. / system. / workers.
from services.api.search import _db_path
from system.db.dbfunctions.queries.queries import LISTING_COLUMNS, duplicate_group
from system.db.dbfunctions.database import connect
from system.db.dbfunctions.helpers import FILE_TYPE_GROUPS, tracked_types_json, tracked_groups
from services.SharePoint.SharePointApi import delete_from_sharepoint_by_id


def get_file_data_from_chunk_id(chunk_uuid: str) -> dict | None:
    """The file (and its folder) a chunk came from. None when the chunk or file is gone."""
    # _db_path is a function: it returns docs.db in the server's docs_db folder
    with closing(sqlite3.connect(_db_path())) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()

        row = cur.execute(
            "SELECT file_id FROM chunks WHERE chunk_uuid = ?", (chunk_uuid,)
        ).fetchone()
        if row is None:
            return None

        file = cur.execute(
            "SELECT * FROM files WHERE file_id = ?", (row["file_id"],)
        ).fetchone()
        if file is None:
            return None
        file = dict(file)

        folder = None
        if file.get("folder_id") is not None:
            try:
                folder = cur.execute(
                    "SELECT * FROM folders WHERE folder_id = ?", (file["folder_id"],)
                ).fetchone()
            except sqlite3.OperationalError:
                folder = None  # no folders table: just leave the name out

    return {
        "file_id": file.get("file_id"),
        "uuid": file.get("uuid"),
        "current_name": file.get("current_name"),
        "folder_id": file.get("folder_id"),
        "doc_type": file.get("doc_type"),
        # the column is relpath (see search.py), rel_path was a KeyError
        "rel_path": file.get("relpath", file.get("rel_path")),
        "sharepoint_id": file.get("sharepoint_id"),
        "folder_name": folder["name"] if folder else None,
    }



def get_file_data(file_id: str):
    """relpath, root_folder and current_name of a file (by uuid); file_path() gives where it is."""
    with closing(sqlite3.connect(_db_path())) as conn:
        conn.row_factory = sqlite3.Row      # file_path() reads the row by column name
        return conn.execute("SELECT relpath, root_folder, current_name FROM files WHERE uuid = ?",
                            (file_id,)).fetchone()

def get_file_data_sp(sharepoint_id: str):
    """relpath, root_folder and current_name of a file (by sp_id); file_path() gives where it is."""
    with closing(sqlite3.connect(_db_path())) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute("SELECT relpath, root_folder, current_name FROM files WHERE sharepoint_id = ?",
                            (sharepoint_id,)).fetchone()



def get_file_data_display(file_id: str):
    with closing(sqlite3.connect(_db_path())) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute("SELECT relpath, root_folder, current_name FROM files WHERE sharepoint_id = ?",
                            (file_id,)).fetchone()



#this will basically be my new initial load call. Then I will need a new folder call
# we get their department. Since my department info is not perfect may need some if's here in order to make it work with whatever role data is in the ms graph for each user
def seperate_departments(d):
    departments = []
    parts = d.split(";")
    for p in parts:
        departments.append(p.strip())
    return departments

#then somehow get recent files. then in the query we will have to append anything that we need from sharepoint. Definitely the url to the item in sharepoint. The thumbnail, and probably download url, even though i don't use it as much i think i still do for file downloads plus that lets us track number of downloads easier

def new_initial_load():
    #Actually I take a lot of this back, let's just load around 200 at a time like before but 
    num_rows = 0
    target_rows = 200
    with closing(sqlite3.connect(_db_path())) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM file WHERE sharepoint_id IS NOT NULL"
        ).fetchall()


#this actually uses uuid
def get_duplicate_pair(file_id: str):
    """The clicked file first, then every tracked file with the same content, matched on
    sha256 or original_footprint (queries.duplicate_group: each file once, so the same
    pair never shows twice). The same shape as /manager/files. [] when there is no such file."""
    with connect() as conn:
        return duplicate_group(conn, file_id) or []



class UntrackError(Exception):
    """set_untracked failed; status is the HTTP status the route should answer with."""
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _graph_error_text(e: Exception) -> tuple[int | None, str]:
    """(HTTP status, message) of a Graph SDK error (kiota APIError / ODataError), or of any exception."""
    code = getattr(e, "response_status_code", None)
    odata = getattr(e, "error", None)
    msg = getattr(odata, "message", None) or getattr(e, "message", None) or str(e) or type(e).__name__
    return code, msg


def set_untracked(uuid: str) -> dict:
    """Delete the file from SharePoint (if it is there), then mark it untracked.
    Raises UntrackError, and leaves the row unchanged, when the SharePoint delete fails."""
    with closing(sqlite3.connect(_db_path())) as conn:
        conn.row_factory = sqlite3.Row
        file = conn.execute(
            "SELECT uploaded_to_sharepoint, sharepoint_id FROM files WHERE uuid = ?",
            (uuid,),
        ).fetchone()

    if file is None:
        raise UntrackError(404, f"No file with id {uuid}")

    deleted = False
    if file["uploaded_to_sharepoint"] == 1:
        spid = file["sharepoint_id"]
        if not spid:
            raise UntrackError(409, "File is marked as on SharePoint but has no sharepoint_id, so it can't be deleted there")
        # delete_from_sharepoint_by_id is async: calling it without running it only made a
        # coroutine (a "never awaited" warning at most), so nothing was deleted and the row
        # was still cleared. This route is a sync def (FastAPI runs it in a worker thread,
        # with no event loop), so asyncio.run is safe here
        try:
            asyncio.run(delete_from_sharepoint_by_id(spid))
            deleted = True
        except Exception as e:
            code, msg = _graph_error_text(e)
            if code == 404:
                print(f"untrack {uuid}: SharePoint item {spid} was already gone")
            else:
                traceback.print_exc()
                raise UntrackError(502, f"SharePoint delete failed ({code or type(e).__name__}): {msg}") from e

    with closing(sqlite3.connect(_db_path())) as conn:
        conn.execute(
            "UPDATE files SET tracked = 0, uploaded_to_sharepoint = 0, sharepoint_id = NULL WHERE uuid = ?",
            (uuid,),
        )
        conn.commit()
    return {"id": uuid, "tracked": 0, "deleted_from_sharepoint": deleted}


def set_tracked(uuid: str) -> dict:
    """Track an untracked file again (the scan manager's Untracked tab). It keeps its
    status: an unscanned one waits to be processed, a scanned one goes up to SharePoint
    on the next sync (untracking took it off), a duplicate shows under Needs attention.
    Refused (UntrackError 409) when the file is gone from disk."""
    from system.paths import file_path
    with connect() as conn:
        row = conn.execute("SELECT * FROM files WHERE uuid = ?", (uuid,)).fetchone()
        if row is None:
            raise UntrackError(404, f"No file with id {uuid}")
        if not file_path(row).is_file():
            raise UntrackError(409, f"{row['current_name']} isn't on the network folder anymore, so it can't be tracked")
        conn.execute("UPDATE files SET tracked = 1 WHERE file_id = ?", (row["file_id"],))
    return {"id": uuid, "tracked": 1}


def untrack_duplicate_group(uuid: str) -> dict:
    """Untrack this file and every tracked file with the same content (the duplicate
    preview's "Untrack all"). Only when none of them is on SharePoint or in process;
    otherwise nothing changes (UntrackError 409) and the client says why."""
    with connect() as conn:
        group = duplicate_group(conn, uuid)
        if group is None:
            raise UntrackError(404, f"No file with id {uuid}")
        group = [g for g in group if g["tracked"]]
        on_sp = [g["name"] for g in group if g["uploaded_to_sharepoint"]]
        if on_sp:
            raise UntrackError(409, "On SharePoint, untrack it on its own first: " + ", ".join(on_sp))
        busy = [g["name"] for g in group if g["status"] == "in progress" or g["chunk_status"] == "queued"]
        if busy:
            raise UntrackError(409, "Still processing: " + ", ".join(busy))
        ids = [g["id"] for g in group]
        conn.executemany("UPDATE files SET tracked = 0 WHERE uuid = ?", [(i,) for i in ids])
    return {"untracked": ids}


# files that "Process with Claude" may send: never run, failed, or skipped (older non-PDF rows;
# every type goes to Claude now). submit_to_batch takes the same set when given file_ids
BATCHABLE_STATUSES = ("unscanned", "failed", "skipped")


def check_batch_ids(ids: list[str], busy: set[str]) -> tuple[list[str], list[dict]]:
    """Split the ids the scan manager sent into (accepted, rejected [{id, reason}]).
    A file already in process is rejected: status 'in progress' (at the Batch API),
    chunk_status 'queued' (waiting on a chunking batch), or in busy (a submit for it is
    still running, before its status changes)."""
    ids = list(dict.fromkeys(i for i in ids if i))
    if not ids:
        return [], []
    with closing(sqlite3.connect(_db_path())) as conn:
        conn.row_factory = sqlite3.Row
        rows = {r["uuid"]: r for r in conn.execute(
            "SELECT uuid, status, COALESCE(chunk_status, '') AS chunk_status,"
            " COALESCE(tracked, 1) AS tracked FROM files"
            f" WHERE uuid IN ({','.join('?' * len(ids))})", ids)}
    accepted, rejected = [], []
    for fid in ids:
        r = rows.get(fid)
        if r is None:
            reason = "not found"
        elif fid in busy:
            reason = "already being sent"
        elif not r["tracked"]:
            reason = "untracked"
        elif r["status"] == "in progress":
            reason = "already processing"
        elif r["chunk_status"] == "queued":
            reason = "already queued for chunking"
        elif r["status"] not in BATCHABLE_STATUSES:
            reason = f"already {r['status']}"
        else:
            accepted.append(fid)
            continue
        rejected.append({"id": fid, "reason": reason})
    return accepted, rejected



#takes uuid (most things in scan manager do)

#setting the others untracked is all set, the extras are sent through the untrack route from the client, this will just correct the new one where we need to set status to unscanned and error to None
def duplicate_fix(id):
     with closing(sqlite3.connect(_db_path())) as conn:
         conn.execute("UPDATE files SET status = ?, error = ? WHERE uuid = ?",
                      ("unscanned", "", id))
         conn.commit()


def get_root_folders():
      """Every root, plus file_types: the type groups it tracks (["all"] or e.g. ["pdf", "img"])."""
      with closing(sqlite3.connect(_db_path())) as conn:
          conn.row_factory = sqlite3.Row
          roots = [dict(row) for row in conn.execute("SELECT * FROM root_folders")]
      for r in roots:
          r["file_types"] = tracked_groups(r.get("file_types_tracked"))
      return roots


def file_type_groups() -> list[dict]:
    """The file types a root can track, for the root folder popup's dropdown
    (helpers.FILE_TYPE_GROUPS: the same list ingest checks)."""
    return [{"key": k, "label": g["label"], "extensions": [e.lstrip(".") for e in g["extensions"]]}
            for k, g in FILE_TYPE_GROUPS.items()]



class RootFolderError(ValueError):
    """add_root_folder refused the root; the message says why (send it back as a 400/409)."""


def add_root_folder(relpath, strictness, root_name, file_types=None):
    r"""Add a row to root_folders. relpath is the path after \\<ip>\ including the
    share (PSIMain\...). Refuses (RootFolderError) a root that is already there, one
    inside or around another root (its files would be ingested twice and all marked
    duplicate), and one whose name another root has (files/folders are matched to
    their root by root_folder name in several places, so names must be unique).
    file_types: group keys or extensions to pick up there (["all"] / None = every type),
    stored in file_types_tracked as extensions (helpers.tracked_types_json)."""
    from pathlib import PureWindowsPath
    from system.db.dbfunctions.roots import refresh_roots
    parts = [p for p in PureWindowsPath(str(relpath).replace("/", "\\")).parts if p not in ("", ".", "\\")]
    relpath = "\\".join(p.strip("\\") for p in parts)
    root_name = (root_name or (parts[-1] if parts else "")).strip()
    if len(parts) < 2 or not root_name:
        raise RootFolderError(f"Pick a folder inside the share, not {relpath!r}")
    if strictness not in (1, 2, 3):
        raise RootFolderError(f"strictness must be 1, 2 or 3, not {strictness!r}")
    try:
        types_json = tracked_types_json(file_types)
    except ValueError as e:
        raise RootFolderError(str(e))
    new = [p.casefold() for p in parts]
    with connect():
        pass        # brings an older docs.db up to date first (adds file_types_tracked)
    with closing(sqlite3.connect(_db_path())) as conn:
        conn.row_factory = sqlite3.Row
        for r in conn.execute("SELECT id, relpath, root_name FROM root_folders"):
            old = [p.casefold() for p in PureWindowsPath(str(r["relpath"]).replace("/", "\\")).parts]
            short = min(len(old), len(new))
            if old == new:
                raise RootFolderError(f"{relpath} is already a root")
            if old[:short] == new[:short]:
                raise RootFolderError(f"{relpath} is inside or around the root {r['relpath']}")
            if (r["root_name"] or "").casefold() == root_name.casefold():
                raise RootFolderError(f"Another root ({r['relpath']}) is already called {root_name!r}")
        cur = conn.execute(
            "INSERT INTO root_folders (root_name, relpath, strictness, file_types_tracked) VALUES (?, ?, ?, ?)",
            (root_name, relpath, strictness, types_json),
        )
        conn.commit()
        new_id = cur.lastrowid
    refresh_roots()
    return new_id
 





#Actually i may just be able to use this one rn



# def get_file_blob(uuid: str, spid: str):
#     path = ''
#     with closing(sqlite3.connect(_db_path())) as conn:
#         if uuid:
#             path = conn.execute("SELECT relpath FROM files WHERE uuid = ?", 
#                              (uuid,)).fetchone()
#         else:
#             path = conn.execute("SELECT relpath FROM files WHERE sharepoint_id = ?",
#                              (spid,)).fetchone()


#     fileDataBlob = Path(path).read_bytes()





