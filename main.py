import bz2
import re
import sqlite3
import xml.etree.ElementTree as ET
from pathlib import Path
import urllib.request
import sys
import urllib.parse
import os

# --- CONFIGURATION ---
WIKI_DUMP_URL = "https://dumps.wikimedia.org/simplewiki/latest/simplewiki-latest-pages-articles-multistream.xml.bz2"
WIKI_DUMP_PATH = "simplewiki-latest-pages-articles-multistream.xml.bz2"
OUTPUT_DB_PATH = "ykipedia.db"
BATCH_SIZE = 1000

# --- REGEX PATTERNS FOR WIKITEXT PARSING ---
RE_CATEGORY = re.compile(r"\[\[Category:(.*?)\]\]", re.IGNORECASE)
RE_IMAGE = re.compile(r"\[\[(?:File|Image):([^|\]]+\.(?:jpg|jpeg|png|gif))", re.IGNORECASE)
RE_LINK_PIPED = re.compile(r"\[\[[^\]]+\|([^\]]+)\]\]") 
RE_LINK_DIRECT = re.compile(r"\[\[([^\]]+)\]\]")

def download_progress_hook(count, block_size, total_size):
    if total_size == -1: return
    percent = int(count * block_size * 100 / total_size)
    sys.stdout.write(f"\r[*] Downloading Wikimedia dump... {percent}%")
    sys.stdout.flush()

def ensure_dump_exists():
    if not Path(WIKI_DUMP_PATH).exists():
        print(f"[*] Raw dump not found locally. Fetching latest version from Wikimedia...")
        try:
            urllib.request.urlretrieve(WIKI_DUMP_URL, WIKI_DUMP_PATH, reporthook=download_progress_hook)
            print("\n[+] Download complete!")
        except Exception as e:
            print(f"\n[!] Error downloading the file: {e}")
            sys.exit(1)
    else:
        file_size_mb = os.path.getsize(WIKI_DUMP_PATH) / (1024 * 1024)
        print(f"[*] Local dump file found ({file_size_mb:.2f} MB). Skipping download.")

def get_node_text(element, tag_name):
    """Recursively drills through the XML tree to find a tag, ignoring namespaces."""
    if element.tag.split('}')[-1] == tag_name:
        return element.text or ""
    for child in element:
        result = get_node_text(child, tag_name)
        if result is not None:
            return result
    return None

def clean_paragraph(text: str) -> str:
    """Safely cleans wiki markup from just the extracted summary paragraph."""
    if not text: return ""
    text = re.sub(r'<ref[^>]*>.*?</ref>', '', text, flags=re.DOTALL)
    text = re.sub(r'<ref[^>]*/>', '', text)
    text = re.sub(r'', '', text, flags=re.DOTALL)
    text = re.sub(r'\{\{[^{}]*\}\}', '', text) 
    text = re.sub(r'\{\{[^{}]*\}\}', '', text)
    text = RE_LINK_PIPED.sub(r'\1', text)
    text = RE_LINK_DIRECT.sub(r'\1', text)
    text = re.sub(r"'''?", "", text)
    return text.strip()

def clean_category_name(name: str) -> str:
    name = name.split("|")[0]
    return name.replace("_", " ").strip()

def generate_image_uri(filename: str) -> str:
    """Converts a raw Wikipedia file name into a direct CDN image URL."""
    clean_name = filename.replace(" ", "_")
    encoded_name = urllib.parse.quote(clean_name)
    return f"https://commons.wikimedia.org/wiki/Special:FilePath/{encoded_name}?width=600"

def init_database(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    cursor.execute("PRAGMA journal_mode = WAL;")
    cursor.execute("PRAGMA synchronous = OFF;")
    cursor.execute("PRAGMA cache_size = -64000;")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS articles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT UNIQUE,
            summary TEXT,
            image_url TEXT,
            article_url TEXT,
            base_score INTEGER DEFAULT 0
        );
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE,
            base_modifier INTEGER DEFAULT 0
        );
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS article_categories (
            article_id INTEGER,
            category_id INTEGER,
            PRIMARY KEY (article_id, category_id),
            FOREIGN KEY (article_id) REFERENCES articles (id) ON DELETE CASCADE,
            FOREIGN KEY (category_id) REFERENCES categories (id) ON DELETE CASCADE
        );
    """)

    conn.commit()
    return conn

def process_wiki_dump():
    print(f"[*] Initializing database storage at {OUTPUT_DB_PATH}...")
    conn = init_database(OUTPUT_DB_PATH)
    cursor = conn.cursor()

    print("[*] Beginning XML stream extraction...")

    category_cache = {} 
    article_counter = 0

    with bz2.BZ2File(WIKI_DUMP_PATH, "rb") as xml_file:
        context = ET.iterparse(xml_file, events=("end",))

        for event, elem in context:
            clean_tag = elem.tag.split('}')[-1]

            if clean_tag == "page":
                ns = get_node_text(elem, "ns")
                
                if ns == "0":
                    title = get_node_text(elem, "title")
                    wikitext = get_node_text(elem, "text")

                    if title and wikitext:
                        if not wikitext.strip().lower().startswith("#redirect"):
                            title = title.strip()
                            
                            categories = RE_CATEGORY.findall(wikitext)
                            pagelinks = RE_LINK_DIRECT.findall(wikitext) + [m for m in RE_LINK_PIPED.findall(wikitext)]
                            images = RE_IMAGE.findall(wikitext)

                            all_associated_terms = list(
                                set([clean_category_name(c) for c in categories] + 
                                    [clean_category_name(l) for l in pagelinks])
                            )

                            paragraphs = [
                                p.strip() for p in wikitext.split("\n")
                                if p.strip() and not p.strip().startswith(("{", "|", "[", "==", "<"))
                            ]
                            
                            raw_summary = paragraphs[0] if paragraphs else ""
                            summary = clean_paragraph(raw_summary)[:400]
                            
                            if len(summary) < 10:
                                summary = "Tap to read full article..."

                            image_url = generate_image_uri(images[0]) if images else None
                            encoded_title = urllib.parse.quote(title.replace(" ", "_"))
                            article_url = f"https://simple.wikipedia.org/wiki/{encoded_title}"
                            
                            base_score = 5 if image_url else 0

                            try:
                                cursor.execute("""
                                    INSERT INTO articles (title, summary, image_url, article_url, base_score)
                                    VALUES (?, ?, ?, ?, ?)
                                """, (title, summary, image_url, article_url, base_score))
                                article_id = cursor.lastrowid

                                for cat_name in all_associated_terms:
                                    if not cat_name:
                                        continue

                                    if cat_name not in category_cache:
                                        base_modifier = -1000 if "name" in cat_name.lower() else 0

                                        cursor.execute("""
                                            INSERT OR IGNORE INTO categories (name, base_modifier)
                                            VALUES (?, ?)
                                        """, (cat_name, base_modifier))

                                        cursor.execute("SELECT id FROM categories WHERE name = ?", (cat_name,))
                                        row = cursor.fetchone()
                                        if row:
                                            category_cache[cat_name] = row[0]

                                    cat_id = category_cache.get(cat_name)

                                    if cat_id:
                                        cursor.execute("""
                                            INSERT OR IGNORE INTO article_categories (article_id, category_id)
                                            VALUES (?, ?)
                                        """, (article_id, cat_id))

                                article_counter += 1

                                if article_counter % BATCH_SIZE == 0:
                                    conn.commit()
                                    print(f"[*] Successfully cataloged {article_counter} articles...", end="\r")

                            except sqlite3.Error:
                                pass

                # THE REAL FIX: Only clear the node memory AFTER the full page has been evaluated
                elem.clear()

    conn.commit()
    print(f"\n[+] Processing complete! Total valid articles stored: {article_counter}")

    print("[*] Running indexing and final defragmentation configurations...")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_art_cat_art ON article_categories(article_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_art_cat_cat ON article_categories(category_id);")
    cursor.execute("VACUUM;")
    conn.close()
    print("[+] Database compression cycle finished safely.")

if __name__ == "__main__":
    ensure_dump_exists()
    process_wiki_dump()