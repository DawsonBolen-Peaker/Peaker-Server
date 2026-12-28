from system.db.dbfunctions.database import connect, WORK_LOCK, UNSCANNED, IN_PROGRESS, FAILED, SKIPPED
from system.db.dbfunctions.files import get_file_path_by_id
from system.db.dbfunctions.helpers import now

#temps
# Temporary SharePoint copies of non-PDF files that aren't processed yet, so the client
# can show them in the Office viewer. This file is docs.db only; the uploading and deleting
# is in services/SharePoint/sharepoint_manager.py (sync_temps). It isn't imported up here:
# sharepoint_manager imports this file, so importing it back at the top was a circular import.

NOT_UPLOADED, UPLOADED, TEMP_FAILED, DELETED = "not uploaded", "uploaded", "failed", "deleted"

#deleted is just deleted from temps, so untracked or if it was uploaded to sharepoint
statuses = [UPLOADED, TEMP_FAILED, NOT_UPLOADED, DELETED]

# file statuses that mean "not processed yet", so there's no real SharePoint copy to show
NOT_PROCESSED = (UNSCANNED, IN_PROGRESS, FAILED, SKIPPED)
_not_processed_marks = ",".join("?" * len(NOT_PROCESSED))

# a file needs a temp while it's tracked, not a PDF, not processed and not on SharePoint
NEEDS_TEMP = f"""
      COALESCE(f.tracked, 1) = 1
  AND f.uploaded_to_sharepoint = 0
  AND f.status IN ({_not_processed_marks})
  AND lower(f.current_name) NOT LIKE '%.pdf'
"""

# a temp is done with once its file's real copy is on SharePoint, or the file is untracked.
# (A temp whose file row is gone is deleted with it: temps.file_id is ON DELETE CASCADE)
TEMP_DONE = """
      COALESCE(f.tracked, 1) = 0
   OR (f.uploaded_to_sharepoint = 1 AND f.sharepoint_id IS NOT NULL)
"""


def get_all_temps():
    with connect() as conn:
        temps = conn.execute("SELECT file_id, file_uuid FROM temps").fetchall()
    return temps


def update_temp_status(temp_id, status):
    if status not in statuses:
        return
    with connect() as conn:
        conn.execute(
            "UPDATE temps SET status = ?, updated_at = ? WHERE temp_id = ?",
            (status, now(), temp_id),
        )

#Can set to 1 or 0 depending on where this takes place
def update_temp_needed(n, uuid):
    with connect() as conn:
        conn.execute("UPDATE temps SET temp_needed = ? WHERE file_uuid = ?",
                     (n, uuid))

def add_temp(file_id, file_uuid, status, temp_needed):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO temps (file_id, file_uuid, status, temp_needed, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (file_id, file_uuid, status, temp_needed, now()),
        )


#unscanned, not pdf, and not on sharepoint. This adds the temp rows; sync_temps uploads them
def add_temps() -> int:
    """Add a temps row for every file that needs one and has none, and put back
    temps that were deleted when their file needs one again (it was tracked again,
    or rescanned). Returns how many files got a temp to upload."""
    with connect() as conn:
        added = conn.execute(
            "INSERT INTO temps (file_id, file_uuid, status, temp_needed, updated_at)"
            " SELECT f.file_id, f.uuid, ?, 1, ? FROM files f"
            " LEFT JOIN temps t ON t.file_id = f.file_id"
            " WHERE t.file_id IS NULL AND " + NEEDS_TEMP,
            (NOT_UPLOADED, now(), *NOT_PROCESSED)).rowcount
        back = conn.execute(
            "UPDATE temps SET status = ?, temp_needed = 1, sharepoint_id = NULL, error = '', updated_at = ?"
            " WHERE status = ? AND file_id IN (SELECT f.file_id FROM files f WHERE " + NEEDS_TEMP + ")",
            (NOT_UPLOADED, now(), DELETED, *NOT_PROCESSED)).rowcount
    return added + back


def extract_name(p):
    p = p.replace("\\", "/")  # in case of Windows-style paths
    return p[p.rfind("/") + 1:]

def safe_name(original):
    """original's file name, with " (1)", " (2)", ... added when a temp already in the
    temp library has that name (the library is flat, and an upload replaces a same-named file)."""
    with connect() as conn:
        names = {r["temp_name"].lower() for r in conn.execute(
            "SELECT temp_name FROM temps WHERE sharepoint_id IS NOT NULL AND temp_name IS NOT NULL")}

    og_name = extract_name(original)

    # split "scan.jpg" into "scan" and ".jpg"
    dot = og_name.rfind(".")
    if dot > 0:
        stem, ext = og_name[:dot], og_name[dot:]
    else:
        stem, ext = og_name, ""

    new_name = og_name
    n = 1
    while new_name.lower() in names:
        new_name = f"{stem} ({n}){ext}"
        n += 1
    return new_name


#get full list of not uploaded temps. Failed ones aren't retried every loop (a file that's
#too big would go up again every 30 seconds); retry_failed_temps() puts them back
def get_temps_for_upload():
    with connect() as conn:
        temps = conn.execute(
            "SELECT t.* FROM temps t JOIN files f ON f.file_id = t.file_id"
            " WHERE t.status = ? AND t.temp_needed = 1 AND " + NEEDS_TEMP,
            (NOT_UPLOADED, *NOT_PROCESSED)).fetchall()
    return temps


def get_temp_name_and_path(temp):
    """{"name": its name in the temp library, "path": where the file is on disk (None if no row)}"""
    with connect() as conn:
        f = conn.execute("SELECT relpath FROM files WHERE file_id = ?",
                         (temp["file_id"],)).fetchone()
    if f is None:
        return {"name": None, "path": None}
    return {"name": safe_name(f["relpath"]), "path": get_file_path_by_id(temp["file_id"])}


def mark_temp_uploaded(temp_id, sharepoint_id, name):
    with connect() as conn:
        conn.execute("UPDATE temps SET status = ?, sharepoint_id = ?, temp_name = ?, error = '', updated_at = ?"
                     " WHERE temp_id = ?",
                     (UPLOADED, sharepoint_id, name, now(), temp_id))


def mark_temp_failed(temp_id, error):
    with connect() as conn:
        conn.execute("UPDATE temps SET status = ?, error = ?, updated_at = ? WHERE temp_id = ?",
                     (TEMP_FAILED, str(error)[:500], now(), temp_id))


def retry_failed_temps() -> int:
    with connect() as conn:
        return conn.execute("UPDATE temps SET status = ?, error = '' WHERE status = ?",
                            (NOT_UPLOADED, TEMP_FAILED)).rowcount


#this is check temps: temps whose file has been processed and uploaded to SharePoint (or untracked)
def get_temps_to_delete():
    """Temps still in the temp library that aren't needed any more."""
    with connect() as conn:
        return conn.execute(
            "SELECT t.* FROM temps t JOIN files f ON f.file_id = t.file_id"
            " WHERE t.status != ? AND (" + TEMP_DONE + ")",
            (DELETED,)).fetchall()


#there aren't a ton of checks here, this of course should only be done when a file has a temp and is uploaded and processed
def update_temp_processed(temp_id):
    """The temp is off the temp library (or never went up): mark it deleted and not needed."""
    with connect() as conn:
        conn.execute("UPDATE temps SET sharepoint_id = NULL, temp_needed = 0, status = ?, updated_at = ?"
                     " WHERE temp_id = ?",
                     (DELETED, now(), temp_id))


def temp_counts() -> dict:
    with connect() as conn:
        return {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) AS n FROM temps GROUP BY status")}


# this has the work lock and runs all of these: adding the rows, uploading new ones and
# deleting the ones whose file has been processed. WORK_LOCK is an RLock, so the main loop
# (which already holds it) can call this, and so can anything else, like submit_to_batch does
def process_temps():
    from services.SharePoint.sharepoint_manager import sync_temps    # here, not at the top: see the note up top
    with WORK_LOCK:
        n = add_temps()
        if n:
            print(f"temps: {n} files need a temp copy on SharePoint")
        return sync_temps()
