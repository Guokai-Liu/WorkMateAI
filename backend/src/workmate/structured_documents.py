"""Conservative PDF/DOCX text extraction with original structural coordinates.

Only text that can be restored deterministically is accepted. Images, forms,
tracked changes, merged tables and similar ambiguous structures are rejected.
The PDF and DOCX libraries are optional policy-group dependencies.
"""

import io
import math
import re
import time
import unicodedata
import zipfile
from collections import Counter
from dataclasses import dataclass
from typing import Literal

from .documents import DocumentError

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
M = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"

_BAD_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ufffd]")
_ARTICLE = re.compile(r"^第[一二三四五六七八九十百零〇]+条[ \t　]+[^ \t　].*$")
_HEADING = re.compile(r"^(?:Heading|标题)\s*([1-9])$", re.IGNORECASE)
_FORBIDDEN = {
    W + name
    for name in (
        "ins",
        "del",
        "moveFrom",
        "moveTo",
        "moveFromRangeStart",
        "moveToRangeStart",
        "commentReference",
        "commentRangeStart",
        "commentRangeEnd",
        "footnoteReference",
        "endnoteReference",
        "fldSimple",
        "instrText",
        "fldChar",
        "rPrChange",
        "pPrChange",
        "sectPrChange",
        "tblPrChange",
        "trPrChange",
        "tcPrChange",
        "tblGridChange",
        "cellIns",
        "cellDel",
        "cellMerge",
        "drawing",
        "pict",
        "object",
        "txbxContent",
        "altChunk",
        "sdt",
        "customXml",
        "sym",
    )
} | {M + "oMath", M + "oMathPara", MC + "AlternateContent"}
_DISALLOWED_PART = re.compile(
    r"^word/(?:header\d*\.xml|footer\d*\.xml|footnotes\.xml|endnotes\.xml|comments\.xml|"
    r"glossary/.*|media/.*|embeddings/.*|vbaProject\.bin)$"
)


@dataclass(frozen=True)
class ExtractedBlock:
    kind: Literal["heading", "paragraph", "table_cell"]
    level: int
    start: int
    end: int
    location: dict[str, int | str]


@dataclass(frozen=True)
class StructuredText:
    text: str
    blocks: tuple[ExtractedBlock, ...]


def _check(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise DocumentError("parse_timeout")


def _compat(ch: str) -> str:
    code = ord(ch)
    if (
        0x2E80 <= code <= 0x2EFF
        or 0x2F00 <= code <= 0x2FDF
        or 0xF900 <= code <= 0xFAFF
        or 0x2F800 <= code <= 0x2FA1F
        or code == 0x00A0
    ):
        mapped = unicodedata.normalize("NFKC", ch)
        return mapped if mapped else ch
    return ch


def _normalize(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(_compat(ch) for ch in text)
    if _BAD_TEXT.search(text):
        raise DocumentError("unreadable_text")
    return text


def _import_pdf():
    try:
        from pypdf import PdfReader
    except ImportError:  # V1.0 text environments do not install the policy group.
        raise DocumentError("unsupported_format") from None
    return PdfReader


def _import_docx():
    try:
        from docx import Document
        from docx.oxml.ns import qn
        from docx.table import Table
        from docx.text.paragraph import Paragraph
    except ImportError:
        raise DocumentError("unsupported_format") from None
    return Document, qn, Table, Paragraph


def _import_etree():
    try:
        from lxml import etree
    except ImportError:
        raise DocumentError("unsupported_format") from None
    return etree


def _pdf_text(raw: bytes, deadline: float) -> StructuredText:
    if not raw.startswith(b"%PDF-"):
        raise DocumentError("invalid_pdf")
    _check(deadline)
    PdfReader = _import_pdf()
    try:
        reader = PdfReader(io.BytesIO(raw))
    except Exception:  # noqa: BLE001 - malformed input must not become an API traceback
        raise DocumentError("invalid_pdf") from None
    if reader.is_encrypted:
        raise DocumentError("encrypted_pdf")
    try:
        if reader.attachments or (reader.trailer.get("/Root") or {}).get("/AcroForm"):
            raise DocumentError("unsupported_pdf")
        names = (reader.trailer.get("/Root") or {}).get("/Names")
        if names and names.get("/JavaScript"):
            raise DocumentError("unsupported_pdf")
    except DocumentError:
        raise
    except Exception:  # noqa: BLE001 - unusual trailer structures are not trusted
        raise DocumentError("unsupported_pdf") from None
    if not reader.pages:
        raise DocumentError("empty_document")

    pages: list[tuple[int, list[tuple[str, float, float, float]], float]] = []
    sizes: Counter[float] = Counter()
    for page_no, page in enumerate(reader.pages, 1):
        _check(deadline)
        width = float(page.mediabox.width)
        if page.get("/Annots") or int(page.get("/Rotate") or 0) % 360:
            raise DocumentError("unsupported_pdf")
        try:
            images = len(list(page.images))
        except Exception:  # noqa: BLE001 - image presence must fail closed
            raise DocumentError("unsupported_pdf") from None
        fragments: list[tuple[str, float, float, float]] = []
        rotated = False

        def visit(text, cm, tm, font_dict, font_size, target=fragments):
            nonlocal rotated
            if not text.strip():
                return
            ux = tm[0] * cm[0] + tm[1] * cm[2]
            uy = tm[0] * cm[1] + tm[1] * cm[3]
            if abs(ux) < 1e-6 or abs(uy) > max(0.2, abs(ux) * 0.05):
                rotated = True
                return
            x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
            y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
            size = abs(font_size or 0.0) * math.hypot(cm[0], cm[1])
            target.append((text, float(x), float(y), float(size)))

        try:
            page.extract_text(visitor_text=visit)
        except Exception:  # noqa: BLE001 - undecodable fonts/structure are rejected
            raise DocumentError("unreadable_text") from None
        if rotated:
            raise DocumentError("unsupported_pdf")
        if not fragments:
            raise DocumentError("scanned_pdf" if images else "empty_document")
        if images:
            raise DocumentError("unsupported_pdf")
        for text, _x, _y, size in fragments:
            sizes[round(size, 2)] += len(text)
        pages.append((page_no, fragments, width))
    if not sizes:
        raise DocumentError("empty_document")
    body = sizes.most_common(1)[0][0]

    text = ""
    blocks: list[ExtractedBlock] = []
    first_page = True
    for page_no, fragments, width in pages:
        _check(deadline)
        ordered = sorted(fragments, key=lambda item: (-item[2], item[1]))
        lines: list[dict] = []
        for part, x, y, size in ordered:
            if lines and abs(lines[-1]["y"] - y) <= 2.0:
                lines[-1]["fragments"].append((x, part))
                lines[-1]["size"] = max(lines[-1]["size"], size)
            else:
                lines.append({"y": y, "size": size, "fragments": [(x, part)]})
        rendered: list[tuple[str, float]] = []
        for line in lines:
            parts = sorted(line["fragments"], key=lambda item: item[0])
            line_text = _normalize("".join(part for _x, part in parts)).strip()
            if not line_text:
                continue
            if len(parts) > 1 and width > 0:
                xs = [x for x, _part in parts]
                if max(xs) - min(xs) > width * 0.75:
                    raise DocumentError("unsupported_pdf")
            rendered.append((line_text, line["size"]))
        if not rendered:
            raise DocumentError("scanned_pdf")
        if not first_page:
            text += "\n\n"
        first_page = False
        for index, (line_text, line_size) in enumerate(rendered):
            if index:
                text += "\n"
            heading = line_size > body * 1.15 or bool(_ARTICLE.fullmatch(line_text))
            level = 0
            if heading:
                level = 1 if line_size > body * 1.4 else 2
            start = len(text)
            text += line_text
            blocks.append(
                ExtractedBlock(
                    "heading" if heading else "paragraph",
                    level,
                    start,
                    len(text),
                    {"format": "pdf", "page": page_no},
                )
            )
    if not text:
        raise DocumentError("empty_document")
    return StructuredText(text, tuple(blocks))


def _part_has_text(etree, data: bytes) -> bool:
    try:
        root = etree.fromstring(
            data,
            etree.XMLParser(
                resolve_entities=False, no_network=True, huge_tree=False, remove_comments=True
            ),
        )
    except etree.XMLSyntaxError:
        raise DocumentError("invalid_docx") from None
    return any(
        (node.tag == W + "t" and (node.text or "").strip()) or node.tag in _FORBIDDEN
        for node in root.iter()
    )


def _zip_document(raw: bytes):
    etree = _import_etree()
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            infos = archive.infolist()
            names = [info.filename for info in infos]
            if len(names) != len(set(names)):
                raise DocumentError("invalid_docx")
            if sum(info.file_size for info in infos) > 8 * 1024 * 1024:
                raise DocumentError("invalid_docx")
            document = None
            styles = None
            for info in infos:
                if info.file_size > 4 * 1024 * 1024:
                    raise DocumentError("invalid_docx")
                name = info.filename
                if name.endswith("/"):
                    continue
                if _DISALLOWED_PART.match(name):
                    if name.startswith(
                        (
                            "word/header",
                            "word/footer",
                            "word/footnotes",
                            "word/endnotes",
                            "word/comments",
                        )
                    ):
                        if _part_has_text(etree, archive.read(info)):
                            raise DocumentError("unsupported_docx")
                    else:
                        raise DocumentError("unsupported_docx")
                    continue
                if name in ("word/document.xml", "word/styles.xml"):
                    parsed = etree.fromstring(
                        archive.read(info),
                        etree.XMLParser(
                            resolve_entities=False,
                            no_network=True,
                            huge_tree=False,
                            remove_comments=True,
                        ),
                    )
                    if name == "word/document.xml":
                        document = parsed
                    else:
                        styles = parsed
            if document is None:
                raise DocumentError("invalid_docx")
            return document, styles
    except DocumentError:
        raise
    except zipfile.BadZipFile, KeyError, ValueError, etree.XMLSyntaxError:
        raise DocumentError("invalid_docx") from None


def _paragraph_text(p) -> str:
    parts: list[str] = []
    for node in p.iter():
        if node.tag == W + "t":
            parts.append(node.text or "")
        elif node.tag == W + "tab":
            parts.append("\t")
        elif node.tag in (W + "br", W + "cr"):
            parts.append("\n")
        elif node.tag == W + "noBreakHyphen":
            parts.append("-")
        elif node.tag == W + "softHyphen":
            parts.append("\u00ad")
    return _normalize("".join(parts))


def _visibility_flag(element) -> bool:
    if element is None:
        return False
    value = element.get(W + "val")
    if value is None:
        return True
    value = value.strip().lower()
    if value in ("1", "true", "on"):
        return True
    if value in ("0", "false", "off"):
        return False
    raise DocumentError("uncertain_docx_visibility")


def _rpr_hidden(rpr) -> bool:
    if rpr is None:
        return False
    for name in ("vanish", "specVanish", "webHidden"):
        nodes = rpr.findall(W + name)
        if len(nodes) > 1:
            raise DocumentError("uncertain_docx_visibility")
        if nodes and _visibility_flag(nodes[0]):
            return True
    return False


def _style_chain(style_id, kind, styles, duplicates, cache):
    key = (kind, style_id)
    if key in cache:
        return cache[key]
    chain = []
    seen = set()
    current = style_id
    while current:
        if current in seen or current in duplicates:
            raise DocumentError("uncertain_docx_visibility")
        seen.add(current)
        style = styles.get(current)
        if style is None or style.get(W + "type") != kind:
            raise DocumentError("uncertain_docx_visibility")
        chain.append(style)
        based = style.find(W + "basedOn")
        if based is None:
            break
        current = based.get(W + "val")
        if not current:
            raise DocumentError("uncertain_docx_visibility")
    cache[key] = chain
    return chain


def _check_docx_visibility(document, styles_root) -> None:
    styles = {}
    duplicates = set()
    defaults = {}
    default_counts = {}
    if styles_root is not None:
        for style in styles_root.findall(W + "style"):
            style_id = style.get(W + "styleId")
            if not style_id:
                continue
            if style_id in styles:
                duplicates.add(style_id)
            styles[style_id] = style
            if (style.get(W + "default") or "").lower() in ("1", "true", "on"):
                kind = style.get(W + "type")
                if kind in ("paragraph", "character", "table"):
                    default_counts[kind] = default_counts.get(kind, 0) + 1
                    defaults[kind] = style_id
    if any(count > 1 for count in default_counts.values()):
        raise DocumentError("uncertain_docx_visibility")
    doc_defaults = styles_root.find(W + "docDefaults") if styles_root is not None else None
    rpr_default = None
    if doc_defaults is not None:
        rpr_default = doc_defaults.find(W + "rPrDefault")
        rpr_default = rpr_default.find(W + "rPr") if rpr_default is not None else None
    if _rpr_hidden(rpr_default):
        raise DocumentError("hidden_docx_text")

    chain_cache = {}

    def chain(style_id, kind):
        if not style_id:
            return []
        return _style_chain(style_id, kind, styles, duplicates, chain_cache)

    def style_hidden(items) -> bool:
        for style in items:
            if _rpr_hidden(style.find(W + "rPr")):
                return True
            for conditional in style.findall(W + "tblStylePr"):
                if _rpr_hidden(conditional.find(W + "rPr")):
                    return True
        return False

    for paragraph in document.iter(W + "p"):
        ppr = paragraph.find(W + "pPr")
        pstyle = ppr.find(W + "pStyle") if ppr is not None else None
        pstyle_id = pstyle.get(W + "val") if pstyle is not None else defaults.get("paragraph")
        if pstyle is not None and not pstyle_id:
            raise DocumentError("uncertain_docx_visibility")
        paragraph_chain = chain(pstyle_id, "paragraph")
        table = paragraph
        while table is not None and table.tag != W + "tbl":
            table = table.getparent()
        table_chain = []
        if table is not None:
            tbl_pr = table.find(W + "tblPr")
            tbl_style = tbl_pr.find(W + "tblStyle") if tbl_pr is not None else None
            tbl_style_id = (
                tbl_style.get(W + "val") if tbl_style is not None else defaults.get("table")
            )
            if tbl_style is not None and not tbl_style_id:
                raise DocumentError("uncertain_docx_visibility")
            table_chain = chain(tbl_style_id, "table")
        paragraph_hidden = style_hidden(paragraph_chain) or style_hidden(table_chain)
        for run in paragraph.iter(W + "r"):
            if not any(
                (node.tag == W + "t" and (node.text or "") != "")
                or node.tag in (W + "tab", W + "br", W + "cr")
                for node in run.iter()
            ):
                continue
            rpr = run.find(W + "rPr")
            if _rpr_hidden(rpr):
                raise DocumentError("hidden_docx_text")
            rstyle = rpr.find(W + "rStyle") if rpr is not None else None
            rstyle_id = rstyle.get(W + "val") if rstyle is not None else defaults.get("character")
            if rstyle is not None and not rstyle_id:
                raise DocumentError("uncertain_docx_visibility")
            if paragraph_hidden or style_hidden(chain(rstyle_id, "character")):
                raise DocumentError("hidden_docx_text")


def _docx_text(raw: bytes, deadline: float) -> StructuredText:
    if not raw.startswith(b"PK\x03\x04"):
        raise DocumentError("invalid_docx")
    document_xml, styles_xml = _zip_document(raw)
    if any(node.tag in _FORBIDDEN for node in document_xml.iter()):
        raise DocumentError("unsupported_docx")
    _check_docx_visibility(document_xml, styles_xml)
    Document, qn, Table, Paragraph = _import_docx()
    try:
        doc = Document(io.BytesIO(raw))
    except Exception:  # noqa: BLE001 - malformed packages must fail closed
        raise DocumentError("invalid_docx") from None

    items: list[tuple[str, int, str, dict[str, int | str]]] = []
    table_no = 0
    paragraph_no = 0
    for child in doc.element.body.iterchildren():
        _check(deadline)
        if child.tag == qn("w:sectPr"):
            continue
        if child.tag == qn("w:p"):
            paragraph_no += 1
            paragraph = Paragraph(child, doc)
            text = _paragraph_text(child).strip()
            if not text:
                continue
            style = paragraph.style.name if paragraph.style is not None else ""
            match = _HEADING.fullmatch(style or "")
            level = int(match[1]) if match else (1 if style.lower() == "title" else 0)
            if not level and _ARTICLE.fullmatch(text):
                level = 2
            items.append(
                (
                    "heading" if level else "paragraph",
                    level,
                    text,
                    {"format": "docx", "paragraph": paragraph_no},
                )
            )
            continue
        if child.tag == qn("w:tbl"):
            table_no += 1
            table = Table(child, doc)
            grid = table._tbl.find(qn("w:tblGrid"))
            columns = len(grid.findall(qn("w:gridCol"))) if grid is not None else 0
            if not columns:
                raise DocumentError("unsupported_docx")
            for row_no, row in enumerate(table.rows, 1):
                cells = row._tr.findall(qn("w:tc"))
                if len(cells) != columns:
                    raise DocumentError("unsupported_docx")
                for column_no, cell in enumerate(cells, 1):
                    tc_pr = cell.find(qn("w:tcPr"))
                    if tc_pr is not None:
                        span = tc_pr.find(qn("w:gridSpan"))
                        if span is not None and int(span.get(qn("w:val")) or "1") != 1:
                            raise DocumentError("unsupported_docx")
                        if (
                            tc_pr.find(qn("w:vMerge")) is not None
                            or tc_pr.find(qn("w:hMerge")) is not None
                        ):
                            raise DocumentError("unsupported_docx")
                    if cell.findall(".//" + qn("w:tbl")):
                        raise DocumentError("unsupported_docx")
                    for paragraph in cell.findall(qn("w:p")):
                        text = _paragraph_text(paragraph).strip()
                        if not text:
                            continue
                        items.append(
                            (
                                "table_cell",
                                0,
                                text,
                                {
                                    "format": "docx",
                                    "table": table_no,
                                    "row": row_no,
                                    "column": column_no,
                                },
                            )
                        )
            continue
        raise DocumentError("unsupported_docx")

    if not items:
        raise DocumentError("empty_document")
    text = ""
    blocks: list[ExtractedBlock] = []
    for index, (kind, level, item_text, location) in enumerate(items):
        _check(deadline)
        if index:
            text += "\n\n"
        start = len(text)
        text += item_text
        blocks.append(ExtractedBlock(kind, level, start, len(text), location))
    return StructuredText(text, tuple(blocks))


def extract_structured(fmt: str, raw: bytes, deadline: float) -> StructuredText:
    if fmt == "pdf":
        return _pdf_text(raw, deadline)
    if fmt == "docx":
        return _docx_text(raw, deadline)
    raise DocumentError("unsupported_format")
