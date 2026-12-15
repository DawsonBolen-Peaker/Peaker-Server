import hashlib, re
from datetime import datetime
from pathlib import Path

def now() -> str:
    return datetime.now().isoformat(timespec="seconds")

def rel(p: Path, r: Path) -> str:
    return p.relative_to(r).as_posix()

def sha256_of(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()

def yes_no(value):
    """'yes' / 'no' / True / False / 1 / 0 -> 1 or 0; anything else (None, 'any', '') -> None."""
    if value in (True, 1, "1", "yes", "true"):
        return 1
    if value in (False, 0, "0", "no", "false"):
        return 0
    return None

def join_departments(departments) -> str:
    return "; ".join(d for d in departments or [] if isinstance(d, str) and d.strip())

def is_pdf(name: str) -> bool:
    return Path(name).suffix.lower() == ".pdf"

SYSTEM_FILES = {"thumbs.db", "ehthumbs.db", "desktop.ini", ".ds_store"}


def is_system_file(name: str) -> bool:
    name = name.lower()
    return name in SYSTEM_FILES or name.startswith(("~$", "._"))

# ---------- file types ----------
# The one list of file types the system picks up, grouped the way the scan
# manager's root folder popup shows them (GET /manager/file_types sends this).
# The keys match the client's icon names (file-icon-<key>.svg). To pick up a
# new type, add its extension to a group (or a new group) here; ingest, the
# root dropdown and accepted_file_types all follow.
FILE_TYPE_GROUPS = {
    "pdf":  {"label": "PDF",        "extensions": [".pdf"]},
    "docx": {"label": "Word",       "extensions": [".docx", ".doc"]},
    "xls":  {"label": "Excel",      "extensions": [".xlsx", ".xls"]},
    "ppt":  {"label": "PowerPoint", "extensions": [".pptx", ".ppt"]},
    "img":  {"label": "Images",     "extensions": [".jpg", ".jpeg", ".png", ".tif", ".tiff"]},
    "txt":  {"label": "Text / CSV", "extensions": [".txt", ".csv"]},
}
ALL_TYPES = "all"

accepted_file_types = [ext for g in FILE_TYPE_GROUPS.values() for ext in g["extensions"]]


def is_accepted_file(n) -> bool:
    """File types picked up at all (any case: Scan.PDF counts)."""
    return Path(n).suffix.lower() in accepted_file_types


def parse_tracked_types(value):
    """root_folders.file_types_tracked -> a set of extensions with the dot
    (".pdf"), or None for every accepted type. Takes a JSON array or a
    comma separated string, of extensions (with or without the dot) or group
    names (img, docx, ...). NULL, '', [] and anything with "all" in it = all."""
    import json
    if value is None:
        return None
    items = value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            items = json.loads(text)
        except ValueError:
            items = text.split(",")
        if isinstance(items, str):
            items = [items]
    exts = set()
    for item in items or []:
        token = str(item).strip().lower().lstrip(".")
        if not token:
            continue
        if token == ALL_TYPES:
            return None
        if token in FILE_TYPE_GROUPS:
            exts.update(FILE_TYPE_GROUPS[token]["extensions"])
        else:
            exts.add("." + token)
    return exts or None


def tracked_types_json(types) -> str:
    """What add_root stores in file_types_tracked: ["all"] when types is
    empty, holds "all" or covers every group; else the extensions without
    dots, e.g. ["pdf", "docx", "doc"]. Unknown types are refused (ValueError)."""
    import json
    exts = parse_tracked_types(list(types or []))
    if exts is None or set(accepted_file_types) <= exts:
        return json.dumps([ALL_TYPES])
    unknown = sorted(e for e in exts if e not in accepted_file_types)
    if unknown:
        raise ValueError(f"Not a file type the system picks up: {', '.join(unknown)}")
    return json.dumps([e.lstrip(".") for e in accepted_file_types if e in exts])


def tracked_groups(value) -> list[str]:
    """The group keys a file_types_tracked value covers (any extension of the
    group counts), or ["all"]. For showing a root's tracked types."""
    exts = parse_tracked_types(value)
    if exts is None:
        return [ALL_TYPES]
    return [k for k, g in FILE_TYPE_GROUPS.items() if exts & set(g["extensions"])]


def is_tracked_type(name: str, tracked) -> bool:
    """tracked is parse_tracked_types()'s result (None = every accepted type)."""
    return is_accepted_file(name) and (tracked is None or Path(name).suffix.lower() in tracked)


# ---------- scanner default names ----------
# The only names Claude may replace: what the scanners call a file, e.g. Doc0337,
# Onesided0085, upstairs_double_sided_0001, upstairs_one_sided_0001, and copies
# like upstairs_double_sided_0002-1 or "Doc0337 (2)". Every other name is a
# person's and stays as it is.
SCANNER_NAME = re.compile(
    r"(?:upstairs[ _-]?)?(?:doc|one[ _-]?sided|double[ _-]?sided)[ _-]?\d+(?:[ _-]\d+)?(?:\s*\(\d+\))?",
    re.IGNORECASE)


def is_scanner_default_name(name: str) -> bool:
    """True when a file name (with or without its extension) is a scanner's
    numbered default name, so Claude may give it a real one."""
    stem = Path(name).stem if Path(name).suffix.lower() in accepted_file_types else name
    return bool(SCANNER_NAME.fullmatch(stem.strip()))

# ---------- names on SharePoint ----------

def is_top_level(relpath: str) -> bool:
    """Directly inside a root. Every root is flattened onto the same SharePoint
    folder, so only these can have the same name on SharePoint; deeper ones sit
    under a parent folder that is already unique there."""
    return Path(relpath).parent.as_posix() in ("", ".")

def free_name(name: str, root_folder: str, taken, is_file: bool = False) -> str:
    """name if it isn't taken, else name with its root added, e.g.
    "Manuals (Product Info Library)" or "Price list (Product Info Library).pdf",
    with a number after the root if that is taken too."""
    if name.casefold() not in taken:
        return name
    stem, suffix = (Path(name).stem, Path(name).suffix) if is_file else (name, "")
    n = 1
    while True:
        tag = root_folder if n == 1 else f"{root_folder} {n}"
        candidate = f"{stem} ({tag}){suffix}"
        if candidate.casefold() not in taken:
            return candidate
        n += 1
