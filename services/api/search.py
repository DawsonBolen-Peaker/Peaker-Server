"""Full-text search over the search chunks (chunks_fts in docs.db).

    python db/search.py "fuel injector 16-645E3"
    python db/search.py "catalytic converter" --type drawing --limit 5

search() ranks with bm25, weighting section titles and keywords above body
text, and returns the file, pages and a highlighted snippet for each hit.
A starting point for the search work; the UI doesn't use it yet.
"""
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
import os
from dotenv import load_dotenv
import json, re

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))     # repo top folder

load_dotenv(Path(__file__).resolve().parents[2] / ".env", override=True)     # .env in the repo's top folder

def _db_path() -> Path:
    """docs.db in the server's docs_db folder (system.paths.DB_PATH)."""
    from system.paths import DB_PATH
    return DB_PATH

WEIGHTS = (1.0, 4.0, 2.0, 3.0, 2.0, 1.0)

def fts_query(text: str, any_word: bool = False) -> str:
    """User text -> an FTS5 query: each word quoted (so - . / in part numbers
    can't break the syntax) and prefix matched, all required unless any_word."""
    words = re.findall(r'[^\s"]+', text or "")
    return (" OR " if any_word else " ").join(f'"{w}"*' for w in words)

# files.folder_id is docs.db's own number, but the client only knows a folder's SharePoint id,
# so either one finds the folder here. Then its subfolders, at any depth.
IN_FOLDER = """f.folder_id IN (
            WITH RECURSIVE tree(id) AS (
                SELECT folder_id FROM folders WHERE sharepoint_id = ? OR folder_id = ?
                UNION
                SELECT d.folder_id FROM folders d JOIN tree ON d.parent_id = tree.id
            )
            SELECT id FROM tree)"""

def is_library_folder(folder_id) -> bool:
    """The SharePoint folder every root is uploaded into. It has no folders row, and everything is in it."""
    return str(folder_id) == os.environ.get("SHAREPOINT_PARENT_ID", "").strip()

def search(text: str, limit: int = 20, chunk_type: str | None = None, any_word: bool = False,
           document_id: str | None = None, folder_id: str | int | None = None) -> list[dict]:
    """Best chunks for text. Falls back to matching any word when every word finds nothing.
    document_id: only chunks from that file (the file_id in each result, files.uuid).
    folder_id: only files in that folder or its subfolders (SharePoint id or folders.folder_id).
    A folder that isn't in docs.db finds nothing."""
    query = fts_query(text, any_word)
    if not query:
        return []
    where, params = ["chunks_fts MATCH ?"], [query]
    if chunk_type:
        where.append("c.chunk_type = ?")
        params.append(chunk_type)
    if document_id:
        where.append("f.uuid = ?")
        params.append(document_id)
    if folder_id and not is_library_folder(folder_id):
        where.append(IN_FOLDER)
        params += [str(folder_id), folder_id]

    sql = f"""
        SELECT f.uuid AS file_id, f.root_folder, f.relpath, f.current_name AS file, f.doc_type, f.sharepoint_id,
               c.chunk_uuid, c.chunk_index, c.page_start, c.page_end, c.section_title, c.summary,
               c.keywords, c.chunk_type,
               snippet(chunks_fts, 0, '<c0>', '</c0>', ' ... ', 24) AS snippet,
               bm25(chunks_fts, {', '.join(map(str, WEIGHTS))}) AS score
        FROM chunks_fts
        JOIN chunks c ON c.id = chunks_fts.rowid
        JOIN files f ON f.file_id = c.file_id
        WHERE {' AND '.join(where)}
        ORDER BY score LIMIT ?"""
    with closing(sqlite3.connect(_db_path())) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(sql, params + [limit])]
    if not rows and not any_word and len(query.split()) > 1:
        return search(text, limit, chunk_type, any_word=True, document_id=document_id, folder_id=folder_id)
    for r in rows:
        r["keywords"] = json.loads(r["keywords"] or "[]")
    return rows


def lookup_by_title(title: str):
    with closing(sqlite3.connect(_db_path())) as conn:
        conn.execute()

#this is the search for the ai, instead of returning a small snippet, it returns the full chunks, allowing for better responses
def search_full(text: str, limit: int = 20, chunk_type: str | None = None, any_word: bool = False, document_id: str | None = None):
    query = fts_query(text, any_word)
    if not query:
        return []
    
    where, params = ["chunks_fts MATCH ?"], [query]
    if chunk_type:
        where.append("c.chunk_type = ?")
        params.append(chunk_type)
    if document_id:
        where.append("f.uuid = ?")
        params.append(document_id)

    sql = f"""
        SELECT f.uuid AS file_id, f.root_folder, f.relpath, f.current_name AS file, f.doc_type, f.sharepoint_id,
               c.chunk_uuid, c.chunk_index, c.page_start, c.page_end, c.section_title, c.summary,
               c.keywords, c.chunk_type, c.text,
               snippet(chunks_fts, 0, '<c0>', '</c0>', ' ... ', 24) AS snippet,
               bm25(chunks_fts, {', '.join(map(str, WEIGHTS))}) AS score
        FROM chunks_fts
        JOIN chunks c ON c.id = chunks_fts.rowid
        JOIN files f ON f.file_id = c.file_id
        WHERE {' AND '.join(where)}
        ORDER BY score LIMIT ?"""
    
    with closing(sqlite3.connect(_db_path())) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(sql, params + [limit])]
    if not rows and not any_word and len(query.split()) > 1:
        return search_full(text, limit, chunk_type, any_word=True, document_id=document_id)
    for r in rows:
        r["keywords"] = json.loads(r["keywords"] or "[]")

    # scores = list(map(lambda c: c["score"], rows))
    #remember it is reverse. Like golf the lowest score actually wins
    if not rows:
        return []
    best = rows[0]["score"] or -1e-9  # avoid dividing by zero
    good_hits = list(filter(lambda h: h["score"] / best > 0.6, rows))
    return good_hits


  


def claude_search_custom(q: str):
    bad_words = ["DELETE, UPDATE, ALTER"]
    for w in bad_words:
        if w in q:
            return "bad request"

    #actually idk how the hell to do this, because How could i really dynamically pass in a variable here? I suppose it won't likely be querying by id, but idk, I should likely have input for file_id folder_id etc...

    



if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("query")
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--type", help="only this chunk_type")
    a = ap.parse_args()
    for r in search(a.query, a.limit, a.type):
        pages = f"p{r['page_start']}" + (f"-{r['page_end']}" if r["page_end"] != r["page_start"] else "")
        print(f"{r['score']:.2f}  {r['root_folder']}/{r['relpath']}  {pages}  [{r['chunk_type']}] {r['section_title']}")
        print(f"       {r['snippet']}\n")
