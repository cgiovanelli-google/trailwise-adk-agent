"""Deterministic seeder for the Cascadia Synthetic Parks SQLite knowledge and permits database."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import re
import sqlite3
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger(__name__)

DEFAULT_SEED_JSON_PATH = Path(__file__).resolve().parent / "seed_cascadia_parks.json"
DEFAULT_DB_PATH = Path(__file__).resolve().parent / "trail_kb.db"
EMBEDDING_DIM = 256

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def compute_text_embedding(text: str, dim: int = EMBEDDING_DIM) -> list[float]:
    """Compute a deterministic, L2-normalized local feature-hashed embedding vector.

    Combines unigram tokens and character trigrams via BLAKE2b hashing so local
    hybrid vector search works deterministically with zero external network calls.
    """
    vector = [0.0] * dim
    tokens = _TOKEN_RE.findall(text.lower())
    if not tokens:
        return vector

    features: list[tuple[str, float]] = []
    for token in tokens:
        features.append((f"tok:{token}", 1.0))
        if len(token) >= 3:
            for idx in range(len(token) - 2):
                features.append((f"tri:{token[idx : idx + 3]}", 0.35))

    for feature, weight in features:
        digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
        raw_int = int.from_bytes(digest, "little")
        bucket = raw_int % dim
        sign = 1.0 if ((raw_int >> 16) & 1) == 0 else -1.0
        vector[bucket] += sign * weight

    norm = math.sqrt(sum(v * v for v in vector))
    if norm > 0.0:
        vector = [round(v / norm, 6) for v in vector]
    return vector


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA journal_mode = WAL;
        PRAGMA foreign_keys = ON;

        CREATE TABLE IF NOT EXISTS parks (
            park_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            region TEXT NOT NULL,
            description TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS trails (
            trail_id TEXT PRIMARY KEY,
            park_id TEXT NOT NULL,
            name TEXT NOT NULL,
            distance_miles REAL NOT NULL,
            elevation_gain_ft INTEGER NOT NULL,
            difficulty TEXT NOT NULL,
            dog_friendly INTEGER NOT NULL,
            alpine_zone INTEGER NOT NULL,
            trail_status TEXT NOT NULL,
            weather_summary TEXT NOT NULL,
            advisories_json TEXT NOT NULL,
            bear_canister_required INTEGER NOT NULL,
            restricted_zone INTEGER NOT NULL,
            default_remaining_slots INTEGER NOT NULL,
            estimated_fee_usd REAL NOT NULL,
            FOREIGN KEY (park_id) REFERENCES parks(park_id)
        );

        CREATE TABLE IF NOT EXISTS permit_quotas (
            trail_id TEXT NOT NULL,
            start_date TEXT NOT NULL,
            remaining_slots INTEGER NOT NULL,
            estimated_fee_usd REAL NOT NULL,
            restricted_zone INTEGER NOT NULL,
            PRIMARY KEY (trail_id, start_date),
            FOREIGN KEY (trail_id) REFERENCES trails(trail_id)
        );

        CREATE TABLE IF NOT EXISTS permits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reservation_request_id TEXT NOT NULL UNIQUE,
            confirmation_code TEXT NOT NULL UNIQUE,
            trail_id TEXT NOT NULL,
            start_date TEXT NOT NULL,
            num_nights INTEGER NOT NULL,
            party_size INTEGER NOT NULL,
            permit_type TEXT NOT NULL,
            total_fee_usd REAL NOT NULL,
            restricted_zone INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'confirmed',
            cancellation_reason TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (trail_id) REFERENCES trails(trail_id)
        );

        CREATE TABLE IF NOT EXISTS knowledge_docs (
            doc_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            park_id TEXT NOT NULL,
            category TEXT NOT NULL,
            content TEXT NOT NULL
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS trails_fts USING fts5(
            doc_id UNINDEXED,
            title,
            park_id,
            category,
            content
        );

        CREATE TABLE IF NOT EXISTS trails_vectors (
            doc_id TEXT PRIMARY KEY,
            embedding_json TEXT NOT NULL,
            FOREIGN KEY (doc_id) REFERENCES knowledge_docs(doc_id)
        );
        """
    )


def seed_database(
    db_path: Path | str = DEFAULT_DB_PATH,
    seed_json_path: Path | str = DEFAULT_SEED_JSON_PATH,
    *,
    reset_permits: bool = False,
) -> dict[str, int]:
    """Seed the Cascadia Synthetic Parks SQLite database deterministically and idempotently.

    Args:
        db_path: Target path for the SQLite database file (`data/trail_kb.db`).
        seed_json_path: Path to the JSON fixture file (`data/seed_cascadia_parks.json`).
        reset_permits: When True, clears existing synthetic permit rows before returning.

    Returns:
        Dictionary of seeded row counts across parks, trails, permit_quotas, and knowledge_docs.
    """
    target_db = Path(db_path)
    target_db.parent.mkdir(parents=True, exist_ok=True)
    seed_data: dict[str, Any] = json.loads(Path(seed_json_path).read_text(encoding="utf-8"))

    conn = sqlite3.connect(target_db)
    try:
        _create_schema(conn)
        with conn:
            for park in seed_data["parks"]:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO parks (park_id, name, region, description)
                    VALUES (?, ?, ?, ?)
                    """,
                    (park["park_id"], park["name"], park["region"], park["description"]),
                )

            for trail in seed_data["trails"]:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO trails (
                        trail_id, park_id, name, distance_miles, elevation_gain_ft,
                        difficulty, dog_friendly, alpine_zone, trail_status,
                        weather_summary, advisories_json, bear_canister_required,
                        restricted_zone, default_remaining_slots, estimated_fee_usd
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        trail["trail_id"],
                        trail["park_id"],
                        trail["name"],
                        float(trail["distance_miles"]),
                        int(trail["elevation_gain_ft"]),
                        trail["difficulty"],
                        int(bool(trail["dog_friendly"])),
                        int(bool(trail["alpine_zone"])),
                        trail["trail_status"],
                        trail["weather_summary"],
                        json.dumps(trail["advisories"]),
                        int(bool(trail["bear_canister_required"])),
                        int(bool(trail["restricted_zone"])),
                        int(trail["default_remaining_slots"]),
                        float(trail["estimated_fee_usd"]),
                    ),
                )

            for quota in seed_data["permit_quotas"]:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO permit_quotas (
                        trail_id, start_date, remaining_slots,
                        estimated_fee_usd, restricted_zone
                    )
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        quota["trail_id"],
                        quota["start_date"],
                        int(quota["remaining_slots"]),
                        float(quota["estimated_fee_usd"]),
                        int(bool(quota["restricted_zone"])),
                    ),
                )

            # Rebuild knowledge docs, FTS5 index, and local embeddings cleanly for idempotency.
            conn.execute("DELETE FROM trails_vectors")
            conn.execute("DELETE FROM trails_fts")
            conn.execute("DELETE FROM knowledge_docs")

            for article in seed_data["knowledge_articles"]:
                conn.execute(
                    """
                    INSERT INTO knowledge_docs (doc_id, title, park_id, category, content)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        article["doc_id"],
                        article["title"],
                        article["park_id"],
                        article["category"],
                        article["content"],
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO trails_fts (doc_id, title, park_id, category, content)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        article["doc_id"],
                        article["title"],
                        article["park_id"],
                        article["category"],
                        article["content"],
                    ),
                )
                embedding_text = (
                    f"{article['title']} {article['park_id']} "
                    f"{article['category']} {article['content']}"
                )
                embedding = compute_text_embedding(embedding_text)
                conn.execute(
                    """
                    INSERT INTO trails_vectors (doc_id, embedding_json)
                    VALUES (?, ?)
                    """,
                    (article["doc_id"], json.dumps(embedding)),
                )

            if reset_permits:
                conn.execute("DELETE FROM permits")

        counts = {
            "parks": int(conn.execute("SELECT COUNT(*) FROM parks").fetchone()[0]),
            "trails": int(conn.execute("SELECT COUNT(*) FROM trails").fetchone()[0]),
            "permit_quotas": int(
                conn.execute("SELECT COUNT(*) FROM permit_quotas").fetchone()[0]
            ),
            "knowledge_docs": int(
                conn.execute("SELECT COUNT(*) FROM knowledge_docs").fetchone()[0]
            ),
            "trails_fts": int(
                conn.execute("SELECT COUNT(*) FROM trails_fts").fetchone()[0]
            ),
            "trails_vectors": int(
                conn.execute("SELECT COUNT(*) FROM trails_vectors").fetchone()[0]
            ),
        }
        return counts
    finally:
        conn.close()


def main() -> None:
    """CLI entry point for seeding the synthetic Cascadia Parks database."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(
        description="Seed the Cascadia Synthetic Parks SQLite knowledge base and permits DB."
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="Output SQLite database path (default: data/trail_kb.db).",
    )
    parser.add_argument(
        "--seed-json",
        type=Path,
        default=DEFAULT_SEED_JSON_PATH,
        help="Input synthetic seed JSON path.",
    )
    parser.add_argument(
        "--reset-permits",
        action="store_true",
        help="Clear synthetic permits table while reseeding.",
    )
    args = parser.parse_args()
    counts = seed_database(
        db_path=args.db_path,
        seed_json_path=args.seed_json,
        reset_permits=args.reset_permits,
    )
    LOGGER.info("Seeded Cascadia Synthetic Parks DB at %s: %s", args.db_path, counts)


if __name__ == "__main__":
    main()
