import os
import sys
from pathlib import Path
from dotenv import load_dotenv

if getattr(sys, "frozen", False):
    APP_DIR = Path(sys.executable).resolve().parent
    ENV_PATH = APP_DIR / ".env"
    SERVER_DIR = APP_DIR
else:
    # Development: .env in the repo's top folder (the folder main.py is in)
    SERVER_DIR = Path(__file__).resolve().parent.parent
    ENV_PATH = SERVER_DIR / ".env"

load_dotenv(ENV_PATH, override=True)

NETWORK_IP = os.environ.get("NETWORK_IP")


def _network_root() -> Path:
    ip = os.environ.get("NETWORK_IP", "").strip()
    if not ip:
        raise RuntimeError(
            f"NETWORK_IP is not set. Check that the environment file exists: {ENV_PATH}"
        )
    return Path(rf"\\{ip}\PSIMain\PSI_Files")


NETWORK_ROOT = _network_root()

def _dir(env_name: str, default_name: str) -> Path:
    value = os.environ.get(env_name, "").strip()
    return Path(value).expanduser() if value else NETWORK_ROOT / default_name

DOCUMENTS_DIR = _dir("DOCUMENTS_DIR", "Locomotive_Scans")
# docs.db (and config.json) live in docs_db in the server's own folder, not on the share.
DB_DIR = SERVER_DIR / "docs_db"
OUTPUT_DIR = _dir("OUTPUT_DIR", "output")
HISTORY_DIR = _dir("HISTORY_DIR", "batch_history")
PRODUCT_LIB_DIR = Path(rf"\\{NETWORK_IP}\PSIMain\Distribution\Product Info Library")

DB_PATH = DB_DIR / "docs.db"
CONFIG_PATH = DB_DIR / "config.json"
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "db" / "config.default.json"
LEGACY_CSV_PATH = SERVER_DIR / "config" / "tree.csv"

# Top folders files come from. Every one of them is flattened onto the same
# SharePoint folder (the roots themselves aren't on SharePoint), and a file's or
# folder's relpath is relative to its own root, which docs.db keeps in
# root_folder (the root's folder name) and root_folder_id.
# The roots now come from the root_folders table (system/db/dbfunctions/roots.py).
# ROOTS is only the fallback for a docs.db whose root_folders table is still
# empty (database.seed_root_folders fills it from these once).
ROOTS = [DOCUMENTS_DIR, PRODUCT_LIB_DIR]
ROOT_DIRS = {root.name: root for root in ROOTS}
if len(ROOT_DIRS) != len(ROOTS):
    raise RuntimeError(f"Two roots share a folder name: {[str(r) for r in ROOTS]}")


def root_dir(root_folder=None, root_folder_id=None) -> Path:
    """The folder a root stands for, from the root_folders table (by id when
    given, else by name). Rows from before there were several roots have no
    root_folder; they are in the documents folder."""
    from system.db.dbfunctions.roots import root_by_id, root_by_name
    root = root_by_id(root_folder_id) if root_folder_id is not None else None
    if root is None and isinstance(root_folder, str) and root_folder:
        root = root_by_name(root_folder)
    if root is not None:
        return root["path"]
    if not isinstance(root_folder, str) or not root_folder:
        return DOCUMENTS_DIR
    try:
        return ROOT_DIRS[root_folder]
    except KeyError:
        raise RuntimeError(f"Unknown root folder {root_folder!r}; add it to the root_folders table") from None


def file_path(row) -> Path:
    """Where a files row (dict, Series or sqlite3.Row with relpath and
    root_folder and/or root_folder_id) is on disk."""
    keys = row.keys() if hasattr(row, "keys") else ()
    root_id = row["root_folder_id"] if "root_folder_id" in keys else None
    if root_id is not None and root_id != root_id:          # NaN from pandas
        root_id = None
    return root_dir(row["root_folder"] if "root_folder" in keys else None, root_id) / row["relpath"]
