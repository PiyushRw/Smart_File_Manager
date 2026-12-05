"""
logic.py — Core file-organiser pipeline for ai_file.

``FileOrganizer`` orchestrates the full workflow:
  1. Scan source folders for supported files.
  2. Extract text content from each file.
  3. Extract noun-phrase keywords from the text using spaCy.
  4. Compute semantic similarity against the user's query keywords using
     SentenceTransformer embeddings.
  5. Determine the destination folder (category + optional keyword sub-folder).
  6. Safely move the file: copy → verify → delete original.
  7. Record the action in a persistent Pandas DataFrame registry.

Parallel processing
-------------------
  File extraction + classification runs in a ``ThreadPoolExecutor`` (I/O-bound
  work benefits from threading in CPython; GIL is released during file I/O
  and by native extensions such as torch and easyocr).

Safe move strategy (copy-then-delete)
--------------------------------------
  ``safe_copy_then_delete()`` uses ``shutil.copy2`` (preserves metadata) and
  verifies the destination file size before removing the source.  If
  verification fails, the partial copy is deleted and the source is preserved.

Pause / Resume / Cancel
-----------------------
  The organiser checks ``threading.Event`` objects between file-processing
  futures so the GUI can pause, resume, or cancel a live run without killing
  worker threads mid-write.
"""

from __future__ import annotations

import logging
import os
import pickle
import shutil
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Set

import numpy as np
import pandas as pd
import spacy                                    # type: ignore
from sklearn.metrics.pairwise import cosine_similarity

from .config import AppConfig
from .categorizer import FileCategorizer
from .extractor import extract_text, is_supported, validate_text
from .utils import get_sentence_model

logger = logging.getLogger("ai_file.logic")

# Words to strip from user queries — action verbs, prepositions, function words.
# Only true nouns/noun phrases should survive as keyword folder names.
QUERY_ACTION_WORDS: Set[str] = {
    "organise", "organize", "sort", "match", "find", "search", "locate",
    "move", "copy", "transfer", "put", "place", "arrange", "group",
    "categorize", "categorise", "filter", "select", "show", "list",
    "get", "make", "create", "do", "use", "want", "need", "help",
    "please", "check", "scan", "process", "run", "start", "begin",
    "go", "take", "give", "look", "manage", "handle", "detect",
    "index", "rename", "delete", "remove", "all", "my", "the",
    "file", "files", "folder", "folders", "document", "documents",
}

# ---------------------------------------------------------------------------
# spaCy — loaded lazily to avoid blocking on import
# ---------------------------------------------------------------------------

_nlp: Optional[object] = None
_nlp_lock = threading.Lock()


def _get_nlp():
    global _nlp
    if _nlp is None:
        with _nlp_lock:
            if _nlp is None:
                logger.info("Loading spaCy model 'en_core_web_sm' …")
                _nlp = spacy.load("en_core_web_sm")
                logger.info("spaCy ready.")
    return _nlp


# ---------------------------------------------------------------------------
# NLP helpers
# ---------------------------------------------------------------------------

def extract_phrases(text: str, nouns_only: bool = False) -> List[str]:
    """
    Extract meaningful noun-phrase keyword strings from *text*.

    Uses spaCy noun chunks, filters determiners/pronouns, and deduplicates.

    Parameters
    ----------
    text:
        Any plain-text string (capped to 100 000 chars).
    nouns_only:
        If ``True``, apply strict filtering suitable for query keyword
        extraction: drop action verbs, function words, and any phrase
        that appears in ``QUERY_ACTION_WORDS``.  Only NOUN / PROPN
        chunk roots are retained.

    Returns
    -------
    List[str]
        Ordered, deduplicated list of lowercase keyword phrases.
    """
    if not text or not text.strip():
        return []

    nlp = _get_nlp()
    doc = nlp(text[:100_000])

    seen: Set[str] = set()
    phrases: List[str] = []

    for chunk in doc.noun_chunks:
        # Skip chunks whose root is a verb or auxiliary
        if nouns_only and chunk.root.pos_ not in ("NOUN", "PROPN", "NUM"):
            continue
        # Drop determiners, pronouns, and (in nouns_only mode) verbs
        skip_pos = ("DET", "PRON", "VERB", "AUX") if nouns_only else ("DET", "PRON")
        tokens = [t.text for t in chunk if t.pos_ not in skip_pos]
        phrase = " ".join(tokens).strip().lower()
        # In nouns_only mode, drop action words entirely
        if nouns_only and phrase in QUERY_ACTION_WORDS:
            continue
        if phrase and phrase not in seen:
            seen.add(phrase)
            phrases.append(phrase)

    return phrases


def compute_phrase_vectors(phrases: List[str]) -> Optional[np.ndarray]:
    """
    Encode *phrases* into a (N, D) embedding matrix.

    Returns ``None`` if *phrases* is empty.
    """
    if not phrases:
        return None
    model = get_sentence_model()
    return model.encode(phrases, convert_to_numpy=True, show_progress_bar=False)


def compute_similarity(
    file_keywords: List[str],
    query_vectors: np.ndarray,
    threshold: float,
) -> Optional[int]:
    """
    Find the best-matching query index for *file_keywords*.

    Parameters
    ----------
    file_keywords:
        Keyword phrases extracted from the file content.
    query_vectors:
        (Q, D) embedding matrix of query keyword phrases.
    threshold:
        Minimum cosine similarity score (0–1).

    Returns
    -------
    int or None
        Index of the best-matching query keyword (with score ≥ *threshold*),
        or ``None`` if no match exceeds the threshold.
    """
    if not file_keywords:
        return None

    model = get_sentence_model()
    file_vecs: np.ndarray = model.encode(
        file_keywords, convert_to_numpy=True, show_progress_bar=False
    )

    # sim_matrix shape: (len(file_keywords), len(query_keywords))
    sim_matrix = cosine_similarity(file_vecs, query_vectors)
    best_score = float(sim_matrix.max())

    if best_score >= threshold:
        # Which query keyword scored highest (column index)?
        best_query_idx = int(sim_matrix.max(axis=0).argmax())
        return best_query_idx

    return None


# ---------------------------------------------------------------------------
# Smart text sampling  (filename → start/end snippet → first 500 chars)
# ---------------------------------------------------------------------------

_SAMPLE_START = 500   # characters taken from the beginning of extracted text
_SAMPLE_END   = 200   # characters taken from the end of extracted text


def build_match_text(
    file_path: Path,
    full_text: str,
) -> str:
    """
    Assemble a compact match-text from three layers, in priority order:

    1. **Filename stem** — always included (highest signal for most files).
    2. **Start snippet** — first :data:`_SAMPLE_START` chars of *full_text*.
    3. **End snippet**   — last  :data:`_SAMPLE_END`   chars of *full_text*
       (captures conclusions / signatures that are semantically rich).

    The three parts are joined and returned as a single string that can be
    fed directly to :func:`extract_phrases`.
    """
    parts: List[str] = []

    # 1. Filename (stem without extension, underscores/hyphens → spaces)
    stem = file_path.stem.replace("_", " ").replace("-", " ")
    if stem.strip():
        parts.append(stem)

    # 2 & 3. Start + end of the text body
    if full_text and full_text.strip():
        start = full_text[:_SAMPLE_START].strip()
        if start:
            parts.append(start)
        if len(full_text) > _SAMPLE_START + _SAMPLE_END:
            end = full_text[-_SAMPLE_END:].strip()
            if end:
                parts.append(end)

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Safe file operation
# ---------------------------------------------------------------------------

def _destination_candidates(src: Path, dest_dir: Path) -> Iterator[Path]:
    yield dest_dir / src.name
    counter = 1
    while True:
        yield dest_dir / f"{src.stem}_{counter}{src.suffix}"
        counter += 1


def safe_copy_then_delete(src: str | Path, dest_dir: str | Path) -> Path:
    """Stage and verify a copy, then publish it without replacing any path."""
    src = Path(src)
    dest_dir = Path(dest_dir)
    if src.is_symlink() or not src.is_file():
        raise ValueError(f"Not a regular source file: {src}")
    dest_dir.mkdir(parents=True, exist_ok=True)

    before = src.stat()
    with tempfile.TemporaryDirectory(prefix=".sfm-", dir=dest_dir) as staging:
        staged = Path(staging) / "copy"
        shutil.copy2(src, staged)
        after = src.stat()
        if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (
            before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns
        ) or staged.stat().st_size != before.st_size:
            raise RuntimeError(f"Copy verification failed for '{src}'; source was not removed.")

        for dest in _destination_candidates(src, dest_dir):
            try:
                # Windows rename never replaces; on POSIX a hard link claims the name atomically.
                if os.name == "nt":
                    staged.rename(dest)
                else:
                    os.link(staged, dest)
                break
            except FileExistsError:
                continue

    src.unlink()
    logger.debug("Verified and removed original '%s'.", src.name)
    return dest


# ---------------------------------------------------------------------------
# FileOrganizer
# ---------------------------------------------------------------------------

class FileOrganizer:
    """
    Orchestrates the complete file-organisation pipeline.

    Parameters
    ----------
    config:
        An :class:`~ai_file.config.AppConfig` instance.

    Usage
    -----
    >>> organizer = FileOrganizer(config)
    >>> organizer.set_query("annual financial reports 2024")
    >>> organizer.run(progress_cb=my_progress_fn, log_cb=my_log_fn)
    """

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.categorizer = FileCategorizer(config)
        self._db_path = Path(config.db_path)
        self._registry: pd.DataFrame = self._load_registry()
        self._registry_lock = threading.Lock()

        # NLP state
        self._query_keywords: List[str] = []
        self._query_vectors: Optional[np.ndarray] = None

        # Threading controls
        self._pause_event = threading.Event()
        self._pause_event.set()         # not paused initially
        self._cancel_event = threading.Event()

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def set_query(self, query: str) -> None:
        """
        Set the user query and pre-compute keyword embeddings.

        Only true noun phrases are kept as keyword folder names — action
        verbs and function words (e.g. "organise", "match", "find") are
        filtered out by ``extract_phrases(nouns_only=True)``.
        """
        self._query_keywords = extract_phrases(query, nouns_only=True)
        if not self._query_keywords:
            # Fallback: raw words minus action words and short tokens
            self._query_keywords = [
                w.lower() for w in query.split()
                if len(w) > 2 and w.lower() not in QUERY_ACTION_WORDS
            ]
        logger.info("Query keywords (%d): %s", len(self._query_keywords), self._query_keywords)
        self._query_vectors = compute_phrase_vectors(self._query_keywords)

    def get_all_files(self, folder: str | Path) -> List[Path]:
        """
        Return every file in *folder*.

        Respects ``config.recursive``; non-files (directories, symlinks to
        directories) are silently skipped.
        """
        folder = Path(folder)
        if not folder.is_dir():
            logger.warning("'%s' is not a directory — skipping.", folder)
            return []
        entries = folder.rglob("*") if self.config.recursive else folder.iterdir()
        return sorted(p for p in entries if not p.is_symlink() and p.is_file())

    def _scan(self, folders: List[str | Path], output: Path) -> Iterator[tuple[Path, Path]]:
        seen: Set[Path] = set()
        registry = self._db_path.resolve()
        for folder in folders:
            root = Path(folder).resolve()
            if root.is_relative_to(output):
                continue
            for file_path in self.get_all_files(root):
                resolved = file_path.resolve()
                if (resolved in seen or resolved == registry or resolved.is_relative_to(output)
                        or not resolved.is_relative_to(root)):
                    continue
                seen.add(resolved)
                yield file_path, root

    def _category_route(self, file_path: Path, root: Path) -> Optional[tuple[str, Path]]:
        detected = self.categorizer.get_category(file_path)
        if detected == "Excluded":
            return None
        supported = is_supported(file_path)
        detected = detected if supported else "Other"
        selected = self.config.selected_categories
        if selected and detected not in selected:
            return None
        category = detected if self.config.enable_categorization or not supported else "Unsorted"
        if Path(category).name != category or category in {"", ".."}:
            raise ValueError(f"Invalid category folder: {category!r}")
        folder = Path(category)
        if self.config.preserve_structure:
            folder /= file_path.relative_to(root).parent
        return category, folder

    def preview(
        self,
        scan_folder: str | Path | None = None,
        output_folder: str | Path | None = None,
    ) -> Dict[str, List[str]]:
        """Project category destinations without moving files or running NLP."""
        folders: List[str | Path] = [scan_folder] if scan_folder is not None else list(self.config.scan_folders)
        output = Path(output_folder or self.config.output_folder).resolve()
        result: Dict[str, List[str]] = {}
        planned: Set[Path] = set()
        for file_path, root in self._scan(folders, output):
            route = self._category_route(file_path, root)
            if route is None:
                continue
            category, folder = route
            dest_folder = output / folder
            if not dest_folder.resolve().is_relative_to(output):
                raise ValueError(f"Destination escapes output folder: {dest_folder}")
            for dest in _destination_candidates(file_path, dest_folder):
                if dest not in planned and not os.path.lexists(dest):
                    planned.add(dest)
                    result.setdefault(category, []).append(str(dest))
                    break
        return result

    def run(
        self,
        progress_cb: Optional[Callable[[int, int, str], None]] = None,
        log_cb: Optional[Callable[[str, str], None]] = None,
    ) -> bool:
        """
        Run the pipeline. Return False if cancelled, otherwise True.
        Create a new FileOrganizer after cancellation.
        """
        def emit(level: str, msg: str) -> None:
            getattr(logger, level.lower(), logger.info)(msg)
            if log_cb:
                log_cb(level, msg)

        output_folder = Path(self.config.output_folder).resolve()
        all_files = []
        for item in self._scan(list(self.config.scan_folders), output_folder):
            if self._cancel_event.is_set():
                return False
            all_files.append(item)

        total = len(all_files)
        emit("INFO", f"{total} total files to process.")

        if total == 0:
            emit("WARNING", "No files found. Nothing to do.")
            return not self._cancel_event.is_set()

        # Submit all tasks to the thread pool
        with ThreadPoolExecutor(max_workers=self.config.max_workers) as pool:
            future_to_path = {
                pool.submit(self._process_file, fp, root, output_folder, emit): fp
                for fp, root in all_files
            }

            completed = 0
            for future in as_completed(future_to_path):
                fp = future_to_path[future]

                try:
                    if not future.result():
                        continue
                except Exception as exc:
                    emit("ERROR", f"Unhandled error for '{fp.name}': {exc}")

                completed += 1
                if progress_cb:
                    progress_cb(completed, total, fp.name)

        self._save_registry()
        if self._cancel_event.is_set():
            emit("INFO", f"Cancelled. {completed}/{total} files processed.")
            return False
        emit("INFO", f"Finished. {completed}/{total} files processed.")

        # Clean up empty directories in source folders
        removed = self._cleanup_empty_dirs(self.config.scan_folders, output_folder)
        if removed:
            emit("INFO", f"Removed {removed} empty folder(s) from source.")
        return not self._cancel_event.is_set()

    # ------------------------------------------------------------------
    # Controls (called from GUI thread)
    # ------------------------------------------------------------------

    def pause(self) -> None:
        """Pause before starting another file or moving another source."""
        self._pause_event.clear()
        if self._cancel_event.is_set():
            self._pause_event.set()
        logger.info("Processing paused.")

    def resume(self) -> None:
        """Resume a paused run."""
        self._pause_event.set()
        logger.info("Processing resumed.")

    def cancel(self) -> None:
        """Request cancellation of the current run."""
        self._cancel_event.set()
        self._pause_event.set()     # unblock if currently paused
        logger.info("Cancellation requested.")

    @property
    def is_paused(self) -> bool:
        return not self._pause_event.is_set()

    def _may_process(self) -> bool:
        self._pause_event.wait()
        return not self._cancel_event.is_set()

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _process_file(
        self,
        file_path: Path,
        root: Path,
        output_folder: Path,
        emit: Callable[[str, str], None],
    ) -> bool:
        if not self._may_process():
            return False
        emit("INFO", f"Processing: {file_path.name}")

        route = self._category_route(file_path, root)
        if route is None:
            emit("INFO", "  → Skipped (excluded extension or unselected category).")
            return True
        category, category_folder = route

        # ── 5. Semantic keyword matching ──────────────────────────────────
        dest_folder = output_folder / category_folder
        matched_keyword: Optional[str] = None

        if self._query_vectors is not None and is_supported(file_path):
            try:
                # ── Smart extraction: filename → start/end snippet → first 500 chars ──
                # Step 1: Try filename alone first (fast, zero extraction cost)
                stem_text = file_path.stem.replace("_", " ").replace("-", " ")
                stem_keywords = extract_phrases(stem_text)
                best_idx = compute_similarity(
                    stem_keywords, self._query_vectors, self.config.similarity_threshold
                ) if stem_keywords else None

                if best_idx is not None:
                    matched_keyword = self._query_keywords[best_idx]
                    emit("INFO", f"  → Keyword match (filename): '{matched_keyword}'")
                else:
                    # Step 2 & 3: Extract text → build sample (start+end) → match
                    raw_text = extract_text(file_path)
                    validate_text(raw_text, min_words=self.config.min_word_count)
                    sample_text = build_match_text(file_path, raw_text)
                    keywords = extract_phrases(sample_text)
                    best_idx = compute_similarity(
                        keywords, self._query_vectors, self.config.similarity_threshold
                    )
                    if best_idx is not None:
                        matched_keyword = self._query_keywords[best_idx]
                        emit("INFO", f"  → Keyword match (content sample): '{matched_keyword}'")
                    else:
                        emit("INFO", "  → No keyword match above threshold.")

                if matched_keyword and Path(matched_keyword).name == matched_keyword and matched_keyword != "..":
                    # Query-matched folder lives at OUTPUT root, not inside category
                    dest_folder = output_folder / matched_keyword
                else:
                    matched_keyword = None

            except Exception as exc:
                emit("WARNING", f"  Text extraction/matching skipped for '{file_path.name}': {exc}")

        # ── 6. Move the file ──────────────────────────────────────────────
        if not self._may_process():
            return False
        try:
            if not dest_folder.resolve().is_relative_to(output_folder):
                raise ValueError(f"Destination escapes output folder: {dest_folder}")
            dest = safe_copy_then_delete(file_path, dest_folder)
            self._update_registry(file_path, dest, matched_keyword or category)
            emit("INFO", f"  ✓ → {dest.relative_to(output_folder)}")
        except Exception as exc:
            emit("ERROR", f"  ✗ Could not move '{file_path.name}': {exc}")
        return True

    # ---- Empty-directory cleanup ─────────────────────────────────────────

    def _cleanup_empty_dirs(self, folders: List[str], output: Path) -> int:
        """
        Recursively remove empty directories inside each of *folders*.

        Walks bottom-up so nested empty directories are removed before
        their parents.  The root scan folder itself is never deleted.

        Returns the number of directories removed.
        """
        removed = 0
        roots = {Path(folder).resolve() for folder in folders}
        for root in roots:
            if not root.is_dir() or root.is_relative_to(output):
                continue
            for dirpath, dirnames, filenames in os.walk(root, topdown=False):
                if self._cancel_event.is_set():
                    return removed
                dp = Path(dirpath)
                try:
                    resolved = dp.resolve()
                    if resolved in roots or resolved.is_relative_to(output) or not resolved.is_relative_to(root):
                        continue
                    if not any(dp.iterdir()):
                        dp.rmdir()
                        removed += 1
                        logger.debug("Removed empty dir: %s", dp)
                except Exception as exc:
                    logger.debug("Could not remove dir '%s': %s", dp, exc)
        return removed

    # ---- Registry --------------------------------------------------------

    def _update_registry(
        self, src: Path, dest: Path, category: str
    ) -> None:
        """Upsert a file record in the registry DataFrame."""
        row = {
            "original_path": str(src),
            "current_path":  str(dest),
            "file_name":     dest.name,
            "file_type":     dest.suffix.lower(),
            "category":      category,
        }
        with self._registry_lock:
            mask = self._registry["original_path"] == str(src)
            if mask.any():
                for key, val in row.items():
                    self._registry.loc[mask, key] = val
            else:
                self._registry = pd.concat(
                    [self._registry, pd.DataFrame([row])],
                    ignore_index=True,
                )

    def _load_registry(self) -> pd.DataFrame:
        """Load the pickle registry, or return an empty DataFrame."""
        if self._db_path.exists():
            try:
                with open(self._db_path, "rb") as f:
                    data = pickle.load(f)
                if isinstance(data, pd.DataFrame):
                    logger.info("Registry loaded: %d records from '%s'.", len(data), self._db_path)
                    return data
            except Exception as exc:
                logger.warning("Could not load registry from '%s': %s — starting fresh.", self._db_path, exc)

        return pd.DataFrame(
            columns=["original_path", "current_path", "file_name", "file_type", "category"]
        )

    def _save_registry(self) -> None:
        """Persist the registry DataFrame to disk."""
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(self._db_path, "wb") as f:
                pickle.dump(self._registry, f)
            logger.debug("Registry saved: %d records → '%s'.", len(self._registry), self._db_path)
        except Exception as exc:
            logger.error("Failed to save registry: %s", exc)
