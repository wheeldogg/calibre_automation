#!/usr/bin/env python3
"""
Calibre Book Categorization Script

Organizes books into broad categories for Kobo collections by:
1. Looking up book info via Google Books API and Open Library
2. Mapping genres/subjects to ~10-15 broad categories
3. Updating Calibre database tags

Usage:
    python categorize_books.py --dry-run    # Preview changes
    python categorize_books.py              # Apply changes
"""

import argparse
import json
import os
import re
import shutil
import sqlite3
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Optional

# Configuration
CALIBRE_DB_PATH = Path("/Users/swhelan/Calibre Library/metadata.db")
BACKUP_DIR = Path("/Users/swhelan/Documents/workspace/projects/calibre_automation/backups")

# Rate limiting for API calls
API_DELAY = 0.5  # seconds between API calls

# Manual overrides for books that are miscategorized by API lookups
# Format: "title substring": "Category Name"
MANUAL_OVERRIDES = {
    "neuromancer": "Fiction",
    "way of the superior": "Self-Help & Personal Development",
    "superior man": "Self-Help & Personal Development",
    "dune": "Fiction",
    "war and peace": "Fiction",
    "fountainhead": "Fiction",
    "woman in the window": "Fiction",
}

# Patterns to skip (non-book entries)
SKIP_PATTERNS = [
    "quick start guide",
    "dji ",
    "pricing",
    "songs for quick",
    "benchmarking care",
]

# Category definitions with keyword mappings
CATEGORIES = {
    "Psychology & Mental Health": [
        "psychology", "mental health", "therapy", "psychiatry", "psychotherapy",
        "cognitive", "behavioral", "anxiety", "depression", "trauma", "ptsd",
        "borderline", "bpd", "dbt", "cbt", "adhd", "attention deficit",
        "mood disorders", "emotional", "feelings", "mindset", "neuroscience",
        "brain", "mind", "consciousness", "unconscious", "subconscious",
        "psychoanalysis", "freud", "jung", "personality disorder"
    ],
    "Self-Help & Personal Development": [
        "self-help", "self help", "personal development", "self improvement",
        "motivation", "productivity", "habits", "success", "goals",
        "personal growth", "life coaching", "inspiration", "motivational",
        "time management", "effectiveness", "achievement", "potential",
        "discipline", "procrastination", "mindset", "attitude", "happiness",
        "fulfillment", "purpose", "meaning", "transformation", "change"
    ],
    "Business & Leadership": [
        "business", "leadership", "management", "entrepreneurship", "startup",
        "marketing", "sales", "economics", "finance", "investing", "money",
        "career", "workplace", "corporate", "executive", "ceo", "manager",
        "team", "organization", "strategy", "negotiation", "influence",
        "networking", "professional"
    ],
    "Software Engineering": [
        "programming", "software", "computer science", "coding", "developer",
        "javascript", "python", "java", "web development", "algorithms",
        "data structures", "machine learning", "artificial intelligence", "ai",
        "database", "api", "microservices", "devops", "cloud", "engineering",
        "bioinformatics", "html", "css", "react", "django", "serverless"
    ],
    "Spirituality & Philosophy": [
        "spirituality", "spiritual", "philosophy", "meditation", "mindfulness",
        "buddhism", "zen", "yoga", "eastern", "wisdom", "enlightenment",
        "consciousness", "soul", "awakening", "presence", "being", "existence",
        "metaphysics", "stoicism", "stoic", "taoism", "hinduism", "vedanta",
        "mysticism", "contemplative", "course in miracles", "acim", "prayer",
        "god", "divine", "sacred", "religion", "faith"
    ],
    "Biography & Memoir": [
        "biography", "autobiography", "memoir", "life story", "personal narrative",
        "true story", "biographical", "lives", "reminiscence", "profile"
    ],
    "Health & Wellness": [
        "health", "fitness", "nutrition", "diet", "exercise", "wellness",
        "longevity", "aging", "medical", "medicine", "disease", "healing",
        "body", "physical", "weight", "sleep", "energy", "vitality",
        "addiction", "recovery", "sobriety", "drinking", "alcohol"
    ],
    "Fiction": [
        "fiction", "novel", "literary", "thriller", "mystery", "suspense",
        "romance", "fantasy", "science fiction", "sci-fi", "horror",
        "adventure", "drama", "story", "narrative fiction", "historical fiction"
    ],
    "Science": [
        "science", "physics", "chemistry", "biology", "astronomy", "geology",
        "research", "scientific", "discovery", "nature", "evolution",
        "genetics", "quantum", "cosmology", "mathematics", "statistics",
        "data science", "analytics"
    ],
    "History": [
        "history", "historical", "war", "military", "ancient", "medieval",
        "modern history", "civilization", "politics", "political", "government",
        "revolution", "empire", "world war", "century"
    ]
}


def create_backup(db_path: Path, backup_dir: Path) -> Path:
    """Create a timestamped backup of the Calibre database."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = backup_dir / f"metadata_{timestamp}.db"
    shutil.copy2(db_path, backup_path)
    print(f"Backup created: {backup_path}")
    return backup_path


def get_books_from_calibre(db_path: Path) -> list[dict]:
    """Extract books with their metadata from Calibre database."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    query = """
    SELECT
        b.id,
        b.title,
        GROUP_CONCAT(DISTINCT a.name) as authors,
        GROUP_CONCAT(DISTINCT CASE WHEN i.type = 'isbn' THEN i.val END) as isbn,
        GROUP_CONCAT(DISTINCT CASE WHEN i.type = 'google' THEN i.val END) as google_id,
        GROUP_CONCAT(DISTINCT t.name) as existing_tags,
        c.text as description
    FROM books b
    LEFT JOIN books_authors_link bal ON b.id = bal.book
    LEFT JOIN authors a ON bal.author = a.id
    LEFT JOIN identifiers i ON b.id = i.book
    LEFT JOIN books_tags_link btl ON b.id = btl.book
    LEFT JOIN tags t ON btl.tag = t.id
    LEFT JOIN comments c ON b.id = c.book
    GROUP BY b.id
    ORDER BY b.id
    """

    cursor.execute(query)
    books = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return books


def search_google_books(title: str, author: str = None, isbn: str = None) -> Optional[dict]:
    """Search Google Books API for book information."""
    base_url = "https://www.googleapis.com/books/v1/volumes"

    if isbn:
        # Clean ISBN
        clean_isbn = re.sub(r'[^0-9X]', '', isbn.upper())
        query = f"isbn:{clean_isbn}"
    else:
        # Search by title and author
        query = title
        if author and author != "Unknown":
            # Take first author if multiple
            first_author = author.split(";")[0].split(",")[0].strip()
            if first_author:
                query = f"{title} {first_author}"

    params = {"q": query, "maxResults": 1}
    url = f"{base_url}?{urllib.parse.urlencode(params)}"

    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            data = json.loads(response.read().decode())

        if data.get("totalItems", 0) > 0:
            volume = data["items"][0]["volumeInfo"]
            return {
                "title": volume.get("title"),
                "authors": volume.get("authors", []),
                "categories": volume.get("categories", []),
                "description": volume.get("description", ""),
                "source": "google"
            }
    except Exception as e:
        print(f"  Google Books API error: {e}")

    return None


def search_open_library(title: str, author: str = None, isbn: str = None) -> Optional[dict]:
    """Search Open Library API for book information."""
    if isbn:
        # Clean ISBN
        clean_isbn = re.sub(r'[^0-9X]', '', isbn.upper())
        url = f"https://openlibrary.org/api/books?bibkeys=ISBN:{clean_isbn}&format=json&jscmd=data"

        try:
            with urllib.request.urlopen(url, timeout=10) as response:
                data = json.loads(response.read().decode())

            key = f"ISBN:{clean_isbn}"
            if key in data:
                book_data = data[key]
                subjects = [s.get("name", s) if isinstance(s, dict) else s
                           for s in book_data.get("subjects", [])]
                return {
                    "title": book_data.get("title"),
                    "authors": [a.get("name") for a in book_data.get("authors", [])],
                    "categories": subjects,
                    "description": "",
                    "source": "openlibrary"
                }
        except Exception as e:
            print(f"  Open Library API error: {e}")

    # Search by title
    search_query = title
    if author and author != "Unknown":
        first_author = author.split(";")[0].split(",")[0].strip()
        if first_author:
            search_query = f"{title} {first_author}"

    search_url = f"https://openlibrary.org/search.json?q={urllib.parse.quote(search_query)}&limit=1"

    try:
        with urllib.request.urlopen(search_url, timeout=10) as response:
            data = json.loads(response.read().decode())

        if data.get("numFound", 0) > 0:
            doc = data["docs"][0]
            return {
                "title": doc.get("title"),
                "authors": doc.get("author_name", []),
                "categories": doc.get("subject", [])[:10],  # Limit subjects
                "description": "",
                "source": "openlibrary"
            }
    except Exception as e:
        print(f"  Open Library search error: {e}")

    return None


def categorize_book(book_info: dict, existing_tags: str = None, description: str = None) -> Optional[str]:
    """Determine the best category for a book based on its metadata."""
    # Collect all text to analyze
    text_parts = []

    if book_info:
        text_parts.extend(book_info.get("categories", []))
        if book_info.get("description"):
            text_parts.append(book_info["description"])

    if existing_tags:
        text_parts.append(existing_tags)

    if description:
        text_parts.append(description)

    # Combine and lowercase for matching
    combined_text = " ".join(str(t) for t in text_parts).lower()

    # Score each category
    scores = {}
    for category, keywords in CATEGORIES.items():
        score = sum(1 for keyword in keywords if keyword.lower() in combined_text)
        if score > 0:
            scores[category] = score

    # Return highest scoring category
    if scores:
        return max(scores, key=scores.get)

    return None


def update_calibre_tags(db_path: Path, book_id: int, new_tag: str, dry_run: bool = True):
    """Update the tags for a book in Calibre database."""
    if dry_run:
        return

    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    try:
        # Remove existing tags for this book
        cursor.execute("DELETE FROM books_tags_link WHERE book = ?", (book_id,))

        # Get or create the new tag
        cursor.execute("SELECT id FROM tags WHERE name = ?", (new_tag,))
        result = cursor.fetchone()

        if result:
            tag_id = result[0]
        else:
            cursor.execute("INSERT INTO tags (name, link) VALUES (?, '')", (new_tag,))
            tag_id = cursor.lastrowid

        # Link book to new tag
        cursor.execute(
            "INSERT INTO books_tags_link (book, tag) VALUES (?, ?)",
            (book_id, tag_id)
        )

        # Mark book as modified (Calibre tracks this)
        cursor.execute(
            "INSERT OR REPLACE INTO metadata_dirtied (book) VALUES (?)",
            (book_id,)
        )

        conn.commit()
    except Exception as e:
        conn.rollback()
        raise e
    finally:
        conn.close()


def cleanup_unused_tags(db_path: Path, dry_run: bool = True):
    """Remove tags that are no longer used by any books."""
    if dry_run:
        return 0

    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    cursor.execute("""
        DELETE FROM tags
        WHERE id NOT IN (SELECT DISTINCT tag FROM books_tags_link)
    """)

    deleted_count = cursor.rowcount
    conn.commit()
    conn.close()

    return deleted_count


def main():
    parser = argparse.ArgumentParser(description="Categorize Calibre books for Kobo collections")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without modifying database")
    parser.add_argument("--skip-backup", action="store_true", help="Skip database backup (not recommended)")
    parser.add_argument("--book-id", type=int, help="Process only a specific book ID")
    args = parser.parse_args()

    print("=" * 60)
    print("Calibre Book Categorization Script")
    print("=" * 60)

    if args.dry_run:
        print("\n*** DRY RUN MODE - No changes will be made ***\n")
    else:
        print("\n*** LIVE MODE - Database will be modified ***\n")

    # Verify database exists
    if not CALIBRE_DB_PATH.exists():
        print(f"Error: Calibre database not found at {CALIBRE_DB_PATH}")
        return 1

    # Create backup unless skipped or dry run
    if not args.dry_run and not args.skip_backup:
        create_backup(CALIBRE_DB_PATH, BACKUP_DIR)

    # Get books from Calibre
    print("\nReading books from Calibre database...")
    books = get_books_from_calibre(CALIBRE_DB_PATH)

    if args.book_id:
        books = [b for b in books if b["id"] == args.book_id]
        if not books:
            print(f"Book ID {args.book_id} not found")
            return 1

    print(f"Found {len(books)} books to process\n")

    # Process each book
    results = {
        "categorized": [],
        "skipped": [],
        "failed": []
    }

    for i, book in enumerate(books, 1):
        book_id = book["id"]
        title = book["title"]
        author = book["authors"]
        isbn = book["isbn"]

        # Clean title for matching (remove encoding artifacts)
        clean_title = title.replace("ÿþ", "").strip()

        # Skip non-book entries (like placeholder files)
        title_lower = clean_title.lower()
        if any(pattern in title_lower for pattern in SKIP_PATTERNS):
            print(f"[{i}/{len(books)}] Skipping non-book: {title}")
            results["skipped"].append({"id": book_id, "title": title, "reason": "Non-book entry"})
            continue

        print(f"[{i}/{len(books)}] Processing: {clean_title}")

        # Check for manual override first
        category = None
        for override_key, override_category in MANUAL_OVERRIDES.items():
            if override_key in title_lower:
                category = override_category
                print(f"  -> Category: {category} (manual override)")
                break

        if not category:
            # Try to look up book info online
            book_info = None

            # Try Google Books first (use clean title)
            book_info = search_google_books(clean_title, author, isbn)
            time.sleep(API_DELAY)

            # Fallback to Open Library
            if not book_info:
                book_info = search_open_library(clean_title, author, isbn)
                time.sleep(API_DELAY)

            # Determine category
            category = categorize_book(
                book_info,
                existing_tags=book["existing_tags"],
                description=book["description"]
            )

        if category:
            # Only print if not already printed by manual override
            if not any(override_key in title_lower for override_key in MANUAL_OVERRIDES):
                print(f"  -> Category: {category}")
                if book_info:
                    print(f"     (Source: {book_info['source']}, Categories: {book_info.get('categories', [])[:3]})")

            results["categorized"].append({
                "id": book_id,
                "title": clean_title,
                "category": category,
                "source": "manual" if any(k in title_lower for k in MANUAL_OVERRIDES) else (book_info["source"] if book_info else "existing_tags")
            })

            # Update database
            update_calibre_tags(CALIBRE_DB_PATH, book_id, category, dry_run=args.dry_run)
        else:
            print(f"  -> Could not determine category")
            results["skipped"].append({
                "id": book_id,
                "title": title,
                "reason": "No matching category found"
            })

    # Cleanup unused tags
    if not args.dry_run:
        deleted_tags = cleanup_unused_tags(CALIBRE_DB_PATH, dry_run=args.dry_run)
        print(f"\nCleaned up {deleted_tags} unused tags")

    # Summary
    print("\n" + "=" * 60)
    print("SUMMARY")
    print("=" * 60)
    print(f"Total books processed: {len(books)}")
    print(f"Successfully categorized: {len(results['categorized'])}")
    print(f"Skipped: {len(results['skipped'])}")

    # Show category distribution
    print("\nCategory Distribution:")
    category_counts = {}
    for item in results["categorized"]:
        cat = item["category"]
        category_counts[cat] = category_counts.get(cat, 0) + 1

    for cat, count in sorted(category_counts.items(), key=lambda x: -x[1]):
        print(f"  {cat}: {count}")

    # Show skipped books
    if results["skipped"]:
        print("\nSkipped Books:")
        for item in results["skipped"]:
            print(f"  - {item['title']}: {item['reason']}")

    if args.dry_run:
        print("\n*** This was a dry run. Run without --dry-run to apply changes. ***")
    else:
        print("\n*** Changes applied. Open Calibre to verify and sync to Kobo. ***")

    return 0


if __name__ == "__main__":
    exit(main())
