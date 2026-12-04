#aparantly i need this because i am importing it. I will likely get rid of it unless it has actual helper functions that I need
import base64, multiprocessing, os, queue, re, threading, unicodedata
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))     # repo top folder

import numpy as np
import pymupdf as pmdf

try:
    import truststore
    truststore.inject_into_ssl()
except Exception:
    pass

MIN_SCORE = 75          # pages scoring under this are also sent to Claude as an image
JUNK_RATIO_MAX = 0.5    # more than half the words under 2 letters/digits: broken OCR (see junk_ratio)
JUNK_MIN_WORDS = 20     # junk_ratio only counts on pages with at least this many words
MIN_TEXT_CHARS = 40     # less clean text than this on an inked page: likely a drawing or photo
DRAWING_INK = 0.06      # a page this inked (6% dark pixels) with under DRAWING_MAX_CHARS of text
DRAWING_MAX_CHARS = 300 #   is mostly picture: send it as an image
INK_DPI = 40            # tiny render, only to measure ink
USE_RAPIDOCR = False    # OCR pages that have no text layer at all (slow; needs rapidocr_onnxruntime)
DROP_BELOW = 0.5        # RapidOCR boxes under this confidence are treated as noise and dropped
OCR_DPI = 200           # render resolution for RapidOCR
IMAGE_LONG_EDGE = 1600  # pixels; Claude scales larger images down anyway, so bigger only costs more
NATIVE_MIN_CHARS = 20   # a page with no images and at least this much text is a digital page
BLANK_INK = 0.003       # under 0.3% dark pixels and no text: the page looks blank
# OCR processes, and the threads each one's model may use. Left alone, every
# process would use all the cores and they'd fight over the CPU, so the cores
# are shared out between them.
CPUS = os.cpu_count() or 2
OCR_WORKERS = max(1, min(4, CPUS // 2))
PROGRESS_EVERY = 10     # log a line every this many pages of a file

_engine = None
_engine_threads = -1                # -1: the model's default (all cores)
_progress_queue = None              # in an OCR process: where page progress goes
_engine_lock = threading.Lock()     # one OCR at a time per process; the model is shared
_run_lock = threading.Lock()        # one ocr_unscanned at a time
_file_locks: dict[str, threading.Lock] = {}
_file_locks_lock = threading.Lock()


def _no_progress(done, total):
    pass


def _get_engine():
    global _engine
    if _engine is None:
        from rapidocr_onnxruntime import RapidOCR
        try:
            _engine = RapidOCR(intra_op_num_threads=_engine_threads, inter_op_num_threads=1)
        except TypeError:           # older rapidocr without these settings
            _engine = RapidOCR()
    return _engine


# ---------- cleaning ----------

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f�]")

def clean_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = _CONTROL.sub("", text)
    return re.sub(r"[ \t]+", " ", text).strip()


# Characters scanner OCR puts where it couldn't read something.
_BOXES = set("□■▯▢◻◼▪▫●○◊¤§¶")
_WORD_CHARS = re.compile(r"[A-Za-z0-9]")
_LONE_JUNK = {"?", "|", "~", "^", "`", "'", '"', "\\"}


def _junk_token(tok: str) -> bool:
    """A scanner OCR leftover rather than a word, number or part number."""
    if any(c in _BOXES for c in tok):
        return True
    if "??" in tok or ("?" in tok[:-1] and _WORD_CHARS.search(tok)):
        return True                         # ?? runs, or ? inside a word (Gov?rnor)
    alnum = len(_WORD_CHARS.findall(tok))
    if alnum == 0:
        return len(tok) > 1 or tok in _LONE_JUNK  # symbol clusters; keep lone - & / etc.
    return alnum / len(tok) < 0.5 and len(tok) > 3  # mostly symbols: ")(%$#l"


# this is new. apparently we can do this to also spot some more errored pages:
# OCR that broke words apart ("T h e  v a l v e") or left fragments behind.
def junk_ratio(text):
    tokens = text.split()
    if not tokens:
        return 1.0
    junk = [t for t in tokens if len(re.sub(r'[^A-Za-z0-9]', '', t)) < 2]
    return len(junk) / len(tokens)


def clean_scanner_text(raw: str) -> tuple[str, float]:
    """Scanner OCR text -> (cleaned text, score 0-100). The score is the share of
    characters kept, so a page that was mostly junk scores low."""
    text = clean_text(raw)
    total = kept = 0
    lines = []
    for line in text.splitlines():
        toks = line.split()
        total += sum(len(t) for t in toks)
        good = [t for t in toks if not _junk_token(t)]
        kept += sum(len(t) for t in good)
        if good:
            lines.append(" ".join(good))
    score = 100.0 * kept / total if total else 0.0
    return "\n".join(lines), round(score, 1)


def _ink(page) -> float:
    """Share of dark pixels on the page, from a tiny grayscale render."""
    pix = page.get_pixmap(dpi=INK_DPI, colorspace=pmdf.csGRAY, alpha=False)
    img = np.frombuffer(pix.samples, dtype=np.uint8)
    return round(float(np.mean(img < 128)), 4) if img.size else 0.0


def _is_noise(text: str) -> bool:
    """Stray marks the OCR picked up: one or two characters with no letter or digit."""
    return len(text) <= 2 and not any(c.isalnum() for c in text)


def boxes_to_lines(result) -> tuple[str, float]:
    """RapidOCR boxes -> (text in reading order, score 0-100).
    Boxes are grouped into lines by height, left to right within a line.
    The score is the OCR confidence averaged over characters kept."""
    boxes = []
    for box, text, score in result or []:
        text, score = clean_text(str(text)), float(score)
        if not text or score < DROP_BELOW or _is_noise(text):
            continue
        ys = [p[1] for p in box]
        xs = [p[0] for p in box]
        boxes.append({"x": min(xs), "cy": (min(ys) + max(ys)) / 2, "h": max(ys) - min(ys),
                      "text": text, "score": score})
    if not boxes:
        return "", 0.0
    boxes.sort(key=lambda b: (b["cy"], b["x"]))
    lines, current = [], [boxes[0]]
    for b in boxes[1:]:
        ref = current[-1]
        if abs(b["cy"] - ref["cy"]) <= max(ref["h"], b["h"]) * 0.5:
            current.append(b)
        else:
            lines.append(current)
            current = [b]
    lines.append(current)
    text = "\n".join(" ".join(b["text"] for b in sorted(line, key=lambda b: b["x"])) for line in lines)
    chars = sum(len(b["text"]) for b in boxes)
    score = 100 * sum(b["score"] * len(b["text"]) for b in boxes) / chars
    return text, round(score, 1)


# ---------- one page ----------

def _pixels(page, dpi):
    pix = page.get_pixmap(dpi=dpi, colorspace=pmdf.csRGB, alpha=False)
    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
    return img[:, :, ::-1].copy()      # RGB -> BGR, what the OCR models expect


def read_page(page) -> dict:
    """{"text", "score", "source", "ink", "send_image"} for one pymupdf page.
    source is "text" (digital page), "scanner" (the scanner's OCR) or "ocr" (RapidOCR)."""
    scanned = bool(page.get_images())
    raw = page.get_text()
    text, score = clean_scanner_text(raw)
    if not scanned and len(text) >= MIN_TEXT_CHARS:
        return {"text": text, "score": 100.0, "source": "text", "ink": 1.0, "send_image": False}
    ratio = junk_ratio(raw)
    if ratio > JUNK_RATIO_MAX and len(raw.split()) >= JUNK_MIN_WORDS:
        score = min(score, round(100.0 * (1 - ratio), 1))     # broken words: score it low
    ink = _ink(page)
    source = "scanner"
    if not text and USE_RAPIDOCR and ink >= BLANK_INK:
        with _engine_lock:
            result, _ = _get_engine()(_pixels(page, OCR_DPI))
        text, score = boxes_to_lines(result)
        source = "ocr"
    picture = ink >= BLANK_INK and (len(text) < MIN_TEXT_CHARS
                                    or (ink >= DRAWING_INK and len(text) < DRAWING_MAX_CHARS))
    send = score < MIN_SCORE or picture or not text
    return {"text": text, "score": score, "source": source, "ink": ink, "send_image": send}


def looks_blank(p: dict) -> bool:
    return not p["text"] and p["ink"] < BLANK_INK


def image_reason(p: dict) -> str:
    """Why a page is sent as an image, for the log."""
    if looks_blank(p):
        return "looks blank"
    if not p["text"]:
        return "no text"
    if p["score"] < MIN_SCORE:
        return f"score {p['score']:.0f}"
    return "drawing/photo"


def _print_progress(name, page, total):
    print(f"  Reading {name}: page {page} of {total}")


def read_file(path, on_page=_print_progress) -> list[dict]:
    """Every page of a PDF or image, numbered from 1. Calls on_page(name, page,
    total) every PROGRESS_EVERY pages, so long files show they're moving.
    Word, Excel, PowerPoint and text files are read as text instead
    (textExtract.py): one page per sheet / slide / stretch of text."""
    path = Path(path)
    if path.suffix.lower() in TEXT_EXTRACT_TYPES:
        from workers.processing.textExtract import read_text_file
        return read_text_file(path)
    pages = []
    with pmdf.open(str(path)) as doc:
        total = len(doc)
        for i, page in enumerate(doc, 1):
            pages.append({"page": i, **read_page(page)})
            if total > PROGRESS_EVERY and (i == 1 or i % PROGRESS_EVERY == 0 or i == total):
                on_page(path.name, i, total)
    return pages


def _read_in_worker(path) -> list[dict]:
    """read_file in an OCR process: page progress goes back to the app's log."""
    return read_file(path, on_page=lambda *a: _progress_queue.put(a))


def page_image(path, page_no: int) -> dict:
    """An image content block of one page (numbered from 1), for Claude."""
    with pmdf.open(str(path)) as doc:
        page = doc[page_no - 1]
        long_edge_pt = max(page.rect.width, page.rect.height) or 1
        dpi = max(50, min(150, int(IMAGE_LONG_EDGE * 72 / long_edge_pt)))
        data = page.get_pixmap(dpi=dpi, colorspace=pmdf.csRGB, alpha=False).tobytes("jpeg", jpg_quality=80)
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                        "data": base64.standard_b64encode(data).decode()}}


# ---------- files and docs.db ----------

def stamp_of(path: Path) -> str:
    """Which version of a file the pages came from (size and modified time)."""
    st = Path(path).stat()
    return f"{st.st_size}:{int(st.st_mtime)}"


def _summary(name: str, pages: list[dict]) -> str:
    sent = [p for p in pages if p["send_image"]]
    blank = [p["page"] for p in sent if looks_blank(p)]
    return (f"  {name}: {len(pages)} pages, {len(sent)} to send as images"
            + (f" ({len(blank)} look blank: {blank})" if blank else ""))


def ocr_document(path, file_id: str) -> list[dict]:
    """A file's pages from docs.db, reading the file first if it hasn't been
    (or has changed since). Used when a file is sent before ocr_unscanned got to it."""
    from system.db.dbfunctions.queries.queries import get_pages
    from system.db.dbfunctions.files import save_pages
    path = Path(path)
    with _file_locks_lock:
        lock = _file_locks.setdefault(file_id, threading.Lock())
    with lock:
        stamp = stamp_of(path)
        pages = get_pages(file_id, stamp)
        if pages is None:
            pages = read_file(path)
            print(_summary(path.name, pages))
            save_pages(file_id, stamp, pages)
        return pages


def load_pages(file_id: str) -> list[dict] | None:
    """A file's pages as stored, for the rebuild."""
    from system.db.dbfunctions.queries.queries import get_pages
    return get_pages(file_id)


def _init_worker(threads, progress_queue):
    global _engine_threads, _progress_queue
    _engine_threads, _progress_queue = threads, progress_queue
    # The processes only OCR; keep them from printing the model's own warnings twice.
    import logging
    logging.getLogger().setLevel(logging.ERROR)


def _relay_progress(progress_queue, stop):
    """Print the OCR processes' page progress here, so it reaches the app's log."""
    while not stop.is_set():
        try:
            _print_progress(*progress_queue.get(timeout=0.5))
        except queue.Empty:
            pass
        except (EOFError, OSError):
            return


def ocr_unscanned(on_progress=_no_progress, workers: int = OCR_WORKERS) -> tuple[int, int]:
    """Read every unscanned file that has no pages yet (or has changed), several
    files at a time in separate processes, and store the pages in docs.db.
    Returns (files read, files that could not be read). Safe to call again
    while it runs: the second call waits, then finds nothing left to do."""
    from system.db.dbfunctions.database import files_for_ocr
    from system.db.dbfunctions.files import save_pages
    from system.paths import file_path
    with _run_lock:
        todo = []
        for row in files_for_ocr().to_dict("records"):
            path = file_path(row)
            if path.suffix.lower() not in OCR_TYPES:
                continue
            try:
                stamp = stamp_of(path)
            except OSError:
                continue                    # gone; the next refresh drops it
            if row["ocr_stamp"] != stamp:
                todo.append((row["id"], path, stamp))
        if not todo:
            return 0, 0
        if not USE_RAPIDOCR:
            # Reading text layers is quick, so no OCR processes needed.
            print(f"Reading {len(todo)} files...")
            done = failed = 0
            on_progress(0, len(todo))
            for file_id, path, stamp in todo:
                try:
                    pages = read_file(path)
                    save_pages(file_id, stamp, pages)
                    print(_summary(path.name, pages))
                    done += 1
                except Exception as e:
                    failed += 1
                    print(f"  could not read {path.name}: {e} (it will be read when it's sent)")
                on_progress(done + failed, len(todo))
            print(f"Finished reading: {done} files" + (f", {failed} could not be read" if failed else ""))
            return done, failed
        n = min(workers, len(todo))
        threads = max(1, CPUS // n)
        print(f"Reading {len(todo)} files with OCR ({n} at a time, {threads} threads each)...")
        done = failed = 0
        on_progress(0, len(todo))
        progress_queue, stop = multiprocessing.Queue(), threading.Event()
        relay = threading.Thread(target=_relay_progress, args=(progress_queue, stop), daemon=True)
        relay.start()
        with ProcessPoolExecutor(max_workers=n, initializer=_init_worker,
                                 initargs=(threads, progress_queue)) as pool:
            futures = {pool.submit(_read_in_worker, str(path)): (file_id, path, stamp)
                       for file_id, path, stamp in todo}
            for fut in as_completed(futures):
                file_id, path, stamp = futures[fut]
                try:
                    pages = fut.result()
                    save_pages(file_id, stamp, pages)
                    print(_summary(path.name, pages))
                    done += 1
                except Exception as e:
                    failed += 1
                    print(f"  OCR could not read {path.name}: {e} (it will be read when it's sent)")
                on_progress(done + failed, len(todo))
        stop.set()
        relay.join(timeout=2)
        print(f"OCR finished: {done} files read" + (f", {failed} could not be read" if failed else ""))
        return done, failed


from workers.processing.textExtract import TEXT_EXTRACT_TYPES

# Files whose pages are read here and sent to Claude as numbered text (plus
# page images for poor pages). Since every file type now goes to Claude, that
# is every accepted type: PDFs and images through pymupdf, the rest as text.
IMAGE_PAGE_TYPES = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff"}
OCR_TYPES = IMAGE_PAGE_TYPES | TEXT_EXTRACT_TYPES


def full_text(pages: list[dict], corrections: dict[int, str] | None = None) -> str:
    """Text for the PDF's text layer, [[Page N]] per page: Claude's text where it
    corrected a page, and our own OCR text on pages that had no text layer.
    Pages that already carry text (digital, or the scanner's OCR) get nothing
    extra, or the text would show up twice when copied."""
    corrections = corrections or {}
    return "\n".join(f"[[Page {p['page']}]]\n"
                     + corrections.get(p["page"], p["text"] if p["source"] == "ocr" else "")
                     for p in pages)


if __name__ == "__main__":
    for p in read_file(Path(sys.argv[1])):
        print(f"--- page {p['page']}  score {p['score']}  ink {p['ink']}  ({p['source']})"
              + ("  -> image" if p["send_image"] else "") + f"\n{p['text'][:500]}")
