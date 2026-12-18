"""PDF/DOCX parser and explicit rejection checks. Uses only fictional fixtures."""

from hashlib import sha256
from io import BytesIO
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from conftest import login
from test_document_api import CREATE, post

from workmate.db import transaction
from workmate.documents import DocumentError, parse_document
from workmate.store import sql

pytest.importorskip("langgraph", reason="optional policy dependency group")
pytest.importorskip("pypdf")
pytest.importorskip("docx")

SEEDS = Path(__file__).resolve().parents[2] / "data/seeds"


def test_pdf_restores_pages_and_original_locators():
    raw = (SEEDS / "terminal_policy.pdf").read_bytes()
    doc = parse_document("换机制度样例.pdf", raw)
    assert doc.rule == "pdf-v1:400:60"
    assert doc.raw_sha256 == sha256(raw).hexdigest()
    assert doc.version_key == "pdf:" + doc.raw_sha256
    assert len(doc.chunks) == 4 and len(doc.blocks) == 12
    assert "示例" in doc.source.text and "⽰" not in doc.source.text
    scope = next(
        b for b in doc.blocks if doc.source.text[b.span.start : b.span.end].startswith("本办法")
    )
    assert scope.location == {"format": "pdf", "page": 1}
    duplicate = next(
        b for b in doc.blocks if doc.source.text[b.span.start : b.span.end].startswith("例外：")
    )
    assert duplicate.location == {"format": "pdf", "page": 2}
    for chunk in doc.chunks:
        assert 0 <= chunk.span.start < chunk.span.end <= len(doc.source.text)
        assert doc.source.text[chunk.span.start : chunk.span.end] == chunk.text
        assert sha256(chunk.text.encode()).hexdigest() == chunk.text_sha256


def test_docx_restores_paragraph_and_table_row_column():
    raw = (SEEDS / "terminal_policy.docx").read_bytes()
    doc = parse_document("换机制度样例.docx", raw)
    assert doc.rule == "docx-v1:400:60"
    assert doc.raw_sha256 == sha256(raw).hexdigest()
    assert len(doc.chunks) == 4 and len(doc.blocks) == 19
    scope = next(
        b
        for b in doc.blocks
        if b.kind == "paragraph" and "本办法" in doc.source.text[b.span.start : b.span.end]
    )
    assert scope.location == {"format": "docx", "paragraph": 4}
    age = next(
        b
        for b in doc.blocks
        if b.kind == "table_cell" and "申请条件：" in doc.source.text[b.span.start : b.span.end]
    )
    assert age.location == {"format": "docx", "table": 1, "row": 2, "column": 2}
    header = next(
        b
        for b in doc.blocks
        if b.kind == "table_cell" and doc.source.text[b.span.start : b.span.end] == "原文"
    )
    assert header.location == {"format": "docx", "table": 1, "row": 1, "column": 2}
    for chunk in doc.chunks:
        assert doc.source.text[chunk.span.start : chunk.span.end] == chunk.text


def test_scanned_pdf_is_rejected_not_ocr_guessed():
    raw = (SEEDS / "terminal_policy_scanned.pdf").read_bytes()
    with pytest.raises(DocumentError) as exc:
        parse_document("扫描样稿.pdf", raw)
    assert str(exc.value) == "scanned_pdf"


def merged_docx() -> bytes:
    from docx import Document

    doc = Document(SEEDS / "terminal_policy.docx")
    table = doc.tables[0]
    table.cell(1, 0).merge(table.cell(1, 1))
    out = BytesIO()
    doc.save(out)
    return out.getvalue()


def test_merged_docx_cell_is_rejected():
    with pytest.raises(DocumentError) as exc:
        parse_document("合并单元格.docx", merged_docx())
    assert str(exc.value) == "unsupported_docx"


@pytest.fixture
def north(app):
    return login(app, "it_north")


def test_document_api_rejects_scanned_pdf_and_merged_docx(app, north):
    scanned = (SEEDS / "terminal_policy_scanned.pdf").read_bytes()
    res = post(
        north,
        meta={**CREATE, "filename": "扫描样稿.pdf"},
        raw=scanned,
        key="scan",
    )
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "INVALID_DOCUMENT"
    merged = merged_docx()
    res = post(
        north,
        meta={**CREATE, "filename": "合并单元格.docx"},
        raw=merged,
        key="merged",
    )
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "INVALID_DOCUMENT"


def test_pdf_version_blocks_schema_downgrade(app, north, tmp_path):
    pdf = (SEEDS / "terminal_policy.pdf").read_bytes()
    res = post(
        north,
        meta={**CREATE, "filename": "换机制度.pdf"},
        raw=pdf,
        key="downgrade",
    )
    assert res.status_code == 201
    cfg = Config("alembic.ini")
    cfg.attributes["database"] = tmp_path / "test.db"
    with pytest.raises(RuntimeError, match="backup"):
        command.downgrade(cfg, "015")
    with transaction(app.state.engine) as db:
        assert sql(db, "SELECT version_num FROM alembic_version").scalar_one() == "016"
        assert sql(db, "SELECT format FROM document_version").scalar_one() == "pdf"


def hidden_runs(apply) -> bytes:
    """Split table 1 row 6 column 2 around '不'; let apply change only visibility."""

    from docx import Document

    doc = Document(SEEDS / "terminal_policy.docx")
    paragraph = doc.tables[0].rows[5].cells[1].paragraphs[0]
    text = paragraph.text
    assert text.count("不") == 1
    paragraph.clear()
    cut = text.index("不")
    paragraph.add_run(text[:cut])
    middle = paragraph.add_run("不")
    paragraph.add_run(text[cut + 1 :])
    apply(doc, paragraph, middle)
    out = BytesIO()
    doc.save(out)
    return out.getvalue()


def test_direct_hidden_negative_is_rejected():
    raw = hidden_runs(lambda _doc, _paragraph, run: setattr(run.font, "hidden", True))
    with pytest.raises(DocumentError) as exc:
        parse_document("隐藏否定.docx", raw)
    assert str(exc.value) == "hidden_docx_text"


def test_hidden_character_style_inheritance_is_rejected():
    from docx.enum.style import WD_STYLE_TYPE

    def apply(doc, _paragraph, run):
        parent = doc.styles.add_style("HiddenParent", WD_STYLE_TYPE.CHARACTER)
        parent.font.hidden = True
        child = doc.styles.add_style("HiddenChild", WD_STYLE_TYPE.CHARACTER)
        child.base_style = parent
        run.style = child

    with pytest.raises(DocumentError) as exc:
        parse_document("样式隐藏.docx", hidden_runs(apply))
    assert str(exc.value) == "hidden_docx_text"


def test_hidden_paragraph_style_is_rejected():
    from docx.enum.style import WD_STYLE_TYPE

    def apply(doc, paragraph, _run):
        style = doc.styles.add_style("HiddenParagraph", WD_STYLE_TYPE.PARAGRAPH)
        style.font.hidden = True
        paragraph.style = style

    with pytest.raises(DocumentError) as exc:
        parse_document("段落隐藏.docx", hidden_runs(apply))
    assert str(exc.value) == "hidden_docx_text"


def test_unused_hidden_style_and_normal_table_are_accepted():
    from docx.enum.style import WD_STYLE_TYPE

    def apply(doc, _paragraph, run):
        doc.styles.add_style("HiddenUnused", WD_STYLE_TYPE.CHARACTER).font.hidden = True
        run.font.hidden = False

    raw = hidden_runs(apply)
    doc = parse_document("未使用隐藏样式.docx", raw)
    assert len(doc.chunks) == 4 and len(doc.blocks) == 19
    assert "满三年不等于自动获批" in doc.source.text
    normal = parse_document("正常表格.docx", (SEEDS / "terminal_policy.docx").read_bytes())
    assert len(normal.chunks) == 4 and "满三年不等于自动获批" in normal.source.text


def test_missing_used_style_is_uncertain_not_hidden():
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    def apply(_doc, _paragraph, run):
        rpr = run._r.get_or_add_rPr()
        rstyle = OxmlElement("w:rStyle")
        rstyle.set(qn("w:val"), "NoSuchStyle")
        rpr.append(rstyle)

    with pytest.raises(DocumentError) as exc:
        parse_document("未知样式.docx", hidden_runs(apply))
    assert str(exc.value) == "uncertain_docx_visibility"


def test_hidden_docx_upload_is_rejected_without_version_or_citation(app, north):
    from workmate.db import transaction
    from workmate.store import sql

    raw = hidden_runs(lambda _doc, _paragraph, run: setattr(run.font, "hidden", True))
    res = post(
        north,
        meta={**CREATE, "filename": "隐藏否定.docx"},
        raw=raw,
        key="hidden",
    )
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "INVALID_DOCUMENT"
    with transaction(app.state.engine) as db:
        assert sql(db, "SELECT count(*) FROM document").scalar() == 0
        assert sql(db, "SELECT count(*) FROM document_version").scalar() == 0
        assert sql(db, "SELECT count(*) FROM chunk").scalar() == 0
