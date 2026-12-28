
from system.db.dbfunctions.database import connect

from services.SharePoint.SharePointApi import delete_from_temp_sp
from services.SharePoint.sharepoint_manager import upload_temp
from pathlib import Path
from system.db.dbfunctions.files import get_file_path_by_id
from system.db.dbfunctions.database import WORK_LOCK

#temps

def get_all_temps():
    with connect() as conn:
        temps = conn.execute("SELECT file_id, file_uuid FROM temps").fetchall()
    return temps

#deleted is just deleted from temps, so untracked or if it was uploaded to sharepoint
statuses = ["uploaded", "failed", "not uploaded", "deleted"]
def update_temp_status(temp_id, status):
    if status not in statuses:
        return
    with connect() as conn:
        conn.execute(
            "UPDATE temps SET status = ? WHERE temp_id = ?",
            (status, temp_id),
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
            INSERT INTO temps (file_id, file_uuid, status, temp_needed)
            VALUES (?, ?, ?, ?)
            """,
            (file_id, file_uuid, status, temp_needed),
        )

#this will go in check temps and check to see if the file they reference has been processed and uploaded to SharePoint, if it has then we will delete if from the temps library and then mark it as not needed
def check_temps():
    print('check')


# I will add the function above at some point but I can actually just work this into my regular process as well when results come back

#there aren't a ton of checks here, this of course should only be done when a file has a temp and is uploaded and processed
def update_temp_processed(uuid):
    with connect() as conn:
        t = conn.execute("SELECT * FROM temps WHERE file_uuid = ?",
                         (uuid,)).fetchone()
    
    delete_from_temp_sp(t["sharepoint_id"])
    with connect() as conn:
        conn.execute("UPDATE temps SET sharepoint_id = ? AND temp_needed = ? AND status = ? WHERE file_uuid = ?",
                     (None, 0, "deleted", uuid))
        

#unscanned, not pdf, and temp id is not null. This should be enough
#this adds the temp columns then we will actually check which temps are not uploaded and we need to make sure we loop through and see if they are still needed
def add_temps():
    NEEDS_TEMP = """
    FROM files f
    LEFT JOIN temps t ON t.file_id = f.file_id
    WHERE t.file_id IS NULL
      AND f.status = 'unscanned'
      AND f.tracked = 1
      AND lower(f.current_name) NOT LIKE '%.pdf'
"""
    with connect() as conn:
        for r in conn.execute("SELECT f.file_id, f.uuid, f.current_name " + NEEDS_TEMP):
            add_temp(r["file_id"], r["uuid"], "not uploaded", 1)

def extract_name(p):
    p = p.replace("\\", "/")  # in case of Windows-style paths
    return p[p.rfind("/") + 1:]

def safe_name(original):
    query = """
        SELECT f.relpath
        FROM files f
        JOIN temps t ON t.file_id = f.file_id
    """
    with connect() as conn:
        names = {extract_name(r["relpath"]).lower() for r in conn.execute(query)}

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


#get full list of not uploaded temps 
def get_temps_for_upload():
    with connect() as conn:
        temps = conn.execute("SELECT * FROM temps WHERE status = ?",
                             ("not uploaded",)).fetchall()
    return temps


# def get_temp_name_and_path(temp):
#     with connect() as conn:
#         f = conn.execute("SELECT * FROM files WHERE id = ?",
#                          (temp["file_id"],)).fetchone()

#     name = safe_name(extract_name(f["relpath"]))
#     p = get_file_path_by_id(f["file_id"])

#     return {"name": name, "path": p}




        

#this uploads new ones
def upload_temps():
    print("adding new temps")
    with connect() as conn:
        temps = conn.execute("SELECT * FROM temps WHERE status = ?",
                             ("not uploaded",)).fetchall()
    for t in temps:
        su = upload_temp(safe_name(), Path(get_file_path_by_id(t["file_id"])))
        with connect() as conn:
            conn.execute("UPDATE temps SET status = ? AND sharepoint_id = ? WHERE temp_id = ?",
                         ("uploaded", su["id"]))



def process_temps():
    print("adding temps")
    add_temps()
    print("uploading temps")
    upload_temps()



# this should have work lock and run all of these functions, adding the columns uploading checking failed, checking if temps have been processed and then deleting them
#def process_temps()