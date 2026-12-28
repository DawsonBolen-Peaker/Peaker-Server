from fastapi import FastAPI, HTTPException, BackgroundTasks, Query, Request, Depends
import os
import threading
from pathlib import PureWindowsPath
import traceback
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from services.api.search import search
from services.api.claude_search_w_tool import ask_claude, MODEL as DEFAULT_MODEL
from services.api.claude_search import make_chat_title
from services.api.fileroutes import get_file_data_from_chunk_id, get_file_data, get_root_folders, get_file_data_sp, get_duplicate_pair, set_untracked, UntrackError, check_batch_ids, duplicate_fix, add_root_folder
from services.api.fileroutes import set_tracked, untrack_duplicate_group, file_type_groups, RootFolderError
from system.paths import file_path
from services.Claude.batchApi import submit_to_batch
from services.api.fileroutes import get_file_data_display
from system.db.dbfunctions.database import WORK_LOCK
from typing import Optional

from system.db.dbfunctions.files import add_new_items

from fastapi import APIRouter, HTTPException, Query, Header

from system.db.dbfunctions.database import (UNSCANNED, SCANNED, IN_PROGRESS, FAILED, DUPLICATE, SKIPPED,
                                            status_counts)
from system.db.dbfunctions.queries.queries import (list_file_listings, file_listing, list_folders,
                                                   sharepoint_counts, duplicate_listings)
STATUSES = (UNSCANNED, SCANNED, IN_PROGRESS, FAILED, DUPLICATE, SKIPPED)


# Sign-in check for every route (services/api/auth.py). Set AUTH_ENABLED=false in
# server/.env to turn it off. Missing header -> 401, bad token -> 401, no scope -> 403,
# and the reason is printed in the server window.
from services.api.auth import require_user
from pathlib import Path




#this whole folder is for api and client services, the other main folder processing will be for processes that automatically run in the background, like scanning and uploading to sharepoint

app = FastAPI(title="Peaker Server", dependencies=[Depends(require_user)])


# The client's axios instance calls this server directly (VITE_API_URL), not through the
# Vite proxy, so the browser checks CORS: Authorization has to be allowed by name, and the
# range headers exposed so pdf.js can read them. CORS_ORIGINS adds more origins, comma separated.
CORS_ORIGINS = ["http://localhost:5173", "http://127.0.0.1:5173"] + \
    [o.strip() for o in os.environ.get("CORS_ORIGINS", "").split(",") if o.strip()]
app.add_middleware(CORSMiddleware,
                   allow_origins=CORS_ORIGINS,
                   allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
                   allow_headers=["Authorization", "Content-Type", "Range"],
                   expose_headers=["Accept-Ranges", "Content-Range", "Content-Length", "Content-Disposition"],
                   max_age=600)

# scan manager routes: /api/manager/files, /api/manager/files/{file_id}, /api/manager/folders, /api/manager/status

net_ip = os.environ.get("NETWORK_IP")

netowrk_base_dir = Path(fr"\\{net_ip}\PSIMain")

# @app.get("/files/{file_id}/content")
# def get_file_content(file_id: str):
#     if file_listing(file_id) is None:
#         raise HTTPException(404, f"No file with id {file_id}")
#     raise HTTPException(501, "File content isn't served yet")


class SearchRequest(BaseModel):
    q: str
    limit: int = 20
    # the folder's SharePoint id (what the client has) or its docs.db folder_id. Left out = every folder
    folder_id: Optional[str | int] = None


@app.post("/search")
def search_files(body: SearchRequest):
    """Search inside the documents (their chunks), in one folder and its subfolders when folder_id is given."""
    return search(body.q, limit=body.limit, folder_id=body.folder_id)

class ChatMessage(BaseModel):
    role: str                      
    content: str
    sources: list[dict] | None = None

AI_MODELS = {"claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-2"}
AI_EFFORTS = {"low", "medium", "high"}

class AiSearchRequest(BaseModel):
    # the whole chat so far, the last one is the new question
    messages: list[ChatMessage] = []
    # older clients sent only the question
    q: str | None = None
    # full model id, e.g. "claude-sonnet-5-5", and "low" | "medium" | "high"
    model: str | None = None
    effort: str | None = None

@app.post("/askai")
def ask_ai(body: AiSearchRequest):
    history = [m.model_dump() for m in body.messages]
    if not history and body.q:
        history = [{"role": "user", "content": body.q, "sources": None}]
    if not history or history[-1]["role"] != "user":
        raise HTTPException(400, "messages must end with the user's question")
    model = body.model if body.model in AI_MODELS else DEFAULT_MODEL
    effort = body.effort if body.effort in AI_EFFORTS else "medium"
    return ask_claude(history, model=model, effort=effort)


class ChatTitleRequest(BaseModel):
    q: str

@app.post("/chattitle")
def chat_title(body: ChatTitleRequest):
    """A short title for a new AI chat, from its first question."""
    return {"title": make_chat_title(body.q)}

@app.get("/chunkfile/{chunk_uuid}")
def get_file(chunk_uuid: str):
    f = get_file_data_from_chunk_id(chunk_uuid)
    if f is None:
        raise HTTPException(404, f"No chunk with id {chunk_uuid}")
    return f

@app.get("/files/{file_id}/content")
def get_file_content(file_id: str):
    row = get_file_data(file_id)
    if not row:
        raise HTTPException(404)
    fp = file_path(row)
    if not fp.is_file():
        raise HTTPException(404, f"File is missing on disk: {fp.name}")
    return FileResponse(fp, content_disposition_type="inline")

@app.get("/files/sharepoint/{sharepoint_id}/content")
def get_file_content_from_sharepoint(sharepoint_id: str):
    row = get_file_data_sp(sharepoint_id)
    if not row:
        raise HTTPException(404)
    return FileResponse(file_path(row), content_disposition_type="inline")




@app.get("/files/display/{file_id}")
def get_file_for_preview(file_id: str):
    row = get_file_data_display(file_id)
    if not row:
        raise HTTPException(404, f"No file with sharepoint id {file_id}")
    fp = file_path(row)
    if not fp.is_file():
        raise HTTPException(404, f"File is missing on disk: {fp.name}")
    return FileResponse(fp, media_type="application/pdf", content_disposition_type="inline")



# Scan Manager Routes

def _with_temp_drive(row: dict) -> dict:
    """A file with a temp copy (temp_sharepoint_id, see dbfunctions/temps.py) also gets the
    temp library's drive id, so the client's Office viewer can open it before the real copy is up."""
    if row.get("temp_sharepoint_id"):
        row["temp_drive_id"] = os.environ.get("SHAREPOINT_TEMP_DRIVE_ID", "").strip() or None
    return row


@app.get("/manager/files")
def get_files(status: str | None = Query(None, description=f"one of: {', '.join(STATUSES)}"),
              folder: str | None = Query(None, description="folder relpath, \"\" for the root"),
              on_sharepoint: bool | None = None,
              search: str | None = Query(None, description="part of the file name"),
              limit: int | None = Query(None, ge=1, description="leave out for every file"),
              offset: int = Query(0, ge=0),
              root: str | None = Query(None, description="root folder name, e.g. Locomotive_Scans"),
              include_untracked: bool = Query(False, description="untracked files too (their tracked is 0)")):
    """Files on the network folder with their processing and SharePoint status."""
    if status is not None and status not in STATUSES:
        raise HTTPException(400, f"Unknown status {status!r}; use one of {list(STATUSES)}")
    rows = list_file_listings(status, folder, on_sharepoint, search, limit, offset, root_folder=root,
                              include_untracked=include_untracked)
    # files whose batch submit is still running show as in progress already (docs.db only
    # says so once their batch is uploaded), so a refresh doesn't offer them again
    with _SUBMITTING_LOCK:
        submitting = set(_SUBMITTING)
    if submitting:
        for r in rows:
            if r["id"] in submitting:
                r["status"] = IN_PROGRESS
    return [_with_temp_drive(r) for r in rows]


@app.get("/manager/files/{file_id}")
def get_file(file_id: str):
    """One file by its uuid."""
    row = file_listing(file_id)
    if row is None:
        raise HTTPException(404, f"No file with id {file_id}")
    return _with_temp_drive(row)


@app.get("/manager/files/{file_id}/duplicates")
def get_file_duplicates(file_id: str):
    """Other files with the same content as this one (same sha256), for the scan
    manager's duplicate preview: a duplicate gets its original, an original its copies."""
    rows = duplicate_listings(file_id)
    if rows is None:
        raise HTTPException(404, f"No file with id {file_id}")
    return rows


@app.get("/manager/folders")
def get_folders():
    """Folders on the network folder (every root) with their SharePoint status."""
    return list_folders()


@app.get("/manager/status")
def get_status():
    """Counts for a dashboard: files per processing status, and SharePoint progress."""
    return {"files": status_counts(), "sharepoint": sharepoint_counts()}



@app.get("/manager/duplicates/{file_id}")
def get_duplicates(file_id):
   duplicates = get_duplicate_pair(file_id)
   return duplicates

#this is also uuid
@app.post("/manager/files/{file_id}/untrack")
def untrack_file(file_id):
    """Delete the file from SharePoint (if uploaded), then mark it untracked so it won't be
    scanned or uploaded again. A failed SharePoint delete answers 502 and changes nothing."""
    try:
        return set_untracked(file_id)
    except UntrackError as e:
        raise HTTPException(e.status, e.message)



@app.post("/manager/files/{file_id}/track")
def track_file(file_id):
    """Track an untracked file again (the scan manager's Untracked tab)."""
    try:
        return set_tracked(file_id)
    except UntrackError as e:
        raise HTTPException(e.status, e.message)


@app.post("/manager/duplicates/{file_id}/untrack_all")
def untrack_all_duplicates(file_id):
    """Untrack this file and every tracked file with the same content. Refused (409)
    when any of them is on SharePoint or processing."""
    try:
        return untrack_duplicate_group(file_id)
    except UntrackError as e:
        raise HTTPException(e.status, e.message)


class SubmitToBatchRequest(BaseModel):
    ids: list[str]

# ids whose submit_to_batch is still running. Their status only turns 'in progress' once
# their batch is uploaded (after OCR and planning), so a second click in that window
# would otherwise be accepted again
_SUBMITTING: set[str] = set()
_SUBMITTING_LOCK = threading.Lock()


def _run_batch(ids: list[str]):
    try:
        _, fallback = submit_to_batch(file_ids=ids)
        if fallback:
            # too big for the Batch API: set back to unscanned, nothing runs them from here yet
            print(f"{len(fallback)} files were too large for the Batch API and are unscanned again: {fallback}")
    except Exception:
        traceback.print_exc()
    finally:
        with _SUBMITTING_LOCK:
            _SUBMITTING.difference_update(ids)


@app.post("/manager/files/batch")
def submit_files_for_processing(body: SubmitToBatchRequest, bg: BackgroundTasks):
    """Send files to Claude (Batch API). Files already in process are left out and come
    back in rejected with the reason; accepted is what was actually sent."""
    with _SUBMITTING_LOCK:
        accepted, rejected = check_batch_ids(body.ids, _SUBMITTING)
        _SUBMITTING.update(accepted)
    if accepted:
        bg.add_task(_run_batch, accepted)
    return {"status": "submitting" if accepted else "nothing to send",
            "count": len(accepted), "accepted": accepted, "rejected": rejected}



@app.post("/manager/files/{file_id}/fixduplicate")
def fixDuplicate(file_id):
    duplicate_fix(file_id)


@app.get("/manager/file_types")
def get_file_types():
    """The file type groups a root can track: [{key, label, extensions}]."""
    return file_type_groups()


@app.get("/manager/roots")
def fetch_root_folders():
    roots = get_root_folders()
    return roots


@app.get("/manager/browse")
def browse(path: str = ""):
    target = (netowrk_base_dir / path).resolve()
    # security: refuse anything that escapes the base folder
    if not target.is_relative_to(netowrk_base_dir.resolve()):
        raise HTTPException(status_code=400, detail="Invalid path")
    if not target.is_dir():
        raise HTTPException(status_code=404, detail="Not a folder")
    #also should skip current roots and eventually check if a parent of a root is added. but i won't worry about this quite yet
    folders = sorted(
        p.name for p in target.iterdir()
        if p.is_dir() and not p.name.startswith(".")
    )
    return {
        "path": str(target.relative_to(netowrk_base_dir.resolve())),
        "folders": folders,
    }

class add_root_body(BaseModel):
    path: str
    strictness: int
    # group keys from /manager/file_types (or extensions); None / ["all"] = every type
    file_types: list[str] | None = None


def _ingest_when_free():
    with WORK_LOCK:
        add_new_items()

#we have to append PSIMain to it
@app.post("/manager/add_root")
def add_root(body: add_root_body, bg: BackgroundTasks):
    p = PureWindowsPath(body.path)
    name = p.name
    relpath = str(PureWindowsPath("PSIMain") / p)   # PSIMain\Projects\2025
    try:
        add_root_folder(
        relpath=relpath,
        strictness=body.strictness,
        root_name=name,
        file_types=body.file_types,
        )
    except RootFolderError as e:
        raise HTTPException(409, str(e))

    bg.add_task(_ingest_when_free)
    return {"ok": True, "queued": True}
    
  

