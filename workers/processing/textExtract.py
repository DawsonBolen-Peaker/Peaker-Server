"""Text out of files that aren't PDFs or images (Word, Excel, PowerPoint, plain
text), as "pages" in the same shape ocr.read_file gives for a PDF, so they go
to Claude the same way: numbered lines for the search chunks, no page images.

  .docx  paragraphs and tables, split into pages of about PAGE_CHARS
  .xlsx  one page per sheet (rows as tab-separated lines)
  .pptx  one page per slide
  .txt .csv .md .json .xml .html  plain text, split into pages of about PAGE_CHARS
  .doc .xls .ppt  (old binary formats) no text is read: Claude describes the
         file from its name and folder instead

Only the standard library is used (the new Office formats are zip files of XML).
A file with little or no text still gets one empty page, so Claude is asked
about it and can say what the file is.
"""
import html, re, zipfile
from pathlib import Path

PAGE_CHARS = 6000          # a "page" of a text file, about one printed page or two
MAX_CHARS = 400_000        # more than this is cut off (huge spreadsheets); Claude is told
TEXT_EXTRACT_TYPES = {".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt",
                      ".txt", ".csv", ".md", ".json", ".xml", ".html"}
PLAIN_TYPES = {".txt", ".csv", ".md", ".json", ".xml", ".html"}

_TAG = re.compile(r"<[^>]+>")


def _xml_text(xml: str) -> str:
    return html.unescape(_TAG.sub("", xml))


def _split(text: str) -> list[str]:
    """Text in pages of about PAGE_CHARS, split between lines."""
    pages, current, size = [], [], 0
    for line in text.splitlines():
        if current and size + len(line) > PAGE_CHARS:
            pages.append("\n".join(current))
            current, size = [], 0
        current.append(line)
        size += len(line) + 1
    if current:
        pages.append("\n".join(current))
    return pages


def _docx(path: Path) -> list[str]:
    with zipfile.ZipFile(path) as z:
        xml = z.read("word/document.xml").decode("utf-8", "ignore")
    xml = re.sub(r"<w:tab/>", "\t", xml)
    xml = re.sub(r"</w:p>\s*</w:tc>", "</w:tc>", xml)       # a cell's last paragraph ends with the cell
    xml = re.sub(r"</w:tc>", "\t", xml)                    # table cells side by side
    xml = re.sub(r"</w:p>|<w:br/>|</w:tr>", "\n", xml)
    text = re.sub(r"\t+\n", "\n", _xml_text(xml))
    return _split(text)


def _pptx(path: Path) -> list[str]:
    with zipfile.ZipFile(path) as z:
        names = [n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)]
        names.sort(key=lambda n: int(re.search(r"(\d+)\.xml$", n).group(1)))
        pages = []
        for n in names:
            xml = z.read(n).decode("utf-8", "ignore")
            xml = re.sub(r"</a:p>", "\n", xml)
            pages.append(_xml_text(xml).strip())
    return pages


def _xlsx(path: Path) -> list[str]:
    with zipfile.ZipFile(path) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            xml = z.read("xl/sharedStrings.xml").decode("utf-8", "ignore")
            shared = [_xml_text(si) for si in re.findall(r"<si>(.*?)</si>", xml, re.S)]
        names = [n for n in z.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)]
        names.sort(key=lambda n: int(re.search(r"(\d+)\.xml$", n).group(1)))
        pages = []
        for n in names:
            xml = z.read(n).decode("utf-8", "ignore")
            lines = []
            for row in re.findall(r"<row[^>]*>(.*?)</row>", xml, re.S):
                cells = []
                for attrs, body in re.findall(r"<c([^>]*)>(.*?)</c>", row, re.S):
                    v = re.search(r"<v>(.*?)</v>", body, re.S)
                    t = re.search(r"<t[^>]*>(.*?)</t>", body, re.S)       # inline strings
                    if 't="s"' in attrs and v:
                        try:
                            cells.append(shared[int(v.group(1))])
                        except (ValueError, IndexError):
                            pass
                    elif t:
                        cells.append(html.unescape(t.group(1)))
                    elif v:
                        cells.append(html.unescape(v.group(1)))
                if any(c.strip() for c in cells):
                    lines.append("\t".join(cells))
            pages.append("\n".join(lines))
    return pages


def extract_text_pages(path) -> list[str]:
    """The text of each "page" of a non-PDF file ([] when none can be read)."""
    path = Path(path)
    ext = path.suffix.lower()
    try:
        if ext == ".docx":
            pages = _docx(path)
        elif ext == ".pptx":
            pages = _pptx(path)
        elif ext == ".xlsx":
            pages = _xlsx(path)
        elif ext in PLAIN_TYPES:
            text = path.read_text(encoding="utf-8", errors="ignore")
            if ext in (".html", ".xml"):
                text = _xml_text(re.sub(r"<(br|/p|/div|/tr|/li|/h\d)[^>]*>", "\n", text, flags=re.I))
            pages = _split(text)
        else:
            pages = []                                  # .doc .xls .ppt: no reader
    except Exception as e:
        print(f"  could not read the text of {path.name}: {e}")
        pages = []
    out, total = [], 0
    for p in pages:
        if total >= MAX_CHARS:
            out.append(f"(the rest of this file, after {MAX_CHARS:,} characters, was not sent)")
            break
        p = p[:MAX_CHARS - total]
        total += len(p)
        out.append(p)
    return out


def read_text_file(path) -> list[dict]:
    """Pages for ocr.read_file: {"page", "text", "score", "source", "ink", "send_image"}.
    Text pages score 100 and are never sent as images. A file with no text
    gets one empty page (ink 1, so it doesn't look blank), and Claude is asked
    to say what the file is."""
    from workers.processing.ocr import clean_text
    texts = [clean_text_keep_lines(t, clean_text) for t in extract_text_pages(path)]
    texts = [t for t in texts if t.strip()] or [""]
    return [{"page": i, "text": t, "score": 100.0 if t else 0.0, "source": "text",
             "ink": 1.0, "send_image": False} for i, t in enumerate(texts, 1)]


def clean_text_keep_lines(text: str, clean_text) -> str:
    return "\n".join(c for c in (clean_text(line.replace("\t", " | ")) for line in text.splitlines()) if c)


def page_count(path) -> int:
    return len(read_text_file(path))
