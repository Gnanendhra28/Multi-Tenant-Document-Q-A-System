import codecs
import csv
from dataclasses import dataclass, field
from io import BytesIO, StringIO, TextIOWrapper
from itertools import islice
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Literal, Protocol
from uuid import UUID, uuid5
import zipfile
import zlib

try:
    from docx import Document as DocxDocument
    from docx.table import Table as DocxTable
except ImportError:  # pragma: no cover
    DocxDocument = None  # type: ignore[assignment]
    DocxTable = None  # type: ignore[misc, assignment]
try:
    from lxml.etree import XMLSyntaxError
except ImportError:  # pragma: no cover
    class XMLSyntaxError(Exception):  # type: ignore[no-redef]
        pass
try:
    from pptx import Presentation as PptxPresentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE
except ImportError:  # pragma: no cover
    PptxPresentation = None  # type: ignore[assignment]
    MSO_SHAPE_TYPE = None  # type: ignore[misc, assignment]
from app.events import event
from pypdf import PdfReader

_OOXML_ZIP_MAGIC = b"PK\x03\x04"
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_MAX_ARCHIVE_ENTRIES = 2000
_MAX_ARCHIVE_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
_MAX_ARCHIVE_COMPRESSION_RATIO = 100.0
_MAX_SLIDES = 500
_CSV_DELIMITERS = (",", ";", "\t", "|")
_CSV_DELIMITER_NAMES = {",": "comma", ";": "semicolon", "\t": "tab", "|": "pipe"}
_CSV_PAGE_CHAR_TARGET = 800
_DATA_CELL_RE = re.compile(
    r"^(?:[+-]?\$?\d[\d,]*(?:\.\d+)?%?"
    r"|\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[T ]\d{1,2}:\d{2}(?::\d{2})?)?"
    r"|[A-Za-z]{1,12}[-_]\d+[A-Za-z0-9-]*"
    r"|\S+@\S+\.\S+"
    r"|true|false|yes|no)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DocumentFormatSpec:
    """Authoritative format contract shared by upload API, validation, and worker dispatch."""

    format_id: str
    extension: str
    canonical_mime: str
    accepted_mimes: tuple[str, ...]
    validation_mode: Literal["text_utf8", "pdf_signature", "ooxml_package", "csv_text"]


DOCUMENT_FORMAT_REGISTRY: tuple[DocumentFormatSpec, ...] = (
    DocumentFormatSpec(
        format_id="txt",
        extension=".txt",
        canonical_mime="text/plain",
        accepted_mimes=("text/plain",),
        validation_mode="text_utf8",
    ),
    DocumentFormatSpec(
        format_id="pdf",
        extension=".pdf",
        canonical_mime="application/pdf",
        accepted_mimes=("application/pdf",),
        validation_mode="pdf_signature",
    ),
    DocumentFormatSpec(
        format_id="docx",
        extension=".docx",
        canonical_mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        accepted_mimes=("application/vnd.openxmlformats-officedocument.wordprocessingml.document",),
        validation_mode="ooxml_package",
    ),
    DocumentFormatSpec(
        format_id="pptx",
        extension=".pptx",
        canonical_mime="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        accepted_mimes=("application/vnd.openxmlformats-officedocument.presentationml.presentation",),
        validation_mode="ooxml_package",
    ),
    DocumentFormatSpec(
        format_id="csv",
        extension=".csv",
        canonical_mime="text/csv",
        accepted_mimes=(
            "text/csv",
            "application/csv",
            "application/vnd.ms-excel",
            "application/x-csv",
            "text/comma-separated-values",
            "text/plain",
        ),
        validation_mode="csv_text",
    ),
)

SUPPORTED_FORMATS_BY_EXT: dict[str, DocumentFormatSpec] = {
    spec.extension: spec for spec in DOCUMENT_FORMAT_REGISTRY
}

FORMAT_MIMES: dict[str, tuple[str, ...]] = {
    spec.extension: spec.accepted_mimes for spec in DOCUMENT_FORMAT_REGISTRY
}

SUPPORTED_EXTENSIONS: tuple[str, ...] = tuple(spec.extension for spec in DOCUMENT_FORMAT_REGISTRY)

SUPPORTED_UPLOAD_MIMES: tuple[str, ...] = tuple(
    dict.fromkeys(mime for spec in DOCUMENT_FORMAT_REGISTRY for mime in spec.accepted_mimes)
)


def normalize_media_type(mime: str) -> str:
    return (mime or "").partition(";")[0].strip().lower()


def validate_upload_request(name: str, mime: str, size: int, max_bytes: int) -> tuple[DocumentFormatSpec, str]:
    """Validate upload metadata against the single authoritative format contract."""
    if size > max_bytes:
        raise PipelineError(413, "Upload exceeds limit", code="FILE_TOO_LARGE", stage="validation")
    if size <= 0:
        raise PipelineError(422, "Empty upload", code="INVALID_FILE_CONTENT", stage="validation")
    if "/" in name or "\\" in name or any(ord(c) < 32 for c in name):
        raise PipelineError(422, "Invalid filename", code="INVALID_FILE_CONTENT", stage="validation")
    clean_mime = normalize_media_type(mime)
    ext = Path(name).suffix.lower()
    spec = SUPPORTED_FORMATS_BY_EXT.get(ext)
    if spec is None or clean_mime not in spec.accepted_mimes:
        raise PipelineError(
            415,
            "Unsupported filename and media type combination",
            code="UNSUPPORTED_FILE_TYPE",
            stage="validation",
        )
    return spec, clean_mime


def _clean_inline(text: str) -> str:
    """Collapse internal whitespace runs into single spaces."""
    return re.sub(r"[ \t\r\n]+", " ", text).strip()


def _format_table_rows(raw_rows: list[list[str]]) -> str:
    """Format tabular rows into header-paired structured text without inventing columns."""
    rows = [row for row in raw_rows if any(cell for cell in row)]
    if not rows:
        return ""
    header = rows[0]
    use_header = len(rows) >= 2 and any(header) and all(len(r) == len(header) for r in rows[1:])
    if not use_header:
        return "\n".join(" | ".join(cell for cell in row if cell) for row in rows if any(row))
    lines: list[str] = []
    for row_idx, row in enumerate(rows[1:], 1):
        parts = [f"{col}={val}" if col else val for col, val in zip(header, row) if col or val]
        if parts:
            lines.append(f"Table Row {row_idx}: " + "; ".join(parts))
    return "\n".join(lines)


def _extract_core_metadata(props) -> dict[str, str]:
    """Extract normalized non-empty core Office document metadata fields."""
    metadata: dict[str, str] = {}
    for key in ("title", "author", "subject", "keywords"):
        val = _clean_inline(str(getattr(props, key, "") or ""))
        if val:
            metadata[key] = val[:2048]
    return metadata


def _validate_ooxml_archive(data: bytes, *, required_member: str, format_label: str) -> None:
    """Validate ZIP structure, path safety, bomb bounds, and required OOXML package parts."""
    if data.startswith(_OLE2_MAGIC):
        raise PipelineError(
            422,
            f"Encrypted or legacy {format_label} format is not supported",
            code="INVALID_FILE_CONTENT",
            stage="validation",
        )
    if not data.startswith(_OOXML_ZIP_MAGIC):
        raise PipelineError(
            422,
            f"Invalid {format_label} file signature",
            code="INVALID_FILE_CONTENT",
            stage="validation",
        )
    try:
        with zipfile.ZipFile(BytesIO(data), "r") as zf:
            infos = zf.infolist()
            if not infos or len(infos) > _MAX_ARCHIVE_ENTRIES:
                raise PipelineError(
                    422,
                    f"{format_label} archive exceeds entry limit",
                    code="INVALID_FILE_CONTENT",
                    stage="validation",
                )
            names: set[str] = set()
            total_actual = 0
            for info in infos:
                name = info.filename
                if (
                    not name
                    or "\\" in name
                    or name.startswith("/")
                    or "\x00" in name
                    or any(part == ".." for part in name.split("/"))
                    or ":" in name.split("/")[0]
                ):
                    raise PipelineError(
                        422,
                        f"Unsafe path in {format_label} archive",
                        code="INVALID_FILE_CONTENT",
                        stage="validation",
                    )
                if info.flag_bits & 0x1:
                    raise PipelineError(
                        422,
                        f"Encrypted {format_label} archive is not supported",
                        code="INVALID_FILE_CONTENT",
                        stage="validation",
                    )
                if info.file_size > _MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                    raise PipelineError(
                        422,
                        f"{format_label} archive exceeds uncompressed size limit",
                        code="FILE_TOO_LARGE",
                        stage="validation",
                    )
                if (
                    info.compress_size > 0
                    and info.file_size > 1_048_576
                    and (info.file_size / info.compress_size) > _MAX_ARCHIVE_COMPRESSION_RATIO
                ):
                    raise PipelineError(
                        422,
                        f"Suspicious compression ratio in {format_label} archive",
                        code="INVALID_FILE_CONTENT",
                        stage="validation",
                    )
                names.add(name)
                if info.is_dir():
                    continue
                with zf.open(info, "r") as member:
                    while True:
                        chunk = member.read(65536)
                        if not chunk:
                            break
                        total_actual += len(chunk)
                        if total_actual > _MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                            raise PipelineError(
                                422,
                                f"{format_label} archive exceeds uncompressed size limit",
                                code="FILE_TOO_LARGE",
                                stage="validation",
                            )
            if "[Content_Types].xml" not in names or required_member not in names:
                raise PipelineError(
                    422,
                    f"Invalid {format_label} package structure",
                    code="INVALID_FILE_CONTENT",
                    stage="validation",
                )
    except PipelineError:
        raise
    except (zipfile.BadZipFile, RuntimeError, zlib.error, OSError) as exc:
        raise PipelineError(
            422,
            f"Malformed or encrypted {format_label} archive",
            code="INVALID_FILE_CONTENT",
            stage="validation",
        ) from exc


class PipelineError(Exception):
    def __init__(
        self,
        status,
        message,
        *,
        code: str | None = None,
        stage: str | None = None,
        extra: dict | None = None,
    ):
        self.status = status
        self.code = code or {
            404: "NOT_FOUND",
            409: "DUPLICATE_DOCUMENT",
            413: "FILE_TOO_LARGE",
            415: "UNSUPPORTED_FILE_TYPE",
            422: "INVALID_FILE_CONTENT",
        }.get(status, f"PIPELINE_ERROR_{status}")
        self.stage = stage or ("validation" if status in (413, 415) else "extraction")
        self.extra = dict(extra) if extra else None
        super().__init__(message)


@dataclass
class Source:
    pages: list[str]
    metadata: dict[str, str] = field(default_factory=dict)


class DocumentLoader(Protocol):
    def load(self, name: str, mime: str, data: bytes) -> Source: ...


class TextExtractor(Protocol):
    def extract(self, data: bytes) -> Source: ...


class TextNormalizer(Protocol):
    def normalize(self, text: str) -> str: ...


class Normalizer:
    def normalize(self, text):
        return text.replace("\r\n", "\n").replace("\r", "\n")


class PlainText:
    def extract(self, data):
        if len(data) >= 2 and len(data) % 2 == 0 and data.startswith((b"\xff\xfe", b"\xfe\xff")):
            try:
                text = data.decode("utf-16")
            except UnicodeError as exc:
                raise PipelineError(422, "Invalid UTF-16 text", code="INVALID_FILE_CONTENT", stage="validation") from exc
        else:
            try:
                text = data.decode("utf-8-sig")
            except UnicodeError as exc:
                raise PipelineError(422, "Expected UTF-8 text", code="INVALID_FILE_CONTENT", stage="validation") from exc
        if any(ord(c) < 32 and c not in "\t\r\n\f" for c in text):
            raise PipelineError(422, "Binary content in text file", code="INVALID_FILE_CONTENT", stage="validation")
        return Source([text])


class PdfText:
    def __init__(self, max_chars):
        self.max_chars = max_chars

    def extract(self, data):
        if not data.startswith(b"%PDF-"):
            raise PipelineError(422, "Invalid PDF signature", code="INVALID_FILE_CONTENT", stage="validation")
        try:
            reader = PdfReader(BytesIO(data), strict=True)
            if reader.is_encrypted or len(reader.pages) > 250:
                raise PipelineError(422, "Encrypted PDF or page limit exceeded", code="INVALID_FILE_CONTENT", stage="validation")
            pages = []
            count = 0
            for page in reader.pages:
                text = page.extract_text() or ""
                count += len(text)
                if count > self.max_chars:
                    raise PipelineError(413, "Extracted text exceeds limit", code="FILE_TOO_LARGE", stage="extraction")
                pages.append(text)
            metadata = dict(reader.metadata) if reader.metadata else {}
            return Source(pages, {k[1:].lower(): str(metadata[k])[:2048]
                                  for k in ("/Title", "/Author", "/Subject", "/Creator") if k in metadata})
        except PipelineError:
            raise
        except Exception as exc:
            raise PipelineError(422, "Unable to extract PDF text", code="PARSER_EXECUTION_FAILED", stage="extraction") from exc


class IsolatedPdfText:
    def __init__(self, max_chars):
        self.max_chars = max_chars

    def extract(self, data):
        # Bound wall time and keep parser diagnostics out of request logs.
        try:
            result = subprocess.run(
                [sys.executable, "-m", "app.pdf_worker", str(self.max_chars)],
                input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20,
            )
        except subprocess.TimeoutExpired as exc:
            raise PipelineError(422, "PDF extraction timed out", code="PARSER_EXECUTION_FAILED", stage="extraction") from exc
        if result.returncode == 2:
            raise PipelineError(413, "Extracted text exceeds limit", code="FILE_TOO_LARGE", stage="extraction")
        if result.returncode:
            raise PipelineError(422, "Unable to extract PDF text", code="PARSER_EXECUTION_FAILED", stage="extraction")
        return Source(**json.loads(result.stdout))


class DocxText:
    """Extract ordered paragraphs, headings, and structured tables from DOCX files."""

    def __init__(self, max_chars: int):
        self.max_chars = max_chars

    def extract(self, data: bytes) -> Source:
        if DocxDocument is None or DocxTable is None:
            raise PipelineError(
                500,
                "DOCX parser dependency not installed",
                code="PARSER_NOT_REGISTERED",
                stage="parser_dispatch",
            )
        _validate_ooxml_archive(data, required_member="word/document.xml", format_label="DOCX")
        try:
            doc = DocxDocument(BytesIO(data))
            sections: list[list[str]] = [[]]
            total_chars = 0
            for block in doc.iter_inner_content():
                if isinstance(block, DocxTable):
                    raw_rows: list[list[str]] = []
                    for row in block.rows:
                        seen_tc: set[object] = set()
                        cells: list[str] = []
                        for cell in row.cells:
                            if cell._tc not in seen_tc:
                                seen_tc.add(cell._tc)
                                cells.append(_clean_inline(cell.text))
                        raw_rows.append(cells)
                    rendered = _format_table_rows(raw_rows)
                    is_major_heading = False
                else:
                    text = _clean_inline(block.text)
                    if not text:
                        continue
                    style_name = str(getattr(getattr(block, "style", None), "name", "") or "")
                    is_major_heading = style_name in ("Title", "Heading 1")
                    if style_name == "Title" or style_name.startswith("Heading 1"):
                        rendered = f"# {text}"
                    elif style_name.startswith("Heading 2"):
                        rendered = f"## {text}"
                    elif style_name.startswith("Heading"):
                        rendered = f"### {text}"
                    else:
                        rendered = text
                if not rendered:
                    continue
                total_chars += len(rendered)
                if total_chars > self.max_chars:
                    raise PipelineError(413, "Extracted text exceeds limit", code="FILE_TOO_LARGE", stage="extraction")
                if is_major_heading and sections[-1] and len(sections) < 250:
                    sections.append([])
                sections[-1].append(rendered)
            pages = ["\n\n".join(sec) for sec in sections if sec]
            if not pages:
                raise PipelineError(422, "DOCX contains no extractable text", code="EMPTY_EXTRACTION", stage="extraction")
            return Source(pages, _extract_core_metadata(doc.core_properties))
        except PipelineError:
            raise
        except (XMLSyntaxError, zipfile.BadZipFile, ValueError, KeyError, OSError) as exc:
            raise PipelineError(422, "Unable to extract DOCX text", code="PARSER_EXECUTION_FAILED", stage="extraction") from exc


def _collect_pptx_blocks(shape, seen_elements: set[object], title_el: object | None) -> list[str]:
    """Recursively extract non-duplicate shape text and tables from PPTX shapes."""
    el = shape._element
    if el in seen_elements or (title_el is not None and el == title_el):
        return []
    seen_elements.add(el)
    blocks: list[str] = []
    if (MSO_SHAPE_TYPE is not None and shape.shape_type == MSO_SHAPE_TYPE.GROUP) or hasattr(shape, "shapes"):
        for child in shape.shapes:
            blocks.extend(_collect_pptx_blocks(child, seen_elements, title_el))
        return blocks
    if getattr(shape, "has_table", False):
        raw_rows: list[list[str]] = []
        for row in shape.table.rows:
            seen_tc: set[object] = set()
            cells: list[str] = []
            for cell in row.cells:
                if cell._tc not in seen_tc:
                    seen_tc.add(cell._tc)
                    cells.append(_clean_inline(cell.text))
            raw_rows.append(cells)
        table_text = _format_table_rows(raw_rows)
        if table_text:
            blocks.append(table_text)
        return blocks
    if getattr(shape, "has_text_frame", False):
        lines = [_clean_inline(p.text) for p in shape.text_frame.paragraphs]
        cleaned = "\n".join(line for line in lines if line)
        if cleaned:
            blocks.append(cleaned)
    return blocks


class PptxText:
    """Extract ordered slides, titles, grouped shape text, and tables from PPTX files."""

    def __init__(self, max_chars: int):
        self.max_chars = max_chars

    def extract(self, data: bytes) -> Source:
        if PptxPresentation is None or MSO_SHAPE_TYPE is None:
            raise PipelineError(
                500,
                "PPTX parser dependency not installed",
                code="PARSER_NOT_REGISTERED",
                stage="parser_dispatch",
            )
        _validate_ooxml_archive(data, required_member="ppt/presentation.xml", format_label="PPTX")
        try:
            prs = PptxPresentation(BytesIO(data))
            if len(prs.slides) > _MAX_SLIDES:
                raise PipelineError(422, "PPTX slide limit exceeded", code="INVALID_FILE_CONTENT", stage="validation")
            pages: list[str] = []
            total_chars = 0
            for slide_num, slide in enumerate(prs.slides, 1):
                title_shape = getattr(slide.shapes, "title", None)
                title_text = ""
                title_el: object | None = None
                if title_shape is not None and getattr(title_shape, "has_text_frame", False):
                    title_text = _clean_inline(title_shape.text_frame.text)
                    if title_text:
                        title_el = title_shape._element
                seen_elements: set[object] = set()
                body_blocks: list[str] = []
                for shape in slide.shapes:
                    body_blocks.extend(_collect_pptx_blocks(shape, seen_elements, title_el))
                if not title_text and not body_blocks:
                    # Preserve 1-based slide indices for downstream page citations.
                    pages.append("")
                    continue
                header = f"Slide {slide_num}: {title_text}" if title_text else f"Slide {slide_num}"
                slide_text = "\n\n".join([header, *body_blocks])
                total_chars += len(slide_text)
                if total_chars > self.max_chars:
                    raise PipelineError(413, "Extracted text exceeds limit", code="FILE_TOO_LARGE", stage="extraction")
                pages.append(slide_text)
            if not any(page.strip() for page in pages):
                raise PipelineError(422, "PPTX contains no extractable text", code="EMPTY_EXTRACTION", stage="extraction")
            return Source(pages, _extract_core_metadata(prs.core_properties))
        except PipelineError:
            raise
        except (XMLSyntaxError, zipfile.BadZipFile, ValueError, KeyError, OSError) as exc:
            raise PipelineError(422, "Unable to extract PPTX text", code="PARSER_EXECUTION_FAILED", stage="extraction") from exc


def _validate_csv_stream_and_sample(data: bytes) -> str:
    """Stream-validate UTF-8 encoding, control characters, and RFC 4180 quote parity."""
    decoder = codecs.getincrementaldecoder("utf-8-sig")("strict")
    in_quotes = False
    sample_parts: list[str] = []
    sample_len = 0
    mv = memoryview(data)
    try:
        for offset in range(0, len(mv), 65536):
            text_chunk = decoder.decode(mv[offset : offset + 65536], final=False)
            if text_chunk:
                if any(ord(ch) < 32 and ch not in "\t\r\n" for ch in text_chunk):
                    raise PipelineError(422, "Binary content in CSV file", code="INVALID_FILE_CONTENT", stage="validation")
                if text_chunk.count('"') % 2:
                    in_quotes = not in_quotes
                if sample_len < 16384:
                    take = text_chunk[: 16384 - sample_len]
                    sample_parts.append(take)
                    sample_len += len(take)
        tail = decoder.decode(b"", final=True)
        if tail:
            if any(ord(ch) < 32 and ch not in "\t\r\n" for ch in tail):
                raise PipelineError(422, "Binary content in CSV file", code="INVALID_FILE_CONTENT", stage="validation")
            if tail.count('"') % 2:
                in_quotes = not in_quotes
            if sample_len < 16384:
                sample_parts.append(tail[: 16384 - sample_len])
    except UnicodeError as exc:
        raise PipelineError(422, "Expected UTF-8 CSV", code="INVALID_FILE_CONTENT", stage="validation") from exc
    if in_quotes:
        raise PipelineError(422, "Malformed CSV: unclosed quoted field", code="INVALID_FILE_CONTENT", stage="validation")
    return "".join(sample_parts)


def _detect_csv_delimiter(sample: str) -> str:
    """Detect delimiter from safe common candidates using parsed sample row consistency."""
    trimmed = sample.rsplit("\n", 1)[0] if len(sample) >= 16384 and "\n" in sample else sample
    best_delim = ","
    best_score = -1
    for idx, candidate in enumerate(_CSV_DELIMITERS):
        try:
            rows = [
                r
                for r in islice(csv.reader(StringIO(trimmed), delimiter=candidate, quotechar='"', doublequote=True), 30)
                if r and not (len(r) == 1 and r[0].strip() == "")
            ]
        except csv.Error:
            continue
        if not rows:
            continue
        widths = [len(r) for r in rows]
        width0 = widths[0]
        if width0 >= 2 and all(w == width0 for w in widths):
            score = width0 * 100 + (len(_CSV_DELIMITERS) - idx)
            if score > best_score:
                best_score = score
                best_delim = candidate
    return best_delim


def _looks_like_data_cell(value: str) -> bool:
    s = value.strip()
    return not s or bool(_DATA_CELL_RE.match(s))


def _looks_like_header_row(rows: list[list[str]]) -> bool:
    if len(rows) < 2:
        return False
    first = rows[0]
    cleaned = [c.strip() for c in first]
    if any(not c or len(c) > 80 or _looks_like_data_cell(c) or not any(ch.isalpha() for ch in c) for c in cleaned):
        return False
    if len({c.lower() for c in cleaned}) != len(cleaned):
        return False
    return True


class CsvText:
    """Stream-parse CSV rows into column-preserving, chunk-aligned record pages."""

    def __init__(self, max_chars: int):
        self.max_chars = max_chars

    def extract(self, data: bytes) -> Source:
        sample = _validate_csv_stream_and_sample(data)
        if not sample.strip():
            raise PipelineError(422, "CSV contains no data records", code="EMPTY_EXTRACTION", stage="extraction")
        delim = _detect_csv_delimiter(sample)
        text_stream = TextIOWrapper(BytesIO(data), encoding="utf-8-sig", newline="", errors="strict")
        reader = csv.reader(text_stream, delimiter=delim, quotechar='"', doublequote=True)

        buffered: list[list[str]] = []
        expected_cols: int | None = None
        has_header = False
        headers: list[str] = []
        header_decided = False

        pages: list[str] = []
        current_records: list[str] = []
        current_page_len = 0
        total_chars = 0
        record_idx = 0

        def emit_record(row: list[str]) -> None:
            nonlocal record_idx, current_page_len, total_chars
            record_idx += 1
            vals = [_clean_inline(cell) for cell in row]
            if has_header:
                pairs = [f"{col}={val}" for col, val in zip(headers, vals)]
            else:
                pairs = [f"Column {col_idx}={val}" for col_idx, val in enumerate(vals, 1)]
            rec = f"Record {record_idx}: " + "; ".join(pairs)
            total_chars += len(rec)
            if total_chars > self.max_chars:
                raise PipelineError(413, "Extracted text exceeds limit", code="FILE_TOO_LARGE", stage="extraction")
            add_len = len(rec) + (2 if current_records else 0)
            if current_records and current_page_len + add_len > _CSV_PAGE_CHAR_TARGET:
                pages.append("\n\n".join(current_records))
                current_records.clear()
                current_page_len = len(rec)
            else:
                current_page_len += add_len
            current_records.append(rec)

        def finalize_header() -> None:
            nonlocal header_decided, has_header, headers
            header_decided = True
            has_header = _looks_like_header_row(buffered)
            if has_header:
                headers = [_clean_inline(cell) for cell in buffered[0]]
                for row in buffered[1:]:
                    emit_record(row)
            else:
                for row in buffered:
                    emit_record(row)
            buffered.clear()

        try:
            for row_num, row in enumerate(reader, 1):
                if not row or (len(row) == 1 and row[0].strip() == ""):
                    continue
                if expected_cols is None:
                    expected_cols = len(row)
                elif len(row) != expected_cols:
                    raise PipelineError(
                        422,
                        f"Malformed CSV row {row_num}: expected {expected_cols} columns, found {len(row)}",
                        code="INVALID_FILE_CONTENT",
                        stage="validation",
                    )
                if not header_decided:
                    buffered.append(row)
                    if len(buffered) >= 2:
                        finalize_header()
                else:
                    emit_record(row)
        except csv.Error as exc:
            raise PipelineError(422, "Malformed CSV format", code="PARSER_EXECUTION_FAILED", stage="extraction") from exc

        if not header_decided and buffered:
            finalize_header()
        if current_records:
            pages.append("\n\n".join(current_records))
        if not pages or record_idx == 0:
            raise PipelineError(422, "CSV contains no data records", code="EMPTY_EXTRACTION", stage="extraction")
        metadata = {
            "delimiter": _CSV_DELIMITER_NAMES.get(delim, "custom"),
            "has_header": "true" if has_header else "false",
            "records": str(record_idx),
            "row_numbering": "1-based",
        }
        if headers:
            metadata["columns"] = ", ".join(headers)[:2048]
        return Source(pages, metadata)


class Loader:
    def __init__(self, settings):
        self.settings = settings
        builders: dict[str, TextExtractor] = {
            ".txt": PlainText(),
            ".pdf": IsolatedPdfText(settings.max_chars),
            ".docx": DocxText(settings.max_chars),
            ".pptx": PptxText(settings.max_chars),
            ".csv": CsvText(settings.max_chars),
        }
        self.extractors: dict[tuple[str, str], TextExtractor] = {
            (spec.extension, mime): builders[spec.extension]
            for spec in DOCUMENT_FORMAT_REGISTRY
            if spec.extension in builders
            for mime in spec.accepted_mimes
        }

    def load(self, name, mime, data):
        spec, clean_mime = validate_upload_request(name, mime, len(data), self.settings.max_bytes)
        event(
            "upload_validated",
            format_id=spec.format_id,
            extension=spec.extension,
            mime=clean_mime,
            byte_count=len(data),
        )
        extractor = self.extractors.get((spec.extension, clean_mime))
        if extractor is None:
            raise PipelineError(
                500,
                f"No parser registered for format {spec.extension}",
                code="PARSER_NOT_REGISTERED",
                stage="parser_dispatch",
            )
        if spec.extension == ".txt" and data.startswith(b"%PDF-"):
            raise PipelineError(
                415,
                "PDF content in text upload",
                code="UNSUPPORTED_FILE_TYPE",
                stage="validation",
            )
        event(
            "parser_selected",
            format_id=spec.format_id,
            validation_mode=spec.validation_mode,
            parser=type(extractor).__name__,
        )
        source = extractor.extract(data)
        event(
            "extraction_completed",
            format_id=spec.format_id,
            char_count=sum(len(p) for p in source.pages),
            page_count=len(source.pages),
            records=source.metadata.get("records"),
        )
        return source


@dataclass
class Passage:
    id: str
    page: int
    start: int
    end: int
    content: str
    index_text: str | None = None


class Chunker(Protocol):
    def split(self, doc_id: str, pages: list[str]) -> list[Passage]: ...


class RecursiveChunker:
    boundaries = [re.compile(x) for x in (r"\n\s*\n", r"(?<=[.!?。！？])\s+", r"\s+")]

    def __init__(self, settings):
        self.size = settings.chunk_size
        self.overlap = settings.overlap

    def boundary(self, window, level=0):
        if level == len(self.boundaries):
            return len(window)
        cuts = [m.end() for m in self.boundaries[level].finditer(window)
                if m.end() > max(len(window) // 2, self.overlap + len(window) // 4)]
        return cuts[-1] if cuts else self.boundary(window, level + 1)

    def split(self, doc_id, pages):
        passages = []
        for number, text in enumerate(pages, 1):
            start = 0
            while start < len(text):
                end = min(start + self.size, len(text))
                if end < len(text):
                    end = start + self.boundary(text[start:end])
                key = str(uuid5(UUID(doc_id), f"{number}:{start}:{end}"))
                passages.append(Passage(key, number, start, end, text[start:end]))
                if end == len(text):
                    break
                start = end - self.overlap
        return passages
