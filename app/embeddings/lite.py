"""
"lite" embedders — no PyTorch, no downloads, deterministic, a few MB.

Used for: unit tests, GitHub Actions CI, and the smallest serverless deployment.

HashingTextEmbedder
  The "hashing trick": every token / bigram / character trigram is hashed into one of
  `dim` buckets and counted (sublinear tf), then L2-normalised. Character trigrams give
  typo tolerance ("waterprof" still overlaps "waterproof"). It is LEXICAL, not semantic:
  "cowboy" will not match "western". Be upfront about that in the discussion — it's why
  the production backend is CLIP / sentence-transformers.

ColorShapeImageEmbedder
  A hand-crafted image descriptor: a coarse RGB colour histogram of the foreground plus a
  16x16 silhouette mask. Two boots with the same colour and silhouette land close
  together. This is classic content-based image retrieval (pre-deep-learning) — a nice
  baseline to compare CLIP against.
"""
from __future__ import annotations

import hashlib
import re

import numpy as np
from PIL import Image

from app.embeddings.base import ImageEmbedder, TextEmbedder, l2_normalize

_TOKEN = re.compile(r"[a-z0-9]+")



class HashingTextEmbedder(TextEmbedder):
    name = "hashing-lite"

    def __init__(self, dim: int = 768):
        self.dim = dim




class ColorShapeImageEmbedder(ImageEmbedder):
    name = "color-shape-lite"
    supports_text_to_image = False

    BINS = 6            # per RGB channel -> 216 colour bins
    MASK = 16           # 16x16 silhouette -> 256 dims

