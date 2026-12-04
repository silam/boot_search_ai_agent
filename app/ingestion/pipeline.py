"""
ETL pipeline:  EXTRACT (loaders) -> TRANSFORM (clean, validate, chunk) -> LOAD (files + Qdrant)

  data/raw/catalog.json  ──►  data/processed/boots.jsonl      (clean products)
                              data/processed/chunks.jsonl     (retrievable text)
                              data/processed/rejected.json    (data-quality report)
                              data/processed/manifest.json    (lineage: hashes, counts, model)
                         ──►  Qdrant: boot_text_chunks, boot_images

DISCUSSION NOTES
  * ETL vs ELT: here we transform BEFORE loading into the vector DB (ETL) because the
    vector DB is not a place to clean data. In a warehouse world (Snowflake/BigQuery)
    you'd land raw data first and transform with SQL/dbt (ELT).
  * Idempotent: deterministic point ids -> re-running upserts, never duplicates.
  * Lineage: manifest.json records the SHA-256 of the raw input and the embedding model.
    If either changes, the index must be rebuilt. DVC (dvc.yaml) uses the same idea to
    version the data and cache pipeline stages.
  * Batch embedding: embed in batches (GPU-friendly), never one call per chunk.
  * Streaming variant: for real-time catalog updates, a Kafka/Kinesis consumer would call
    `index_boots([boot])` per change event instead of a nightly batch run.
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from PIL import Image

from app.core.config import Settings
from app.core.logging import get_logger, log_event
from app.core.models import Boot, Chunk
from app.embeddings.base import ImageEmbedder, TextEmbedder
from app.ingestion.chunking import chunk_boot
from app.ingestion.cleaning import clean_catalog
from app.ingestion.loaders import loader_for
from app.retrieval.qdrant_store import QdrantStore

log = get_logger(__name__)

# Bump when cleaning/chunking LOGIC changes, so deployed indexes know they are stale
PIPELINE_VERSION = "2.0.0"   # 2.0.0: many photos per boot (one vector per photo)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""


def _images_fingerprint(boots: list[Boot], raw_dir: Path) -> str:
    """One hash over every photo's path + bytes: a re-shot photo means re-embedding."""
    h = hashlib.sha256()
    for b in boots:
        for im in b.images:
            h.update(im.path.encode())
            f = raw_dir / im.path
            h.update(f.read_bytes() if f.is_file() else b"missing")
    return h.hexdigest()

# Helper function to compute the SHA-256 fingerprint of all images associated with the boots.
# This ensures that any change in the image files will be detected and trigger re-embedding.
# Parameters:
# - boots: List of Boot objects containing image paths.
# - raw_dir: Directory where the raw image files are stored.
# Returns:
# - A SHA-256 hash representing the combined fingerprint of all images.
def transform(settings: Settings, source: str | Path | None = None) -> tuple[list[Boot], list[Chunk]]:
    """Extract + Transform, and persist processed artifacts. No embeddings needed."""
    source = source or settings.raw_dir / "catalog.json"
    t0 = time.perf_counter()
    raw = loader_for(source).load()
    is_local = not str(source).startswith(("http://", "https://"))

    boots, rejected = clean_catalog(raw, image_root=settings.raw_dir if is_local else None)
    chunks = [c for b in boots for c in chunk_boot(b, settings.chunk_size, settings.chunk_overlap)]

    log_event(log, "transform_done", raw=len(raw), clean=len(boots), issues=len(rejected),
              images=sum(len(b.images) for b in boots), chunks=len(chunks),
              ms=round((time.perf_counter() - t0) * 1000))
    return boots, chunks


def processed_is_stale(settings: Settings) -> bool:
    """True if the raw data, chunking params or pipeline code changed since the last ETL run."""
    manifest_path = settings.processed_dir / "manifest.json"
    if not (settings.processed_dir / "boots.jsonl").exists() or not manifest_path.exists():
        return True
    m = json.loads(manifest_path.read_text())
    raw = settings.raw_dir / "catalog.json"
    if (m.get("pipeline_version") != PIPELINE_VERSION
            or m.get("chunk_size") != settings.chunk_size
            or m.get("chunk_overlap") != settings.chunk_overlap
            or (raw.exists() and m.get("source_sha256") not in (None, _sha256(raw)))):
        return True
    boots, _ = load_processed(settings)
    return m.get("images_sha256") != _images_fingerprint(boots, settings.raw_dir)


def load_processed(settings: Settings) -> tuple[list[Boot], list[Chunk]]:
    p = settings.processed_dir
    boots = [Boot.model_validate_json(line) for line in (p / "boots.jsonl").read_text().splitlines() if line]
    chunks = [Chunk.model_validate_json(line) for line in (p / "chunks.jsonl").read_text().splitlines() if line]
    return boots, chunks

# ------------------------------------------------------------------ indexing
#   This section contains functions for indexing boots and their images into Qdrant.
#   The main functions are `index` for indexing both text and images, and `index_images` for indexing images specifically.

def index(settings: Settings, store: QdrantStore, text_emb: TextEmbedder, img_emb: ImageEmbedder,
          boots: list[Boot], chunks: list[Chunk], recreate: bool = False) -> None:
    """LOAD step: embed and upsert into Qdrant."""
    t0 = time.perf_counter()
    store.ensure_collections(text_emb.dim, img_emb.dim, recreate=recreate)
    catalog = {b.id: b for b in boots}

    vectors = text_emb.embed_texts([c.text for c in chunks])
    store.upsert_chunks(chunks, vectors, catalog)

    n_images = index_images(settings, store, img_emb, boots)

    manifest_path = settings.processed_dir / "manifest.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text())
        manifest.update({"text_embedder": text_emb.name, "image_embedder": img_emb.name,
                         "text_dim": text_emb.dim, "image_dim": img_emb.dim})
        manifest_path.write_text(json.dumps(manifest, indent=2))
    log_event(log, "index_done", chunks=len(chunks), images=n_images,
              text_embedder=text_emb.name, image_embedder=img_emb.name,
              ms=round((time.perf_counter() - t0) * 1000))


def index_images(settings: Settings, store: QdrantStore, img_emb: ImageEmbedder, boots: list[Boot],
                 batch_size: int = 32) -> int:
    """Embed EVERY photo of every boot and store one Qdrant point per photo.

    A boot with 9 photos becomes 9 points that share the same boot_id payload. At query time
    the search groups points by boot_id and scores each boot by its best-matching photo
    (MaxSim), so a photo of a sole finds the boot whose sole view looks like it.
    """
    pairs = [(b, im) for b in boots for im in b.images if (settings.raw_dir / im.path).is_file()]
    for i in range(0, len(pairs), batch_size):
        batch = pairs[i:i + batch_size]
        imgs = []
        for _, im in batch:
            with Image.open(settings.raw_dir / im.path) as f:
                imgs.append(f.convert("RGB"))          # load fully, then close the file handle
        store.upsert_images(batch, img_emb.embed_images(imgs))
    return len(pairs)
