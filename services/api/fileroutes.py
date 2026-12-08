import sqlite3
from contextlib import closing
from pathlib import Path

# The repo's top folder is the import root (main.py runs "services.api.api:app" from there),
# so imports start at services. / system. / workers.
from services.api.search import _db_path
from system.db.dbfunctions.queries.queries import LISTING_COLUMNS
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
    with closing(sqlite3.connect(_db_path())) as conn:
        conn.row_factory = sqlite3.Row

        row = conn.execute(
            "SELECT sha256 FROM files WHERE uuid = ?",  # use whichever column matches doc.id
            (file_id,),
        ).fetchone()

        if row is None or row["sha256"] is None:
            return []

        # the same shape as /manager/files (id, name, relpath, ...), so the client's
        # PSIDocument fields work. SELECT * gave uuid/current_name, so doc.id was undefined
        # and the preview asked for /files/undefined/content. The clicked file comes first
        rows = conn.execute(
            f"SELECT {LISTING_COLUMNS} FROM files f LEFT JOIN folders d ON d.folder_id = f.folder_id"
            " WHERE f.sha256 = ? ORDER BY f.uuid = ? DESC, f.added_at, f.relpath",
            (row["sha256"], file_id),
        ).fetchall()

        return [dict(r) for r in rows]



def set_untracked(uuid: str):
    with closing(sqlite3.connect(_db_path())) as conn:
        conn.row_factory = sqlite3.Row
        file = conn.execute(
            "SELECT * FROM files WHERE uuid = ?",
            (uuid,),
        ).fetchone()

        if file is None:
            raise ValueError(f"No file with uuid {uuid}")

        if file["uploaded_to_sharepoint"] == 1:
            delete_from_sharepoint_by_id(file["sharepoint_id"])

        conn.execute(
            "UPDATE files SET tracked = 0, uploaded_to_sharepoint = 0, sharepoint_id = NULL WHERE uuid = ?",
            (uuid,),
        )
        conn.commit()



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





