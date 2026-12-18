"""Offline, inert UTF-8 document previews. No I/O, publishing or model calls."""

import re
from array import array
from bisect import bisect_left
from collections.abc import Iterator
from dataclasses import dataclass, field
from hashlib import sha256
from itertools import accumulate
from time import monotonic

MAX_BYTES = 2 * 1024 * 1024
MAX_CHARS = 400
MAX_OVERLAP = 60
MAX_CHUNKS = 1_000
TIME_LIMIT = 10
PARSER_VERSION = "text-v2"
STRUCTURED_RULES = {"pdf": "pdf-v1", "docx": "docx-v1"}

_BINARY = (
    b"%PDF-",
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"PK\x07\x08",
    b"GIF87a",
    b"GIF89a",
    b"Rar!\x1a",
    b"\x7fELF",
    b"\x1f\x8b",
    b"\x89PNG",
    b"BZh",
    b"7z\xbc\xaf",
)
_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_END = re.compile(r"[。！？!?；;\n]|\.(?=\s)")


class DocumentError(ValueError):
    """A fixed code suitable for a caller that must not echo input."""


@dataclass(frozen=True)
class Span:
    """Zero-based, half-open intervals. Source coordinates count the original BOM."""

    start: int
    end: int
    source_start: int
    source_end: int
    byte_start: int
    byte_end: int


@dataclass(frozen=True)
class Source:
    text: str = field(repr=False)
    _bom: int
    _crlf: array = field(repr=False)
    _utf8: array = field(repr=False)

    def locate(self, start: int, end: int) -> Span:
        if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(self.text):
            raise DocumentError("invalid_range")
        # Each CRLF strictly before a boundary adds one original character and byte.
        left = bisect_left(self._crlf, start)
        right = bisect_left(self._crlf, end)
        return Span(
            start,
            end,
            start + self._bom + left,
            end + self._bom + right,
            self._utf8[start] + left,
            self._utf8[end] + right,
        )


@dataclass(frozen=True)
class ExtractedSource:
    """Normalized text view of a binary original. Source offsets are extracted-text offsets."""

    text: str = field(repr=False)
    _utf8: array = field(repr=False)

    def locate(self, start: int, end: int) -> Span:
        if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(self.text):
            raise DocumentError("invalid_range")
        return Span(start, end, start, end, self._utf8[start], self._utf8[end])


@dataclass(frozen=True)
class Block:
    """One extracted paragraph-like unit and its original PDF/DOCX coordinates."""

    kind: str
    level: int
    span: Span
    location: dict[str, int | str]


@dataclass(frozen=True)
class Paragraph:
    number: int
    span: Span
    level: int
    headings: tuple[str, ...]
    location: dict[str, int | str] | None = None


@dataclass(frozen=True)
class Chunk:
    ordinal: int
    chunk_id: str
    headings: tuple[str, ...]
    first_paragraph: int
    last_paragraph: int
    span: Span
    text: str = field(repr=False)
    text_sha256: str


@dataclass(frozen=True)
class DocumentPreview:
    filename: str
    raw_sha256: str
    version_key: str
    rule: str
    source: Source | ExtractedSource
    paragraphs: tuple[Paragraph, ...]
    chunks: tuple[Chunk, ...]
    blocks: tuple[Block, ...] = ()


def _check_time(deadline: float) -> None:
    if monotonic() >= deadline:
        raise DocumentError("parse_timeout")


def _format(filename: str) -> str:
    if (
        not isinstance(filename, str)
        or not filename.isprintable()
        or len(filename.encode()) > 255
        or filename.strip() != filename
        or filename.startswith(".")
        or re.search(r'[/\\:*?"<>|]', filename)
    ):
        raise DocumentError("invalid_filename")
    stem, _, extension = filename.rpartition(".")
    if not stem or extension.lower() not in ("md", "txt", "pdf", "docx"):
        raise DocumentError("unsupported_format")
    return extension.lower()


def _source(raw: bytes) -> Source:
    if not isinstance(raw, bytes):
        raise DocumentError("invalid_bytes")
    if len(raw) > MAX_BYTES:
        raise DocumentError("too_large")
    if raw.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(_BINARY) or raw[257:263] in (
        b"ustar\x00",
        b"ustar ",
    ):
        raise DocumentError("binary_content")
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise DocumentError("invalid_utf8") from None
    if _CONTROLS.search(decoded):
        raise DocumentError("binary_content")
    bom = int(decoded.startswith("\ufeff"))
    body = decoded[bom:]
    if not body.strip():
        raise DocumentError("empty_document")
    crlf = array("I", (m.start() - i for i, m in enumerate(re.finditer("\r\n", body))))
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    # Compact prefix lengths avoid re-encoding the whole prefix for each lookup.
    utf8 = array("I", accumulate((len(c.encode()) for c in text), initial=3 * bom))
    return Source(text, bom, crlf, utf8)


def _heading(line: str, fmt: str) -> tuple[int, str] | None:
    if fmt == "md":
        match = re.fullmatch(r" {0,3}(#{1,6})[ \t]+(.+)", line)
        if match and match[2].strip():
            return len(match[1]), match[2].strip()
    else:
        title = line.strip()
        if re.fullmatch(r"《[^》]+》(?:（[^）]+）)?", title):
            return 1, title
        if re.fullmatch(r"【[^】]+】", title):
            return 2, title[1:-1]
    return None


def _paragraphs(source: Source, fmt: str, deadline: float) -> Iterator[Paragraph]:
    titles: list[tuple[int, str]] = []
    number = 1
    start = end = 0
    fence = ""
    for line in re.finditer(r"[^\n]+", source.text):
        _check_time(deadline)
        if line[0].isspace():
            continue
        # A heading-looking example in a fenced block has no effect on the title path.
        marker = re.match(r" {0,3}(`{3,}|~{3,})", line[0]) if fmt == "md" else None
        if marker:
            run = marker[1]
            tail = line[0][marker.end() :]
            if fence:
                if run.startswith(fence) and not tail.strip():
                    fence = ""
            elif run.startswith("~") or "`" not in tail:
                fence = run
        heading = None if fence else _heading(line[0], fmt)
        if start < end and (heading or line.start() != end + 1):
            yield Paragraph(number, source.locate(start, end), 0, tuple(t for _, t in titles))
            number += 1
            start = end
        if heading:
            if len(line[0]) > MAX_CHARS:
                raise DocumentError("heading_too_long")
            while titles and titles[-1][0] >= heading[0]:
                titles.pop()
            titles.append(heading)
            yield Paragraph(
                number, source.locate(*line.span()), heading[0], tuple(t for _, t in titles)
            )
            number += 1
        else:
            if start == end:
                start = line.start()
            end = line.end()
    if start < end:
        yield Paragraph(number, source.locate(start, end), 0, tuple(t for _, t in titles))


def _windows(text: str, start: int, end: int, overlap: int) -> Iterator[tuple[int, int]]:
    while end - start > MAX_CHARS:
        limit = start + MAX_CHARS
        # Ignore boundaries in the repeated prefix. Every window adds new text.
        # A final period may inspect the next character but never extend the window.
        matches = _END.finditer(text, start + overlap, limit + 1)
        cut = max((m.end() for m in matches if m.end() <= limit), default=limit)
        yield start, cut
        start = cut - overlap
    yield start, end


def _chunk_paragraphs(
    source: Source | ExtractedSource,
    paragraphs: tuple[Paragraph, ...] | list[Paragraph],
    version: str,
    rule: str,
    overlap: int,
    deadline: float,
) -> tuple[Chunk, ...]:
    chunks: list[Chunk] = []

    def emit(first: Paragraph, last: Paragraph) -> None:
        for start, end in _windows(source.text, first.span.start, last.span.end, overlap):
            _check_time(deadline)
            text = source.text[start:end]
            if text.isspace():
                continue
            if len(chunks) >= MAX_CHUNKS:
                raise DocumentError("too_many_chunks")
            ordinal = len(chunks) + 1
            checksum = sha256(text.encode()).hexdigest()
            chunk_id = sha256(f"{version}:{rule}:{ordinal}:{checksum}".encode()).hexdigest()
            chunks.append(
                Chunk(
                    ordinal,
                    chunk_id,
                    first.headings,
                    first.number,
                    last.number,
                    source.locate(start, end),
                    text,
                    checksum,
                )
            )

    # Keep fitting paragraphs together. Only an oversized single paragraph needs windows.
    kept: list[Paragraph] = []
    first = None
    for paragraph in paragraphs:
        if first and (paragraph.level or paragraph.span.end - first.span.start > MAX_CHARS):
            previous = kept[-1]
            # Move a condition with its explicit exception when both fit a fresh chunk.
            if (
                first is not previous
                and not previous.level
                and not paragraph.level
                and paragraph.span.end - previous.span.start <= MAX_CHARS
                and source.text.startswith(("例外：", "例外:", "Exception:"), paragraph.span.start)
            ):
                emit(first, kept[-2])
                first = previous
            else:
                emit(first, previous)
                first = None
        if first is None:
            first = paragraph
        kept.append(paragraph)
    if first is None:
        raise DocumentError("empty_document")
    emit(first, kept[-1])
    _check_time(deadline)
    return tuple(chunks)


def _structured_preview(
    filename: str, raw: bytes, fmt: str, digest: str, overlap: int, deadline: float
) -> DocumentPreview:
    from .structured_documents import extract_structured

    if not isinstance(raw, bytes):
        raise DocumentError("invalid_bytes")
    if len(raw) > MAX_BYTES:
        raise DocumentError("too_large")
    extracted = extract_structured(fmt, raw, deadline)
    _check_time(deadline)
    source = ExtractedSource(
        extracted.text,
        array("I", accumulate((len(c.encode()) for c in extracted.text), initial=0)),
    )
    titles: list[tuple[int, str]] = []
    paragraphs: list[Paragraph] = []
    blocks: list[Block] = []
    for number, item in enumerate(extracted.blocks, 1):
        span = source.locate(item.start, item.end)
        if item.kind == "heading" and item.level:
            while titles and titles[-1][0] >= item.level:
                titles.pop()
            titles.append((item.level, extracted.text[item.start : item.end]))
            headings = tuple(title for _, title in titles)
            level = item.level
        else:
            headings = tuple(title for _, title in titles)
            level = 0
        paragraphs.append(Paragraph(number, span, level, headings, item.location))
        blocks.append(Block(item.kind, item.level, span, item.location))
    version = f"{fmt}:{digest}"
    rule = f"{STRUCTURED_RULES[fmt]}:{MAX_CHARS}:{overlap}"
    chunks = _chunk_paragraphs(source, paragraphs, version, rule, overlap, deadline)
    return DocumentPreview(
        filename,
        digest,
        version,
        rule,
        source,
        tuple(paragraphs),
        chunks,
        tuple(blocks),
    )


def parse_document(filename: str, raw: bytes, *, overlap: int = MAX_OVERLAP) -> DocumentPreview:
    """Parse one filename and byte string. IDs identify previews, never access rights."""
    deadline = monotonic() + TIME_LIMIT
    fmt = _format(filename)
    if type(overlap) is not int or not 0 <= overlap <= MAX_OVERLAP:
        raise DocumentError("invalid_overlap")
    digest = sha256(raw).hexdigest() if isinstance(raw, bytes) else ""
    if fmt in STRUCTURED_RULES:
        return _structured_preview(filename, raw, fmt, digest, overlap, deadline)
    source = _source(raw)
    _check_time(deadline)
    digest = sha256(raw).hexdigest()
    version = f"{fmt}:{digest}"
    rule = f"{PARSER_VERSION}:{MAX_CHARS}:{overlap}"
    paragraphs = list(_paragraphs(source, fmt, deadline))
    chunks = _chunk_paragraphs(source, paragraphs, version, rule, overlap, deadline)
    return DocumentPreview(filename, digest, version, rule, source, tuple(paragraphs), chunks)
