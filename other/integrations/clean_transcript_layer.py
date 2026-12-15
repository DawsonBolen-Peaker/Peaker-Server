r"""Take the hidden Claude transcript off old scanned PDFs and rebuild their search chunks.

What happened: on 2026-10-13 the rebuild step wrote Claude's whole transcript of
a scan as hidden 6pt Helvetica text on page 1 (top left, with [Page N] and
[Figure: ...] markers in it), on top of the scanner's own (Courier) OCR layer.
The chunker then read page 1 with both layers, so those files have two sets of
chunks: one from the scanner OCR with the right pages, and one from the
transcript with every chunk on page 1.

For each file this script:
  1. rewrites the PDF in place without the hidden Helvetica text on page 1.
     The scanner OCR layer, the images and the metadata (Title, Subject,
     Keywords, /DocServerId) stay as they are. The new PDF is checked before it
     replaces the old one (same pages, same scanner text, no hidden text left).
  2. rebuilds the file's chunks, favoring the transcript:
       - the transcript is split into pages by its [Page N] markers (blank pages
         the rebuild took out are allowed for; files.pages_removed). With no
         markers, each transcript line is placed on a page by matching its words
         against the scanner OCR of every page.
       - transcript chunks keep Claude's title, summary, keywords, type and
         chunk_uuid, and get their real pages (page_start / page_end).
       - scanner-OCR chunks are dropped where the transcript covers their pages,
         and kept for pages the transcript has nothing for.
       - transcript pages no chunk covers get a chunk of their own ("Page N").
     chunks_fts follows through the chunks table's triggers.
  3. logs every failure and edge case to issues_<run>.csv (file_id, uuid, path,
     stage, reason). kind is "failed" (file not changed), "edge" (changed,
     but worth a look) or "skipped" (nothing to do: already cleaned, or no hidden text). Rows with kind "failed" can be fed back with --csv.

The transcript of every cleaned file is saved to transcripts\<uuid>.json first,
so a file whose PDF was cleaned but whose chunks were not (e.g. docs.db locked)
can still be finished by running it again.

Dry run by default: everything is worked out and reported, nothing is written.

Run from the Peaker-Server folder (docs.db is system.paths.DB_PATH, the ip comes from .env):
    python -m other.integrations.clean_transcript_layer --csv targets.csv --limit 10            # dry run
    python -m other.integrations.clean_transcript_layer --csv targets.csv --limit 10 --apply
    python -m other.integrations.clean_transcript_layer --ids 1234,5678 --apply
    python -m other.integrations.clean_transcript_layer --csv output\transcript_cleanup\issues_<run>.csv --apply
targets.csv: a column named uuid, id, file_id, relpath or path (or no header, one per line).
Options: --db, --ip, --out DIR, --with-copies (also clean byte-identical copies, see below),
         --include-untracked, --find (check every scanned PDF instead of a list).

Copies: rows of other files with the same sha256 (duplicates) point at files with
the same bytes, so they carry the hidden text too. They're listed as edge cases;
--with-copies rewrites them with the same cleaned bytes and updates their sha256.

Output goes to other\integrations\output\transcript_cleanup (report_<run>.csv,
issues_<run>.csv, transcripts\). Nothing is ever deleted: a temp file that could
not be put in place is moved to <Peaker-Server>\quarantine.
"""
import argparse, csv, hashlib, io, json, os, re, shutil, sqlite3, sys, uuid
from collections import Counter
from datetime import datetime
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[2]
QUARANTINE = SERVER_DIR / "quarantine"
OUT_DIR = SERVER_DIR / "other" / "integrations" / "output" / "transcript_cleanup"

MAIN_ROOT_NAME = "Locomotive_Scans"
HIDDEN_MAX_SIZE = 6.01          # the transcript was written at 6pt
MIN_HIDDEN_CHARS = 2            # at least this many hidden Helvetica characters on page 1
PAGE_CHUNK_SOURCE = "transcript_cleanup"
PAGE_CHUNK_MAX_CHARS = 6000     # a transcript page longer than this becomes several chunks
MIN_PAGE_TEXT = 20              # characters a transcript page needs to count as having text
COVERED_SHARE = 0.5             # share of a transcript page that chunks must cover to count as covered
LOW_MATCH = 0.3                 # a transcript page matching less of its OCR page than this is logged

SHOW_OPS = {b"Tj", b"TJ", b"'", b'"'}
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
MARKER_RE = re.compile(r"^\s*\[{1,2}\s*page\s+(\d+)\s*\]{1,2}[\s:.\-]*(.*)$", re.I)
HEADER_RE = re.compile(r"^\s*-{2,}\s*original\s+pages?\s+(\d+)\s*(?:-|to)\s*(\d+)\s*-{2,}\s*$", re.I)
INLINE_MARKER_RE = re.compile(r"\[{1,2}\s*page\s+\d+\s*\]{1,2}|-{2,}\s*original\s+pages?\s+\d+\s*(?:-|to)\s*\d+\s*-{2,}", re.I)
TOKEN_RE = re.compile(r"[a-z0-9]+")


class Failed(Exception):
    """The file can't be cleaned; stage says where it stopped."""
    def __init__(self, stage, reason):
        super().__init__(reason)
        self.stage, self.reason = stage, reason


class Skipped(Failed):
    """Nothing to do for this file (already cleaned, or no hidden transcript)."""


# ---------- setup ----------

def defaults():
    """(DB_PATH, NETWORK_IP) from system.paths when it loads, else the usual places."""
    if str(SERVER_DIR) not in sys.path:
        sys.path.insert(0, str(SERVER_DIR))
    try:
        from system.paths import DB_PATH, NETWORK_IP
        return Path(DB_PATH), NETWORK_IP
    except Exception:
        return SERVER_DIR / "docs_db" / "docs.db", os.environ.get("NETWORK_IP")


def connect(db_path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=60, isolation_level=None)   # transactions are explicit
    conn.row_factory = sqlite3.Row
    return conn


def check_db(conn) -> None:
    have = {r["name"] for r in conn.execute("PRAGMA table_info(files)")}
    missing = {"tracked", "root_folder_id", "chunked", "chunk_status", "pages_removed"} - have
    if missing:
        raise SystemExit(f"files has no {', '.join(sorted(missing))} column yet; run the server once first")
    triggers = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
    if not {"chunks_ai", "chunks_ad"} <= triggers:
        raise SystemExit("chunks has no chunks_ai / chunks_ad triggers, so chunks_fts would fall out of step;"
                         " run the server once first (database.connect adds them)")


def full_path(ip, root_relpath: str, relpath: str) -> Path:
    root = str(root_relpath).replace("/", "\\").strip("\\")
    rel = str(relpath).replace("/", "\\").strip("\\")
    if Path(root).is_absolute():                     # a local root (testing)
        return Path(root) / rel
    if not ip:
        raise Failed("find", "no file server ip: NETWORK_IP isn't in .env and --ip wasn't given")
    return Path(rf"\\{ip}\{root}\{rel}")


FILE_QUERY = (
    "SELECT f.file_id, f.uuid, f.relpath, f.current_name, f.root_folder, f.status, f.sha256,"
    " COALESCE(f.tracked, 1) AS tracked, COALESCE(f.pages_removed, '') AS pages_removed,"
    " f.chunked, f.chunk_status, f.doc_title, f.doc_keywords, r.relpath AS root_relpath"
    " FROM files f LEFT JOIN root_folders r ON r.id = COALESCE(f.root_folder_id,"
    "   (SELECT id FROM root_folders WHERE root_name = COALESCE(NULLIF(f.root_folder, ''), ?)))")


def shown_path(ip, row) -> str:
    """The file's path for the logs, or its relpath when there is no full path."""
    try:
        return str(full_path(ip, row["root_relpath"], row["relpath"])) if row["root_relpath"] else row["relpath"]
    except Failed:
        return row["relpath"]


# ---------- which files ----------

def _classify(value: str):
    value = value.strip().strip('"')
    if not value:
        return None
    if UUID_RE.match(value):
        return ("uuid", value)
    if value.isdigit():
        return ("file_id", int(value))
    return ("relpath", value)


def read_targets(path) -> list:
    """[(kind, value), ...] from a CSV or a plain list. Rows with a kind column
    (an issues file of this script) count only when kind is failed."""
    text = Path(path).read_text(encoding="utf-8-sig")
    rows = [r for r in csv.reader(io.StringIO(text)) if r and any(c.strip() for c in r)]
    if not rows:
        return []
    header = [c.strip().lower() for c in rows[0]]
    known = [n for n in ("uuid", "file_uuid", "id", "file_id", "relpath", "path", "full_path") if n in header]
    if not known:                                    # no header: the first cell of every row
        return [t for t in (_classify(r[0]) for r in rows) if t]
    kind_col = header.index("kind") if "kind" in header else None
    col = header.index(known[0])
    out = []
    for r in rows[1:]:
        if kind_col is not None and kind_col < len(r) and r[kind_col].strip().lower() != "failed":
            continue
        if col < len(r):
            t = _classify(r[col])
            if t:
                out.append(t)
    return out


def resolve(conn, targets) -> tuple[list, list]:
    """(file rows, values that matched no row), in the order given, each file once."""
    rows, missing, seen = [], [], set()
    for kind, value in targets:
        if kind == "uuid":
            found = conn.execute(FILE_QUERY + " WHERE f.uuid = ?", (MAIN_ROOT_NAME, value)).fetchall()
        elif kind == "file_id":
            found = conn.execute(FILE_QUERY + " WHERE f.file_id = ?", (MAIN_ROOT_NAME, value)).fetchall()
        else:
            norm = value.replace("\\", "/").strip("/")
            found = conn.execute(FILE_QUERY + " WHERE REPLACE(f.relpath, '\\', '/') = ?",
                                 (MAIN_ROOT_NAME, norm)).fetchall()
            if not found:                            # a full path: a row whose relpath ends it
                name = norm.rsplit("/", 1)[-1]
                found = [r for r in conn.execute(FILE_QUERY + " WHERE f.current_name = ? OR f.relpath LIKE ?",
                                                 (MAIN_ROOT_NAME, name, "%" + name))
                         if norm.lower().endswith("/" + r["relpath"].replace("\\", "/").strip("/").lower())]
        if not found:
            missing.append(str(value))
        for r in found:
            if r["file_id"] not in seen:
                seen.add(r["file_id"])
                rows.append(r)
    return rows, missing


def all_scanned_pdfs(conn) -> list:
    return conn.execute(FILE_QUERY + " WHERE f.status = 'scanned' AND lower(f.relpath) LIKE '%.pdf'"
                        " ORDER BY f.file_id", (MAIN_ROOT_NAME,)).fetchall()


# ---------- the hidden text in the PDF ----------

def _is_hidden(font_name: str) -> bool:
    return "helvetica" in (font_name or "").lower()


def hidden_counts(doc) -> list:
    """Per page of a pymupdf document: (hidden Helvetica <=6pt characters, other characters)."""
    out = []
    for page in doc:
        hidden = other = 0
        for block in page.get_text("dict").get("blocks", []):
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    n = len(span.get("text", "").strip())
                    if _is_hidden(span.get("font")) and span.get("size", 99) <= HIDDEN_MAX_SIZE:
                        hidden += n
                    else:
                        other += n
        out.append((hidden, other))
    return out


def ocr_texts(doc) -> list:
    """Each page's text without hidden Helvetica spans (the scanner's OCR), line by line."""
    pages = []
    for page in doc:
        lines = []
        for block in page.get_text("dict").get("blocks", []):
            for line in block.get("lines", []):
                text = "".join(s.get("text", "") for s in line.get("spans", [])
                               if not (_is_hidden(s.get("font")) and s.get("size", 99) <= HIDDEN_MAX_SIZE))
                if text.strip():
                    lines.append(text.strip())
        pages.append("\n".join(lines))
    return pages


def _string_bytes(obj) -> bytes:
    from pypdf.generic import ByteStringObject, TextStringObject
    if isinstance(obj, ByteStringObject):
        return bytes(obj)
    if isinstance(obj, TextStringObject):
        try:
            return obj.get_original_bytes()
        except Exception:
            return str(obj).encode("cp1252", errors="replace")
    return b""


def _shown_text(operands, op) -> str:
    """The text a show operator draws, decoded as WinAnsi (how the overlay wrote it)."""
    if op == b"TJ":
        parts = [_string_bytes(x) for x in (operands[0] if operands else [])]
    elif op == b'"':
        parts = [_string_bytes(operands[2])] if len(operands) > 2 else []
    else:
        parts = [_string_bytes(operands[0])] if operands else []
    return b"".join(parts).decode("cp1252", errors="replace")


def strip_hidden(page) -> list:
    """Remove the hidden text (Helvetica, <= 6pt) from a pypdf page's content
    stream. Returns the lines it drew, in order (the overlay drew one line per Tj)."""
    contents = page.get_contents()
    if contents is None:
        return []
    resources = page.get("/Resources")
    resources = resources.get_object() if resources is not None else {}
    fonts = resources.get("/Font")
    fonts = fonts.get_object() if fonts is not None else {}
    base = {}

    def hidden(font) -> bool:
        if font is None:
            return False
        name, size = font
        if name not in base:
            try:
                base[name] = str(fonts[name].get_object().get("/BaseFont", ""))
            except Exception:
                base[name] = ""
        return _is_hidden(base[name]) and size <= HIDDEN_MAX_SIZE

    font, stack, keep, lines = None, [], [], []
    block_start, block_removed, block_shows = None, False, 0
    for operands, op in contents.operations:
        if op == b"q":
            stack.append(font)
        elif op == b"Q":
            font = stack.pop() if stack else font
        elif op == b"Tf" and len(operands) >= 2:
            try:
                font = (str(operands[0]), abs(float(operands[1])))
            except (TypeError, ValueError):
                font = None
        if op in SHOW_OPS and hidden(font):
            lines.append(_shown_text(operands, op))
            block_removed = True
            continue
        if op == b"BT":
            block_start, block_removed, block_shows = len(keep), False, 0
        elif op in SHOW_OPS:
            block_shows += 1
        keep.append((operands, op))
        if op == b"ET" and block_start is not None:
            if block_removed and not block_shows:          # nothing left in it: drop the whole BT ... ET
                del keep[block_start:]
            block_start = None
    if lines:
        contents.operations = keep
        page.replace_contents(contents)
    return lines


def _meta(reader) -> dict:
    m = reader.metadata or {}
    return {k: str(m.get(k) or "") for k in ("/Title", "/Subject", "/Keywords", "/DocServerId")}


def clean_pdf(data: bytes):
    """(cleaned PDF bytes, hidden lines, wrap width, notes). Raises Failed when
    the result doesn't check out."""
    import pymupdf
    from pypdf import PdfReader, PdfWriter

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise Failed("read", "PDF is encrypted")
        writer = PdfWriter(clone_from=reader)
    except Failed:
        raise
    except Exception as e:
        raise Failed("read", f"pypdf could not open it: {e}")

    page = writer.pages[0]
    lines = strip_hidden(page)
    if sum(len(l.strip()) for l in lines) < MIN_HIDDEN_CHARS:
        raise Failed("strip", "pymupdf sees hidden Helvetica on page 1 but it isn't in the page's content"
                              " stream (in a form XObject?)")
    width = max(int((float(page.mediabox.width) - 4) / 3), 20)      # what reconstructFile wrapped at
    if reader.metadata:
        writer.add_metadata({k: v for k, v in reader.metadata.items()})
    out = io.BytesIO()
    writer.write(out)
    new = out.getvalue()

    # check it before anything is written
    with pymupdf.open(stream=data, filetype="pdf") as old_doc, pymupdf.open(stream=new, filetype="pdf") as new_doc:
        if len(old_doc) != len(new_doc):
            raise Failed("check", f"page count changed ({len(old_doc)} -> {len(new_doc)})")
        before, after = hidden_counts([old_doc[0]])[0], hidden_counts([new_doc[0]])[0]
        if after[0]:
            raise Failed("check", f"{after[0]} hidden Helvetica characters still on page 1")
        if abs(after[1] - before[1]) > max(2, before[1] * 0.01):
            raise Failed("check", f"page 1's other text changed ({before[1]} -> {after[1]} characters)")
    if _meta(PdfReader(io.BytesIO(new))) != _meta(reader):
        raise Failed("check", "metadata (Title / Subject / Keywords / DocServerId) changed")
    return new, lines, width


# ---------- the transcript ----------

def tokens(text: str) -> list:
    return TOKEN_RE.findall((text or "").lower())


def unwrap(lines: list, width: int) -> list:
    """Join the lines textwrap split (reconstructFile wrapped every line at width)."""
    out, prev = [], ""                            # prev: the last physical (wrapped) line
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if out and not (MARKER_RE.match(line) or HEADER_RE.match(line)
                        or MARKER_RE.match(out[-1]) or HEADER_RE.match(out[-1])):
            first = line.split()[0]
            if len(prev) >= width and " " not in prev:
                out[-1] += line                       # a long word textwrap broke
                prev = line
                continue
            if len(prev) + 1 + len(first) > width:
                out[-1] += " " + line
                prev = line
                continue
        out.append(line)
        prev = line
    return out


def split_pages(lines: list) -> tuple[list, bool, list]:
    """([(page, line), ...], has_markers, notes). Pages are as the transcript
    numbers them: [Page N] markers, which inside '--- Original pages a-b ---'
    headers count from a (unless they already start at a)."""
    groups, current = [], (None, [])
    for line in lines:
        m = HEADER_RE.match(line)
        if m:
            if current[1] or current[0]:
                groups.append(current)
            current = ((int(m.group(1)), int(m.group(2))), [])
        else:
            current[1].append(line)
    groups.append(current)

    out, notes, any_marker, last = [], [], False, 0
    for header, group in groups:
        first_page = header[0] if header else 1
        marks = [int(m.group(1)) for m in (MARKER_RE.match(l) for l in group) if m]
        absolute = (not header or (marks and marks[0] == header[0] and all(header[0] <= n <= header[1] for n in marks)))
        page = first_page
        for line in group:
            m = MARKER_RE.match(line)
            if m:
                any_marker = True
                n = int(m.group(1))
                page = n if absolute else first_page + n - 1
                if page < last:
                    notes.append(f"page markers go backwards ({last} then {page})")
                last = page
                rest = m.group(2).strip()
                if rest:
                    out.append((page, rest))
                continue
            out.append((page, line))
    return out, any_marker, notes


def final_page_map(removed):
    removed = sorted(set(removed or ()))
    return lambda p: p - sum(1 for r in removed if r < p)


def _trigrams(toks):
    return [tuple(toks[i:i + 3]) for i in range(len(toks) - 2)]


def _ocr_anchor(ocr_pages: list) -> dict:
    """{trigram: page} for word trigrams that appear once in the whole OCR."""
    seen, page_of = Counter(), {}
    for p, text in enumerate(ocr_pages, 1):
        for g in _trigrams(tokens(text)):
            seen[g] += 1
            page_of[g] = p
    return {g: p for g, p in page_of.items() if seen[g] == 1}


def place_lines(lines: list, ocr_pages: list) -> tuple[list, float]:
    """[(page, line), ...] for a transcript with no page markers: each line goes
    on the page whose OCR shares the most of its (unique) word trigrams; a line
    with none follows the line before. Also returns the share of lines placed."""
    anchors = _ocr_anchor(ocr_pages)
    out, last, placed = [], 1, 0
    for line in lines:
        votes = Counter(anchors[g] for g in _trigrams(tokens(line)) if g in anchors)
        if votes:
            last = votes.most_common(1)[0][0]
            placed += 1
        out.append((last, line))
    return out, (placed / len(lines) if lines else 0.0)


def page_match(t_text: str, o_text: str) -> float:
    t = set(tokens(t_text))
    return len(t & set(tokens(o_text))) / len(t) if t else 0.0


def transcript_pages(hidden_lines, width, ocr_pages, removed):
    """{page: text} in the PDF's own page numbers, the (page, line) list, and
    notes for the log."""
    page_count = len(ocr_pages)
    lines = unwrap(hidden_lines, width)
    placed, has_markers, notes = split_pages(lines)
    if not has_markers and page_count > 1:
        placed, share = place_lines([l for _, l in placed], ocr_pages)
        notes.append(f"no [Page N] markers; lines placed by matching the scanner OCR ({share:.0%} matched)")
        if share < LOW_MATCH:
            notes.append("most lines matched no OCR page; check this file's pages by hand")
        maps = {"as matched": lambda p: p}
    else:
        maps = {"as written": lambda p: p}
        if removed:
            maps["blank pages removed"] = final_page_map(removed)

    def score(fn):
        total = 0.0
        by_page = {}
        for p, l in placed:
            by_page.setdefault(fn(p), []).append(l)
        for p, ls in by_page.items():
            if 1 <= p <= page_count:
                text = "\n".join(ls)
                total += len(set(tokens(text))) * page_match(text, ocr_pages[p - 1])
        return total

    name = max(maps, key=lambda k: score(maps[k])) if len(maps) > 1 else next(iter(maps))
    fn = maps[name]
    if len(maps) > 1:
        notes.append(f"page numbers taken {name} (pages_removed {','.join(map(str, removed))})")
        if name == "blank pages removed":
            dropped = sorted({p for p, l in placed if p in set(removed) and l.strip()})
            if dropped:
                notes.append(f"transcript has text for removed page(s) {dropped}; it went on the next page")

    out, outside = [], set()
    for p, l in placed:
        q = fn(p)
        if q > page_count or q < 1:
            outside.add(p)
            q = min(max(q, 1), page_count)
        out.append((q, l))
    if outside:
        notes.append(f"transcript page(s) {sorted(outside)} are outside the PDF's {page_count} pages;"
                     " their text went on the nearest page")

    pages = {}
    for p, l in out:
        pages.setdefault(p, []).append(l)
    pages = {p: "\n".join(ls) for p, ls in pages.items()}
    low = [p for p, t in sorted(pages.items())
           if len(set(tokens(t))) >= 15 and len(set(tokens(ocr_pages[p - 1]))) >= 15
           and page_match(t, ocr_pages[p - 1]) < LOW_MATCH]
    if low:
        notes.append(f"transcript matches the scanner OCR poorly on page(s) {low}")
    return pages, out, notes


# ---------- chunks ----------

def clean_chunk_text(text: str) -> str:
    lines = []
    for line in (text or "").splitlines():
        m = MARKER_RE.match(line)
        if m:
            line = m.group(2)
        if HEADER_RE.match(line):
            continue
        line = INLINE_MARKER_RE.sub(" ", line)
        line = " ".join(line.split())
        if line:
            lines.append(line)
    return "\n".join(lines)


def rebuild_chunks(old: list, placed: list, pages: dict, ocr_pages: list, file_row) -> tuple[list, dict, list]:
    """(new chunk rows, counts, notes). old: the file's chunk rows by chunk_index.
    placed: the transcript as [(page, line), ...] in PDF pages."""
    notes = []
    # the transcript as one token sequence, with each token's page
    t_tok, t_page = [], []
    for p, line in placed:
        toks = tokens(INLINE_MARKER_RE.sub(" ", line))
        t_tok += toks
        t_page += [p] * len(toks)
    gram_pos = {}
    for i, g in enumerate(_trigrams(t_tok)):
        gram_pos.setdefault(g, []).append(i)
    ocr1 = set(_trigrams(tokens(ocr_pages[0]))) if ocr_pages else set()
    covered = [False] * len(t_tok)

    trans, ocr, ambiguous = [], [], 0
    for c in old:
        text = c["text"] or ""
        grams = _trigrams(tokens(INLINE_MARKER_RE.sub(" ", text)))
        if c["page_start"] not in (None, 1):
            ocr.append(c)
            continue
        if INLINE_MARKER_RE.search(text):
            trans.append(c)
            continue
        t_hits = sum(1 for g in grams if g in gram_pos and g not in ocr1)
        o_hits = sum(1 for g in grams if g in ocr1 and g not in gram_pos)
        if t_hits == o_hits:
            ambiguous += 1
            in_t = sum(1 for g in grams if g in gram_pos)
            in_o = sum(1 for g in grams if g in ocr1)
            (trans if in_t > in_o else ocr).append(c)
        else:
            (trans if t_hits > o_hits else ocr).append(c)
    if ambiguous:
        notes.append(f"{ambiguous} page-1 chunk(s) read the same in both layers; sorted by word overlap")

    # where each transcript chunk starts in the transcript: its first word
    # trigram that appears only once there (the 5% earliest left out as strays)
    starts = []
    for c in trans:
        grams = _trigrams(tokens(INLINE_MARKER_RE.sub(" ", c["text"] or "")))
        pos = sorted(gram_pos[g][0] for g in grams if g in gram_pos and len(gram_pos[g]) == 1)
        if not pos:
            pos = sorted(p for g in grams if g in gram_pos for p in gram_pos[g])
        starts.append((pos[len(pos) // 20] if pos else None, grams))
    # a chunk runs to its last matching word before the next chunk starts
    # (the chunker's chunks were contiguous, so they don't overlap)
    order = sorted(p for p, _ in starts if p is not None) + [len(t_tok)]
    new, last_page, unplaced = [], 1, 0
    for c, (lo, grams) in zip(trans, starts):
        if lo is not None and t_tok:
            next_lo = next(p for p in order if p > lo)
            hits = [p for g in grams if g in gram_pos for p in gram_pos[g] if lo <= p < next_lo]
            hi = min(max(hits) + 2, next_lo - 1, len(t_tok) - 1)
            for i in range(lo, hi + 1):
                covered[i] = True
            start, end = t_page[lo], t_page[hi]
            if end < start:
                start, end = end, start
        else:
            unplaced += 1
            start = end = last_page
        last_page = end
        text = clean_chunk_text(c["text"])
        if not text:
            continue
        new.append({**dict(c), "page_start": start, "page_end": end, "start_line": None, "end_line": None,
                    "text": text, "token_count": max(1, len(text) // 4), "_order": c["chunk_index"]})
    if unplaced:
        notes.append(f"{unplaced} transcript chunk(s) could not be placed by their words; given the page before")

    # how much of each transcript page the transcript chunks cover
    total, done = Counter(t_page), Counter(p for p, c in zip(t_page, covered) if c)
    has_text = {p for p, t in pages.items() if len(t.strip()) >= MIN_PAGE_TEXT}
    t_covered = {p for p in has_text if total[p] and done[p] / total[p] >= COVERED_SHARE}

    kept_ocr = 0
    kept_pages = set()
    for c in ocr:
        s, e = c["page_start"], c["page_end"] or c["page_start"]
        if s is None:
            new.append({**dict(c), "_order": c["chunk_index"]})
            kept_ocr += 1
            continue
        span = set(range(s, e + 1))
        if span - has_text:                         # pages the transcript has nothing for
            new.append({**dict(c), "_order": c["chunk_index"]})
            kept_ocr += 1
            kept_pages |= span - has_text
    if kept_pages:
        notes.append(f"kept scanner-OCR chunks for page(s) {sorted(kept_pages)} (no transcript text there)")

    made = 0
    stamp = now()
    for p in sorted(has_text - t_covered):
        parts, cur = [], []
        for line in pages[p].splitlines():
            if cur and sum(len(l) + 1 for l in cur) + len(line) > PAGE_CHUNK_MAX_CHARS:
                parts.append(cur)
                cur = []
            cur.append(line)
        if cur:
            parts.append(cur)
        for k, part in enumerate(parts):
            text = clean_chunk_text("\n".join(part))
            if not text:
                continue
            made += 1
            new.append({"chunk_uuid": str(uuid.uuid4()), "page_start": p, "page_end": p,
                        "start_line": None, "end_line": None, "text": text,
                        "token_count": max(1, len(text) // 4),
                        "section_title": f"Page {p}" + (f" (part {k + 1})" if len(parts) > 1 else ""),
                        "summary": "", "keywords": "[]", "chunk_type": "text",
                        "doc_title": file_row["doc_title"] or "", "doc_keywords": file_row["doc_keywords"] or "",
                        "source": PAGE_CHUNK_SOURCE, "model": "", "chunker_version": 1,
                        "created_at": stamp, "embedding": None, "_order": 10 ** 9})
    if made and trans:
        notes.append(f"made {made} chunk(s) straight from the transcript for page(s) "
                     f"{sorted(has_text - t_covered)} that no transcript chunk covered")
    elif made:
        notes.append("no transcript chunks found; every transcript page became its own chunk")

    new.sort(key=lambda c: (c["page_start"] if c["page_start"] is not None else 10 ** 9,
                            c["page_end"] if c["page_end"] is not None else 10 ** 9, c["_order"]))
    for i, c in enumerate(new):
        c["chunk_index"] = i
    counts = {"chunks_before": len(old), "transcript_chunks": len(trans), "ocr_chunks": len(ocr),
              "ocr_kept": kept_ocr, "page_chunks": made, "chunks_after": len(new)}
    return new, counts, notes


CHUNK_COLUMNS = ("chunk_uuid", "file_id", "chunk_index", "page_start", "page_end", "start_line", "end_line",
                 "text", "token_count", "section_title", "summary", "keywords", "chunk_type", "doc_title",
                 "doc_keywords", "source", "model", "chunker_version", "created_at", "embedding")


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------- logging ----------

class Log:
    FIELDS = ["run", "mode", "kind", "file_id", "uuid", "path", "stage", "reason"]
    REPORT = ["file_id", "uuid", "path", "result", "hidden_chars", "pages", "transcript_pages",
              "chunks_before", "transcript_chunks", "ocr_chunks", "ocr_kept", "page_chunks", "chunks_after",
              "size_before", "size_after", "copies", "notes"]

    def __init__(self, out_dir: Path, run: str, apply: bool):
        self.run, self.mode = run, ("apply" if apply else "dryrun")
        suffix = "" if apply else "_dryrun"
        out_dir.mkdir(parents=True, exist_ok=True)
        self.issues_path = out_dir / f"issues_{run}{suffix}.csv"
        self.report_path = out_dir / f"report_{run}{suffix}.csv"
        self.counts = Counter()
        for path, fields in ((self.issues_path, self.FIELDS), (self.report_path, self.REPORT)):
            with path.open("w", newline="", encoding="utf-8-sig") as f:
                csv.writer(f).writerow(fields)

    def issue(self, kind, row, path, stage, reason):
        self.counts[kind] += 1
        with self.issues_path.open("a", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerow([self.run, self.mode, kind, row["file_id"] if row else "",
                                    row["uuid"] if row else "", str(path or ""), stage, reason])

    def report(self, values: dict):
        with self.report_path.open("a", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerow([values.get(k, "") for k in self.REPORT])


# ---------- one file ----------

def copies_of(conn, row, path: Path, ip, old_sha: str) -> list:
    """[(row, path)] of other rows with this file's sha256 whose file on disk has the same bytes."""
    if not old_sha:
        return []
    out = []
    for r in conn.execute(FILE_QUERY + " WHERE f.sha256 = ? AND f.file_id != ?",
                          (MAIN_ROOT_NAME, old_sha, row["file_id"])):
        if r["root_relpath"] is None:
            continue
        p = full_path(ip, r["root_relpath"], r["relpath"])
        try:
            if p.resolve() != path.resolve() and p.is_file() and sha256(p.read_bytes()) == old_sha:
                out.append((r, p))
        except OSError:
            continue
    return out


def write_in_place(path: Path, data: bytes, run: str) -> Path:
    """Write data to path.<run>.tmp next to path; returns the temp path."""
    tmp = path.with_name(f"{path.name}.{run}.tmp")
    with tmp.open("wb") as f:
        f.write(data)
    return tmp


def to_quarantine(path: Path, run: str) -> None:
    try:
        if path.exists():
            QUARANTINE.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), str(QUARANTINE / f"{path.name}.{run}"))
    except OSError as e:
        print(f"    could not move {path} to quarantine: {e}")


def process(conn, row, ip, args, log: Log, out_dir: Path) -> bool:
    """Clean one file (or work out what would change). False when --find
    skipped it as not being one of these files."""
    import pymupdf

    if row["root_relpath"] is None:
        raise Failed("find", f"no root_folders row for root {row['root_folder']!r}")
    path = full_path(ip, row["root_relpath"], row["relpath"])
    rep = {"file_id": row["file_id"], "uuid": row["uuid"], "path": str(path)}
    edges = []

    if not row["relpath"].lower().endswith(".pdf"):
        raise Failed("find", "not a PDF")
    if not row["tracked"] and not args.include_untracked:
        raise Failed("find", "untracked (tracked = 0); --include-untracked to do it anyway")
    if row["chunk_status"] == "queued":
        raise Failed("find", "its chunking is queued at the Batch API; run it again once that's done")
    if not path.is_file():
        raise Failed("find", "file not found on disk")

    data = path.read_bytes()
    old_sha = sha256(data)
    if row["sha256"] and row["sha256"] != old_sha:
        edges.append(("read", "the file's sha256 isn't the one in docs.db (changed since it was scanned?)"))
    try:
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            counts = hidden_counts(doc)
    except Exception as e:
        raise Failed("read", f"pymupdf could not open it: {e}")
    hidden = counts[0][0] if counts else 0
    rep["hidden_chars"] = hidden
    if any(h for h, _ in counts[1:]):
        pages_with = [i for i, (h, _) in enumerate(counts, 1) if h and i > 1]
        edges.append(("read", f"hidden Helvetica also on page(s) {pages_with}; only page 1 is cleaned"))

    saved = out_dir / "transcripts" / f"{row['uuid']}.json"
    if hidden >= MIN_HIDDEN_CHARS:
        new_data, lines, width = clean_pdf(data)
        from_saved = False
    elif saved.is_file():
        info = json.loads(saved.read_text(encoding="utf-8"))
        if info.get("db_done"):
            if args.find:
                return False
            raise Skipped("find", "already cleaned (PDF and chunks)")
        current = {r["chunk_uuid"] for r in conn.execute("SELECT chunk_uuid FROM chunks WHERE file_id = ?",
                                                          (row["file_id"],))}
        if current != set(info.get("old_chunks") or []):
            raise Skipped("find", "PDF already cleaned and its chunks changed since; chunks left as they are")
        new_data, lines, width = data, info["lines"], info["width"]
        from_saved = True
        edges.append(("read", "PDF was already cleaned; chunks rebuilt from the saved transcript"))
    else:
        if args.find:
            return False                            # not one of these files
        raise Skipped("find", f"no hidden transcript: {hidden} hidden Helvetica character(s) on page 1"
                              " and no saved transcript")

    with pymupdf.open(stream=new_data, filetype="pdf") as doc:
        ocr_pages = ocr_texts(doc)
    removed = [int(x) for x in re.findall(r"\d+", row["pages_removed"] or "")]
    pages, placed, notes = transcript_pages(lines, width, ocr_pages, removed)
    edges += [("pages", n) for n in notes]
    if not pages:
        raise Failed("pages", "the hidden text had no words in it")

    old = conn.execute("SELECT * FROM chunks WHERE file_id = ? ORDER BY chunk_index", (row["file_id"],)).fetchall()
    if not old:
        edges.append(("chunks", "file had no chunks; made them from the transcript"))
    new, counts_, notes = rebuild_chunks(old, placed, pages, ocr_pages, row)
    edges += [("chunks", n) for n in notes]
    if not new:
        raise Failed("chunks", "no chunks left after the rebuild")

    copies = copies_of(conn, row, path, ip, old_sha) if not from_saved else []
    if copies and not args.with_copies:
        edges.append(("copies", f"{len(copies)} other row(s) point at identical copies that still have the hidden"
                                f" text (file_ids {[r['file_id'] for r, _ in copies]}); --with-copies cleans them"))
    rep.update(counts_, pages=len(ocr_pages), transcript_pages=len(pages), size_before=len(data),
               size_after=len(new_data), copies=len(copies))

    if args.apply:
        out_dir.joinpath("transcripts").mkdir(parents=True, exist_ok=True)
        if not from_saved:
            saved.write_text(json.dumps({"file_id": row["file_id"], "uuid": row["uuid"], "path": str(path),
                                         "width": width, "lines": lines, "saved_at": now(),
                                         "old_chunks": [c["chunk_uuid"] for c in old]}, ensure_ascii=False),
                             encoding="utf-8")
        new_sha = sha256(new_data)
        targets = [(row, path)] + (copies if args.with_copies else [])
        temps, replaced = [], []
        try:
            if not from_saved:
                for _, p in targets:
                    temps.append((write_in_place(p, new_data, log.run), p))
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("DELETE FROM chunks WHERE file_id = ?", (row["file_id"],))
                conn.executemany(
                    f"INSERT INTO chunks ({', '.join(CHUNK_COLUMNS)}) VALUES ({', '.join('?' * len(CHUNK_COLUMNS))})",
                    [tuple(row["file_id"] if k == "file_id" else c.get(k) for k in CHUNK_COLUMNS) for c in new])
                conn.execute("UPDATE files SET chunked = 1, chunk_status = 'done', chunk_error = '',"
                             " chunked_at = ?, chunk_count = ?, original_footprint = COALESCE(original_footprint, sha256),"
                             " sha256 = ? WHERE file_id = ?",
                             (now(), len(new), new_sha, row["file_id"]))
                for r, _ in targets[1:]:
                    conn.execute("UPDATE files SET original_footprint = COALESCE(original_footprint, sha256),"
                                 " sha256 = ? WHERE file_id = ?", (new_sha, r["file_id"]))
                while temps:
                    tmp, p = temps[0]
                    os.replace(tmp, p)
                    replaced.append(p)
                    temps.pop(0)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        except Exception as e:
            for tmp, _ in temps:
                to_quarantine(tmp, log.run)
            if replaced:
                # the PDF(s) were replaced but docs.db wasn't updated
                raise Failed("write", f"PDF cleaned but docs.db not updated ({e}); run it again to finish"
                                      f" from {saved.name}")
            raise Failed("write", f"{type(e).__name__}: {e}")
        info = json.loads(saved.read_text(encoding="utf-8"))
        info.update(db_done=True, done_at=now())
        saved.write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
        rep["result"] = "cleaned" + (f" (+{len(copies)} copies)" if args.with_copies and copies else "")
    else:
        rep["result"] = "would clean"

    for stage, reason in edges:
        log.issue("edge", row, path, stage, reason)
    rep["notes"] = " | ".join(r for _, r in edges)
    log.report(rep)
    print(f"  {rep['result']}: {counts_['chunks_before']} chunks -> {counts_['chunks_after']}"
          f" ({counts_['transcript_chunks']} transcript, {counts_['ocr_kept']}/{counts_['ocr_chunks']} OCR kept,"
          f" {counts_['page_chunks']} page), {len(pages)} transcript pages of {len(ocr_pages)}"
          + (f"; {len(edges)} note(s)" if edges else ""))
    return True


# ---------- main ----------

def main(argv=None):
    db_default, ip_default = defaults()
    ap = argparse.ArgumentParser(description="Remove the hidden Claude transcript from old scans and rebuild their chunks.")
    ap.add_argument("--csv", help="CSV / list of the files to clean (uuid, id, file_id, relpath or path column)")
    ap.add_argument("--ids", help="comma-separated uuids, file_ids or relpaths")
    ap.add_argument("--find", action="store_true", help="check every scanned PDF instead of a list (slow)")
    ap.add_argument("--limit", type=int, help="do at most this many files")
    ap.add_argument("--apply", action="store_true", help="write the PDFs and docs.db (default: dry run)")
    ap.add_argument("--with-copies", action="store_true", help="also clean identical copies (same sha256)")
    ap.add_argument("--include-untracked", action="store_true", help="also do files with tracked = 0")
    ap.add_argument("--db", default=str(db_default), help=f"docs.db (default {db_default})")
    ap.add_argument("--ip", default=ip_default, help="the file server's ip (default NETWORK_IP from .env)")
    ap.add_argument("--out", default=str(OUT_DIR), help=f"where the reports go (default {OUT_DIR})")
    args = ap.parse_args(argv)

    if not (args.csv or args.ids or args.find):
        ap.error("give --csv, --ids or --find")
    try:
        import pymupdf, pypdf  # noqa: F401
    except ImportError as e:
        raise SystemExit(f"{e.name} is missing: run this with the Peaker-Server venv's python")
    if not Path(args.db).is_file():
        raise SystemExit(f"docs.db not found at {args.db}")

    conn = connect(args.db)
    check_db(conn)
    if args.find:
        rows, missing = all_scanned_pdfs(conn), []
    else:
        targets = []
        if args.csv:
            targets += read_targets(args.csv)
        if args.ids:
            targets += [t for t in (_classify(v) for v in args.ids.split(",")) if t]
        rows, missing = resolve(conn, targets)
    if args.limit and not args.find:
        rows = rows[:args.limit]

    run = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = Path(args.out)
    log = Log(out_dir, run, args.apply)
    for value in missing:
        log.issue("failed", None, value, "find", "no row in docs.db matches this")
    print(f"{'APPLY' if args.apply else 'DRY RUN (nothing is written; --apply to write)'}: "
          f"{len(rows)} file(s), docs.db {args.db}" + (f", {len(missing)} not found in docs.db" if missing else ""))

    done = tried = skipped = 0
    for n, row in enumerate(rows, 1):
        if args.find and args.limit and tried >= args.limit:
            break
        print(f"[{n}/{len(rows)}] {row['file_id']} {row['relpath']}")
        try:
            if process(conn, row, args.ip, args, log, out_dir):
                done += 1
                tried += 1
            continue
        except Skipped as e:
            path = shown_path(args.ip, row)
            log.issue("skipped", row, path, e.stage, e.reason)
            log.report({"file_id": row["file_id"], "uuid": row["uuid"], "path": str(path), "result": "skipped",
                        "notes": e.reason})
            print(f"  skipped: {e.reason}")
            skipped += 1
        except Failed as e:
            path = shown_path(args.ip, row)
            log.issue("failed", row, path, e.stage, e.reason)
            log.report({"file_id": row["file_id"], "uuid": row["uuid"], "path": str(path), "result": "failed",
                        "notes": f"{e.stage}: {e.reason}"})
            print(f"  FAILED ({e.stage}): {e.reason}")
        except Exception as e:
            path = shown_path(args.ip, row)
            log.issue("failed", row, path, "unexpected", f"{type(e).__name__}: {e}")
            log.report({"file_id": row["file_id"], "uuid": row["uuid"], "path": str(path), "result": "failed",
                        "notes": f"{type(e).__name__}: {e}"})
            print(f"  FAILED: {type(e).__name__}: {e}")
        tried += 1
    conn.close()
    print(f"\n{done} {'cleaned' if args.apply else 'would be cleaned'}, {skipped} skipped, {log.counts['failed']} failed, {log.counts['edge']} edge case(s) to look at.")
    print(f"Report: {log.report_path}\nIssues: {log.issues_path}")


if __name__ == "__main__":
    main()
