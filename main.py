import multiprocessing
from system.db.dbfunctions.database import WORK_LOCK, UNSCANNED, IN_PROGRESS, init_db
from system.db.dbfunctions.files import add_new_items, files_with_status
from system.editConfigFiles import ensure_config
from system.paths import SERVER_DIR
from workers.processing.localScan import preview
from services.Claude.batchApi import BatchPoller, check_batches
from workers.processing.runner import run_all, uses_batch, BATCH_THRESHOLD, estimate
from services.SharePoint.sharepoint_manager import sync_to_sharepoint
from workers.mainloop.mainloop import main_loop
import threading

import uvicorn

PREVIEW_LIMIT = 50  

def startup():
    init_db()
    ensure_config()


if __name__ == "__main__":
    multiprocessing.freeze_support()  
    startup()
    threading.Thread(target=main_loop, daemon=True).start()
    uvicorn.run("services.api.api:app", host="127.0.0.1", port=8000, log_level="info")




       

      


