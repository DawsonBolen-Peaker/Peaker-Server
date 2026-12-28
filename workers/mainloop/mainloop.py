#we manage jobs Here. 
# 
# 
# In a loop, program should
# 1: Look for failures and edge cases
#-Files that failed to download to sharepoint, anything that says pending on start, since that would mean the server restarded
# 2: Check the status of stuff like sharepoint again and claude batches, this also kind of ties into the last step
# 3: get new files and load them into the db
# Azure: run azure doc intel on scanned pdfs
# this should all be on a timer and pasue when large processes are happening the threee that will pause the main loop will be 
# 1: claude processes, once batches are sent, then we are good to only check the status in the loop
# 2: Sharepoint Uploads
# Doc intel: When OCR is running we pause 
# 

#job types 
#batching for claude
#sending to doc intel
#uploading to sharepoint

#apply claude
#apply doc intel

#add new files

from services.Claude.batchApi import check_batches
from system.db.dbfunctions.files import add_new_items
from system.db.dbfunctions.temps import process_temps
import time
from services.Azure.add_ocr import process_files
from services.SharePoint.sharepoint_manager import sync_to_sharepoint
from services.SharePoint.searchSharepoint import maybe_check_failed_uploads
import uvicorn
import threading
import traceback

from system.db.dbfunctions.database import WORK_LOCK

_stop = threading.Event()


#chunking is kidn of part of db syncing but it is a large very important process within this system so should keep it seperate

#this doesn't do anything for now I was just kind of mapping out the different task flows. Eventually maybe I will log the server status and what it is currently doing 
job_states = ["claude_batching", "sharepoint_sync", "claude_processing", "doc_intel", "db_syncing", "chunking"]


# def initial_sharepoint_sync():
    #this is more future tense for this project, it'd be nice but not the most significant thing to get this working considering how much work it will be
    #potentially rename syncing eventually
    #any files that have been modified in sharepoint or deleted. 
    #any files that are on sharepoint but not locally

    #initial sharepoint sync when server starts, too big of a query to run every cycle 

    #if some failed, there is usually 1 or 2 that are too large, see if they have been added manually, then get their id and put it in db

    #check and see if any files are processed and need to be added to sharepoint


#eventually these could be two processing that could be started independantly
def startSever():
    uvicorn.run("app.api:app", host="127.0.0.1", port=8000, log_level="info")

# def main_loop():
#     while not _stop.is_set():
#         if WORK_LOCK.acquire(blocking=False):
#             try:
#                 check_batches()
#                 sync_to_sharepoint()
#                 add_new_items()
#                 skipping this for now
#                 process_files() 
#             finally:
#                 WORK_LOCK.release()
#         else:
#             print("busy")
#         _stop.wait(30)





def main_loop():
    while not _stop.is_set():
        if WORK_LOCK.acquire(blocking=False):
            try:
                # process_temps takes WORK_LOCK itself too (an RLock, so holding it here is fine)
                for step in (check_batches, sync_to_sharepoint, add_new_items, process_temps):
                    try:
                        step()
                    except Exception:
                        print(f"[mainloop] {step.__name__} failed")
                        traceback.print_exc()
            finally:
                WORK_LOCK.release()
        else:
            print("busy")
        _stop.wait(30)




   
if __name__ == "__main__":
    def onStart():
        startSever()
        threading.Thread(target=main_loop, daemon=True).start()



