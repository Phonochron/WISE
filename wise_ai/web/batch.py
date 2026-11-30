"""Select the analyzed batch for web requests."""

from threading import Lock

import pandas as pd
from flask import current_app, g

from ..config import MODEL_PATH, RAW_DATA_PATH
from ..data_preprocessing import load_raw_data
from ..data_store import load_active_batch
from ..prediction_engine import run_full_pipeline


_sample_cache: tuple[tuple[int, ...], pd.DataFrame] | None = None
_sample_lock = Lock()


def load_sample_analysis() -> pd.DataFrame:
    """Reuse the sample analysis until its dataset or model file changes."""
    global _sample_cache
    with _sample_lock:
        raw = RAW_DATA_PATH.stat()
        model = MODEL_PATH.stat()
        version = (raw.st_mtime_ns, raw.st_size, model.st_mtime_ns, model.st_size)
        if _sample_cache is None or _sample_cache[0] != version:
            _sample_cache = (version, run_full_pipeline(load_raw_data()))
        _, data = _sample_cache
        # Some dashboard helpers add columns to the frame they receive.
        return data.copy()


def load_processed_batch() -> tuple[dict | None, pd.DataFrame]:
    """Load the active import or use the bundled sample without import metadata."""
    if g.get("demo"):
        return None, load_sample_analysis()
    batch = load_active_batch(current_app.config["DATABASE_PATH"])
    if batch is not None:
        return batch
    return None, load_sample_analysis()


def load_processed_data() -> pd.DataFrame:
    _, data = load_processed_batch()
    return data
