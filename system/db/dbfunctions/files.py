import uuid
from pathlib import Path
import pandas as pd

from system.paths import root_dir, file_path
from system.db.dbfunctions.roots import refresh_roots, strictness_of, can_rename
from workers.processing.reconstructFile import read_pdf_id
from system.db.dbfunctions.database import (UNSCANNED, SCANNED, FAILED, DUPLICATE, SKIPPED, OCR_SCANNED, NO_OCR,
                                            OCR_BY_SCANNER, SYSTEM_VERSION, MAIN_ROOT, connect, read_df)
from system.db.dbfunctions.folders import (sharepoint_top_level_names, folder_id_for, add_folder,
                                           update_folder_flags)
from system.db.dbfunctions.helpers import (now, rel, sha256_of, is_top_level, free_name, is_pdf,
                                           is_system_file, is_tracked_type, join_departments)

import os


network_ip = os.environ.get("NETWORK_IP")


def rename_top_level_file(conn, path: Path, root_folder: str, not_file_id=None) -> Path:
    """Rename a file directly inside a root (on disk) when a top-level file or
    folder from another root has its name on SharePoint. Returns its path now.
    Only files in a root whose strictness allows renaming (root_folders.strictness
    1 or 2, e.g. Locomotive_Scans) are ever renamed on disk; a file in a strict
    root keeps its name, and the SharePoint upload gives it a different name
    there instead (rename_file_for_sharepoint)."""
    if not can_rename(strictness_of(root_folder or MAIN_ROOT)):
        return path
    taken = sharepoint_top_level_names(conn, not_file_id=not_file_id)
    new_name = free_name(path.name, root_folder, taken, is_file=True)
    if new_name == path.name:
        return path
    new_path = path.with_name(new_name)
    while new_path.exists():                   
        taken.add(new_name.casefold())
        new_name = free_name(path.name, root_folder, taken, is_file=True)
        new_path = path.with_name(new_name)
    path.rename(new_path)
    print(f"Renamed {root_folder}/{path.name} -> {new_name} (another root has a top-level {path.name!r})")
    return new_path


def _same_document(conn, path: Path):
    """For a file at a path the database doesn't know: ("moved", row) when it
    is a known document whose old path is gone (matched by the uuid inside the
    PDF, then by sha256), ("copy", row) when the original is still there,
    (None, None) when it is new. Also returns the sha256 and embedded uuid.
    A file whose content matches another row's original_footprint (that file
    as it was before processing rebuilt it) is a copy too, never "moved": the
    processed file is a different version, so it isn't followed to this path."""
    pdf_id = read_pdf_id(path) if path.suffix.lower() == ".pdf" else None
    digest = sha256_of(path)
    candidates = []
    if pdf_id:
        candidates += conn.execute("SELECT * FROM files WHERE uuid = ?", (pdf_id,)).fetchall()
    candidates += conn.execute("SELECT * FROM files WHERE sha256 = ?", (digest,)).fetchall()
    # an untracked row whose file is gone (a stale row) is not a document to match against
    def live(rows):
        return [r for r in rows
                if not ("tracked" in r.keys() and r["tracked"] == 0 and not file_path(r).is_file())]
    candidates = live(candidates)
    for row in candidates:
        if not file_path(row).is_file():
            return "moved", row, digest, pdf_id
    if candidates:
        return "copy", candidates[0], digest, pdf_id
    older = live(conn.execute("SELECT * FROM files WHERE original_footprint = ? AND COALESCE(sha256, '') != ?",
                              (digest, digest)).fetchall())
    if older:
        return "copy", older[0], digest, pdf_id
    return None, None, digest, pdf_id


OCR_PAGES_TO_CHECK = 5


def has_text_layer(page) -> bool:
    """A page has a text layer when it uses a font, even if no text comes out:
    scanners often write their OCR in fonts without a Unicode map, so text
    extraction returns nothing although the text is there. An image-only scan
    uses no fonts at all."""
    return bool(page.get_fonts()) or bool(page.get_text().strip())


def pdf_facts(path: Path):
    """(ocr_status, page_count) of a PDF from one open. ocr_status is 'scanned'
    when any of its first few pages has a text layer (the scanner's OCR), 'no ocr'
    when none do. Both are None when it isn't a PDF or won't open."""
    if path.suffix.lower() != ".pdf":
        return None, None
    import pymupdf
    try:
        with pymupdf.open(path) as doc:
            for page in doc.pages(0, min(OCR_PAGES_TO_CHECK, doc.page_count)):
                if has_text_layer(page):
                    return OCR_SCANNED, doc.page_count
            return NO_OCR, doc.page_count
    except Exception as e:
        print(f"  could not check the text layer of {path.name}: {e}")
        return None, None


def ocr_status_of(path: Path):
    """pdf_facts() without the page count."""
    return pdf_facts(path)[0]






def skip_non_pdfs(conn) -> int:
    """Only PDFs go to Claude. Waiting files that aren't PDFs (Word, Excel,
    images, ...) are set to skipped, so no run sends them."""
    rows = conn.execute("SELECT file_id, current_name FROM files WHERE status IN (?, ?)",
                        (UNSCANNED, FAILED)).fetchall()
    ids = [(r["file_id"],) for r in rows if not is_pdf(r["current_name"])]
    conn.executemany("UPDATE files SET status = '" + SKIPPED + "', error = 'not a PDF; only PDFs go to Claude'"
                     " WHERE file_id = ?", ids)
    if ids:
        print(f"{len(ids)} files that aren't PDFs set to skipped (only PDFs go to Claude)")
    return len(ids)


def add_new_items() -> list[str]:
    """Add files and folders under every root in the root_folders table that
    docs.db doesn't know yet. New files are tracked, with their root's name
    (root_folder) and id (root_folder_id). One root that can't be reached is
    skipped; the others are still read. Returns the relpaths of the new,
    unscanned files."""
    roots = refresh_roots()
    if not any(r["path"].is_dir() for r in roots):
        raise FileNotFoundError("None of the root folders were found: "
                                + (", ".join(str(r["path"]) for r in roots) or "root_folders is empty")
                                + " (check NETWORK_IP in .env and the root_folders table)")
    added, checked = [], 0
    with connect() as conn:
        known_folders = {(r["root_folder"], r["relpath"])
                         for r in conn.execute("SELECT root_folder, relpath FROM folders")}
        known_files = {(r["root_folder"] or MAIN_ROOT, r["relpath"])
                       for r in conn.execute("SELECT root_folder, relpath FROM files")}
        for r_info in roots:
            root, root_name, root_id = r_info["path"], r_info["root_name"], r_info["id"]
            if not root.is_dir():
                print(f"Root folder not found, skipped: {root}")
                continue
            tracked_types = r_info.get("file_types")      # None = every accepted type
            for p in sorted(root.rglob("*")):
                relpath = rel(p, root)
                if p.is_dir():
                    if (root_name, relpath) not in known_folders:
                        add_folder(conn, relpath, root_name, root_id)
                        known_folders.add((root_name, relpath))
                    continue
                # only the file types this root tracks (root_folders.file_types_tracked)
                if (not p.is_file() or (root_name, relpath) in known_files or p.name.endswith(".tmp")
                        or is_system_file(p.name) or not is_tracked_type(p.name, tracked_types)):
                    continue
                checked += 1
                if checked == 1:
                    print(f"Checking new files in {root}...")
                elif checked % 25 == 0:
                    print(f"  {checked} new files checked")
                kind, row, digest, pdf_id = _same_document(conn, p)
                if kind == "moved":
                    if is_top_level(relpath):
                        p = rename_top_level_file(conn, p, root_name, not_file_id=row["file_id"])
                        relpath = rel(p, root)
                    conn.execute("UPDATE files SET relpath = ?, current_name = ?, folder_id = ?, root_folder = ?,"
                                 " root_folder_id = ? WHERE file_id = ?",
                                 (relpath, p.name, folder_id_for(conn, relpath, root_name), root_name, root_id,
                                  row["file_id"]))
                    known_files.add((root_name, relpath))
                    print(f"Moved or renamed: {row['root_folder']}/{row['relpath']} -> {root_name}/{relpath}")
                    continue
                if kind != "copy" and is_top_level(relpath):
                    original_name = p.name
                    p = rename_top_level_file(conn, p, root_name)
                    relpath = rel(p, root)
                else:
                    original_name = p.name
                taken = pdf_id and conn.execute("SELECT 1 FROM files WHERE uuid = ?", (pdf_id,)).fetchone()
                ocr_status, page_count = pdf_facts(p)
                # every file type goes to Claude now (non-PDFs are read as text, see ocr.read_file)
                if kind == "copy":
                    status, error = DUPLICATE, f"same content as {row['root_folder']}/{row['relpath']}"
                else:
                    status, error = UNSCANNED, ""
                conn.execute(
                    # sha256 changes when processing rebuilds the file; original_footprint never does
                    "INSERT INTO files (uuid, relpath, original_name, current_name, folder_id, status, sha256,"
                    " original_footprint, error, added_at, ocr_status, ocr_service, system_version, root_folder,"
                    " root_folder_id, page_count, tracked, can_reprocess, reprocessed)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, 0)",
                    (pdf_id if pdf_id and not taken else str(uuid.uuid4()), relpath, original_name, p.name,
                     folder_id_for(conn, relpath, root_name), status, digest, digest, error, now(),
                     ocr_status, OCR_BY_SCANNER if ocr_status == OCR_SCANNED else None, SYSTEM_VERSION,
                     root_name, root_id, page_count))
                known_files.add((root_name, relpath))
                if kind == "copy":
                    print(f"Duplicate, not scanned: {root_name}/{relpath} (same as {row['root_folder']}/{row['relpath']})")
                elif status == UNSCANNED:
                    added.append(relpath)
        # rows for system files added before they were skipped
        junk = [r["file_id"] for r in conn.execute("SELECT file_id, current_name FROM files")
                if is_system_file(r["current_name"])]
        conn.executemany("DELETE FROM files WHERE file_id = ?", [(i,) for i in junk])
        if junk:
            print(f"Removed {len(junk)} system files (Thumbs.db and the like) from docs.db")
        requeue_failed(conn)
        # skip_non_pdfs(conn) no longer runs: every file type goes to Claude
        update_folder_flags(conn)
    return added





def requeue_failed(conn) -> int:
    """Put failed files back with the unscanned ones, so the next run sends them
    again. Their error stays on the row, so the list can say they failed last time."""
    n = conn.execute("UPDATE files SET status = ? WHERE status = ? AND COALESCE(tracked, 1) = 1",
                     (UNSCANNED, FAILED)).rowcount
    if n:
        print(f"{n} files that failed last time are back with the unscanned files")
    return n


FILE_COLUMNS = """uuid AS id, relpath, root_folder, root_folder_id, current_name AS file, original_name, status,
                  api_batch_id AS batch_id, error"""


def files_with_status(status: str) -> pd.DataFrame:
    """Tracked files with this status (untracked ones are never scanned)."""
    return read_df(f"SELECT {FILE_COLUMNS} FROM files WHERE status = ? AND COALESCE(tracked, 1) = 1"
                   " ORDER BY relpath", (status,))


def get_file(file_id: str):
    with connect() as conn:
        row = conn.execute(f"SELECT {FILE_COLUMNS} FROM files WHERE uuid = ?", (file_id,)).fetchone()
    return dict(row) if row else None



def mark_file_sharepoint(file_id: str, sp_id: str) -> None:
    """Record that a file (by uuid) is on SharePoint with id sp_id."""
    with connect() as conn:
        cur = conn.execute("UPDATE files SET uploaded_to_sharepoint = 1, sharepoint_id = ?,"
                           " sharepoint_tagged = 0, sharepoint_error = '', sharepoint_failed_at = NULL"
                           " WHERE uuid = ?", (sp_id, file_id))
        if cur.rowcount == 0:
            raise ValueError(f"No file in docs.db with id: {file_id}")


def mark_sharepoint_failed(file_id: str, error: str) -> None:
    """Record that uploading a file (by uuid) failed, so searchSharepoint.py can
    look for it later in case it was uploaded by hand."""
    with connect() as conn:
        conn.execute("UPDATE files SET sharepoint_error = ?, sharepoint_failed_at = ? WHERE uuid = ?",
                     (" ".join(str(error).split())[:500] or "upload failed", now(), file_id))


def failed_sharepoint_uploads() -> list[dict]:
    """Files whose last SharePoint upload failed and that still aren't on SharePoint,
    the ones checked longest ago first."""
    with connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT uuid AS id, relpath, root_folder, current_name, sharepoint_name, folder_id,"
            " sharepoint_error, sharepoint_checked_at FROM files"
            " WHERE uploaded_to_sharepoint = 0 AND sharepoint_error != ''"
            " ORDER BY COALESCE(sharepoint_checked_at, '') , relpath")]


def mark_sharepoint_checked(file_id: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE files SET sharepoint_checked_at = ? WHERE uuid = ?", (now(), file_id))


def files_to_tag() -> pd.DataFrame:
    """Scanned files on SharePoint whose Department / DocumentType aren't set there yet."""
    return read_df("SELECT uuid AS id, relpath, sharepoint_id, doc_type, departments FROM files"
                   " WHERE status = ? AND uploaded_to_sharepoint = 1 AND sharepoint_tagged = 0"
                   " AND sharepoint_id IS NOT NULL ORDER BY relpath", (SCANNED,))




def set_file_tags(file_id: str, doc_type: str, departments) -> None:
    """Fill in doc_type / departments for a file scanned before docs.db kept them."""
    with connect() as conn:
        conn.execute("UPDATE files SET doc_type = ?, departments = ? WHERE uuid = ?",
                     (doc_type or "", join_departments(departments), file_id))


def mark_file_tagged(file_id: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE files SET sharepoint_tagged = 1 WHERE uuid = ?", (file_id,))



def rename_file_for_sharepoint(file_id: str, also_taken: str = "") -> Path:
    """Give a top-level file a new name because its name is taken on SharePoint.
    In a root that allows renaming (strictness 1 or 2, e.g. Locomotive_Scans)
    the file is renamed on disk (and in docs.db). Files in strict roots are never
    renamed or moved: only their SharePoint name (files.sharepoint_name)
    changes. Returns the file's path, which is the same path for strict roots;
    sharepoint_upload_name() gives the name to upload as."""
    with connect() as conn:
        row = conn.execute("SELECT * FROM files WHERE uuid = ?", (file_id,)).fetchone()
        path = file_path(row)
        current = row["sharepoint_name"] or row["current_name"]
        taken = sharepoint_top_level_names(conn, not_file_id=row["file_id"])
        taken |= {current.casefold(), also_taken.casefold()}
        new_name = free_name(row["current_name"], row["root_folder"], taken, is_file=True)
        if not can_rename(strictness_of(row["root_folder"] or MAIN_ROOT, row["root_folder_id"])):
            conn.execute("UPDATE files SET sharepoint_name = ? WHERE file_id = ?", (new_name, row["file_id"]))
            print(f"{row['root_folder']}/{row['current_name']} goes up to SharePoint as {new_name}"
                  " (the name is taken there; the file itself keeps its name)")
            return path
        while path.with_name(new_name).exists():
            taken.add(new_name.casefold())
            new_name = free_name(row["current_name"], row["root_folder"], taken, is_file=True)
        new_path = path.with_name(new_name)
        path.rename(new_path)
        conn.execute("UPDATE files SET relpath = ?, current_name = ? WHERE file_id = ?",
                     (rel(new_path, root_dir(row["root_folder"], row["root_folder_id"])), new_name, row["file_id"]))
    print(f"Renamed {row['root_folder']}/{row['current_name']} -> {new_name} (the name is taken on SharePoint)")
    return new_path


def sharepoint_upload_name(file_id: str) -> str | None:
    """The name a file (by uuid) goes up to SharePoint as: its SharePoint name if
    it has one, else its name on disk."""
    with connect() as conn:
        row = conn.execute("SELECT COALESCE(sharepoint_name, current_name) AS n FROM files WHERE uuid = ?",
                           (file_id,)).fetchone()
    return row["n"] if row else None


def get_files_for_sharepoint():
    """Scanned, tracked files (any type) not on SharePoint yet."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM files WHERE status = ? AND uploaded_to_sharepoint = 0"
            " AND COALESCE(tracked, 1) = 1", (SCANNED,)).fetchall()
    return rows


def getDocsForIntel():
    """Unscanned PDFs in every root whose text layer is the scanner's or missing,
    for Document Intelligence (services/Azure/add_ocr.py)."""
    with connect() as conn:
        rows = conn.execute("SELECT * FROM files WHERE status = ? AND LOWER(current_name) LIKE '%.pdf'"
                            " AND (ocr_service = ? OR ocr_status = ? OR ocr_status IS NULL)",
                            (UNSCANNED, OCR_BY_SCANNER, NO_OCR)).fetchall()
    return rows

def update_ocr_service_intel(id):
    with connect() as conn:
        conn.execute("UPDATE files SET ocr_status = ?, ocr_service = ? WHERE file_id = ?",
                    ("scanned", "doc_intel", id))



def top_level_names_for(file_id: str) -> set:
    """sharepoint_top_level_names() leaving out this file (by uuid)."""
    with connect() as conn:
        row = conn.execute("SELECT file_id FROM files WHERE uuid = ?", (file_id,)).fetchone()
        return sharepoint_top_level_names(conn, not_file_id=row["file_id"] if row else None)

def set_status(file_ids, status: str, batch_id: str = "", error: str = "") -> None:
    """Set status (plus Message Batches id / error note) on several files in one write."""
    ids = list(set(file_ids))
    if not ids:
        return
    error = " ".join(error.split())[:500]
    with connect() as conn:
        conn.executemany("UPDATE files SET status = ?, api_batch_id = ?, error = ? WHERE uuid = ?",
                         [(status, batch_id, error, i) for i in ids])
        update_folder_flags(conn)


def save_pages(file_id: str, stamp: str, pages: list[dict]) -> None:
    """Replace a file's page rows (by uuid) and record which version of the file they came from."""
    with connect() as conn:
        row = conn.execute("SELECT file_id FROM files WHERE uuid = ?", (file_id,)).fetchone()
        if row is None:
            return
        conn.execute("DELETE FROM pages WHERE file_id = ?", (row["file_id"],))
        conn.executemany(
            "INSERT INTO pages (file_id, page, score, source, ink, send_image, text) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(row["file_id"], p["page"], p["score"], p["source"], p.get("ink", 0), int(p["send_image"]), p["text"])
             for p in pages])
        conn.execute("UPDATE files SET ocr_stamp = ? WHERE file_id = ?", (stamp, row["file_id"]))



def clear_pages(file_id: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM pages WHERE file_id = (SELECT file_id FROM files WHERE uuid = ?)", (file_id,))
        conn.execute("UPDATE files SET ocr_stamp = '' WHERE uuid = ?", (file_id,))


def page_totals(file_ids) -> dict:
    """{uuid: {"pages", "images", "chars"}} for files that have been read."""
    ids = list(file_ids)
    out = {}
    with connect() as conn:
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            for r in conn.execute(
                    f"SELECT f.uuid, COUNT(p.page) AS pages, COALESCE(SUM(p.send_image), 0) AS images,"
                    f" COALESCE(SUM(LENGTH(p.text)), 0) AS chars FROM files f JOIN pages p ON p.file_id = f.file_id"
                    f" WHERE f.uuid IN ({marks}) GROUP BY f.uuid", chunk):
                out[r["uuid"]] = {"pages": r["pages"], "images": r["images"], "chars": r["chars"]}
    return out


def reset_failed() -> int:
    failed = files_with_status(FAILED)["id"].tolist()
    set_status(failed, UNSCANNED)
    return len(failed)

def mark_failed(file_id: str, error: str) -> None:
    """The next add_new_items() puts failed files back with the unscanned ones (requeue_failed)."""
    set_status([file_id], FAILED, error=error)



def get_file_path_by_id(file_id):
    """Where a file (by its integer file_id) is on disk, or None when there's no such row."""
    with connect() as conn:
        row = conn.execute("SELECT relpath, root_folder, root_folder_id FROM files WHERE file_id = ?",
                           (file_id,)).fetchone()
    return file_path(row) if row else None
      

     
        
   