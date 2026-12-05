"""PDF → text and metadata for Web Read (papers, filings, manuals, documentation).

Text comes from the PDF's own text layer (pypdf), page by page; nothing is OCRed, so a scanned PDF
with no text layer is refused for free (`no_readable_content`), like a JavaScript-only page.
Bounded so one document can't take the service down: at most MAX_PAGES pages are read, every
decompression filter is capped at DECOMPRESS_MAX bytes of output, and at most PARSE_SLOTS parses
run at once (in threads, each with a time limit).
"""

from __future__ import annotations

import asyncio
import io
import re
import threading
import time
from datetime import datetime
from typing import Any

import pypdf

MAX_PAGES = 50
DECOMPRESS_MAX = 20_000_000  # bytes of output per stream (pypdf's default is 75 MB)
PARSE_TIMEOUT_S = 20.0
PARSE_SLOTS = 2
# Decoded drawing instructions one page may make the parser walk, embedded drawings counted each
# time they are drawn. Parse time grows faster than this size and cannot be interrupted inside a
# page; real pages measured up to about 1 MB. A page over it is skipped, with a note.
PAGE_WORK_MAX = 2_000_000

# pypdf 7 limits are set through its Configuration (the old module constants raise there).
_LIMITS = ("maximum_declared_stream_length", "array_based_stream_maximum_output_length",
           "jbig2_maximum_output_length", "lzw_maximum_output_length",
           "run_length_maximum_output_length", "zlib_maximum_output_length",
           "brotli_maximum_output_length", "image_maximum_buffer_size")  # fmt: skip
_config = pypdf.get_configuration()
pypdf.overwrite_configuration(type(_config)(**{
    **{k: getattr(_config, k) for k in _config.__dataclass_fields__},
    **{k: min(getattr(_config, k), DECOMPRESS_MAX) for k in _LIMITS if hasattr(_config, k)},
    "disable_legacy_handling": True,
}))  # fmt: skip

_slots = threading.BoundedSemaphore(PARSE_SLOTS)


class Unreadable(Exception):
    """The bytes aren't a PDF we can read (broken, encrypted, or over a limit)."""


_DRAW = re.compile(rb"/([^\s/\[\]()<>{}%]+)\s+Do\b")


def _work(data: bytes, resources: Any, limit: int, seen: dict[int, int], depth: int = 0) -> int:
    """Bytes the parser would walk for `data`: itself plus each embedded drawing (form) times the
    number of times it is drawn, nested ones included. Stops counting once past `limit`."""
    total = len(data)
    if total > limit or depth > 10:
        return limit + 1
    try:
        forms = resources.get_object().get("/XObject") if resources is not None else None
        forms = forms.get_object() if forms is not None else {}
    except Exception:  # noqa: BLE001 - broken resources draw nothing
        forms = {}
    for name, count in _counts(data).items():
        ref = forms.get("/" + name)
        if ref is None:
            continue
        form = ref.get_object()
        if form.get("/Subtype") != "/Form":
            continue
        key = id(form)
        if key not in seen:
            seen[key] = limit + 1  # a form that draws itself counts as too much
            seen[key] = _work(form.get_data(), form.get("/Resources"), limit, seen, depth + 1)
        total += count * seen[key]
        if total > limit:
            return limit + 1
    return total


def _counts(data: bytes) -> dict[str, int]:
    counts: dict[str, int] = {}
    for match in _DRAW.finditer(data):
        name = match.group(1).decode("latin-1")
        counts[name] = counts.get(name, 0) + 1
    return counts


def _page_work(page: Any, limit: int) -> int:
    """`_work` for one page. A page whose structure this can't follow counts as 0, so it is read
    as before; a stream over the decompression limit still raises, as extracting it would."""
    try:
        contents = page.get("/Contents")
        if contents is None:
            return 0
        contents = contents.get_object()
        streams = contents if isinstance(contents, list) else [contents]
        data = b""
        for stream in streams:
            data += stream.get_object().get_data() + b"\n"
            if len(data) > limit:
                return limit + 1
        return _work(data, page.get("/Resources"), limit, {})
    except (AttributeError, KeyError, TypeError, ValueError):
        return 0


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat().replace("+00:00", "Z")
    return None


def _clean(value: Any, limit: int = 1000) -> str | None:
    if not isinstance(value, str):
        return None
    value = re.sub(r"\s+", " ", value).strip()
    return value[:limit] or None


def parse(
    body: bytes, max_pages: int = MAX_PAGES, deadline: float | None = None
) -> tuple[str, str, dict[str, Any]]:
    """(title, text, metadata fields) of a PDF. Raises Unreadable, also once `deadline` (a
    `time.monotonic()` value) has passed: checked between pages, so an abandoned parse stops."""
    try:
        reader = pypdf.PdfReader(io.BytesIO(body))
        if reader.is_encrypted and not reader.decrypt(""):
            raise Unreadable("encrypted")
        total = len(reader.pages)
        texts, skipped = [], 0
        for page in reader.pages[:max_pages]:
            if deadline is not None and time.monotonic() > deadline:
                raise Unreadable("timeout")
            if _page_work(page, PAGE_WORK_MAX) > PAGE_WORK_MAX:
                skipped += 1
                continue
            text = (page.extract_text() or "").strip()
            if text:
                texts.append(text)
        info = reader.metadata
    except Unreadable:
        raise
    except Exception as exc:  # noqa: BLE001 - any parser failure is a free refusal
        raise Unreadable(type(exc).__name__) from exc
    content = "\n\n".join(texts)
    if content and skipped:
        content += f"\n\n[{skipped} page(s) with too much drawing content were not read.]"
    if content and total > max_pages:
        content += f"\n\n[Only the first {max_pages} of {total} pages were read.]"
    first_line = next((ln.strip() for ln in content.splitlines() if ln.strip()), "")
    title = _clean(getattr(info, "title", None), 300) or _clean(first_line, 200) or ""
    author = _clean(getattr(info, "author", None), 300)
    fields: dict[str, Any] = {
        "description": _clean(getattr(info, "subject", None)),
        "authors": [author] if author else [],
        "published_at": _iso(getattr(info, "creation_date", None)),
        "modified_at": _iso(getattr(info, "modification_date", None)),
        "type": "PDF",
    }
    return title, content, fields


async def parse_async(body: bytes) -> tuple[str, str, dict[str, Any]]:
    """`parse` in a worker thread, at most PARSE_SLOTS at once, within PARSE_TIMEOUT_S * 2. A
    parse nobody waits for any more stops at its next page, instead of holding a slot and memory."""
    deadline = time.monotonic() + PARSE_TIMEOUT_S * 2

    def run() -> tuple[str, str, dict[str, Any]]:
        if not _slots.acquire(timeout=PARSE_TIMEOUT_S):
            raise Unreadable("busy")
        try:
            return parse(body, deadline=deadline)
        finally:
            _slots.release()

    try:
        return await asyncio.wait_for(asyncio.to_thread(run), PARSE_TIMEOUT_S * 2)
    except TimeoutError as exc:
        raise Unreadable("timeout") from exc
