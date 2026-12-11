"""M5.2: Markdown/FAQ CSV/XLSX/DOCX/PDF/JSON/PNG, manifest и транзакция на источник."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from docx import Document
from docx.text.paragraph import Paragraph
from openpyxl import load_workbook
from pypdf import PdfReader
from sqlalchemy import select
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.knowledge import KBDocument
from app.services.pdf_ocr import OCRError, recognize_page
from app.services.png_ocr import recognize_image, table_sections

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class IngestionError(ValueError):
    """Код ошибки одного источника без его приватного содержимого."""


def _label(path: Path) -> str:
    resolved = path.resolve()
    return (
        str(resolved.relative_to(PROJECT_ROOT))
        if resolved.is_relative_to(PROJECT_ROOT)
        else str(resolved)
    )


def _string(metadata: dict[str, Any], name: str) -> str | None:
    value = metadata.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or "\x00" in value:
        raise IngestionError(f"invalid_{name}")
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise IngestionError(f"invalid_{name}") from exc
    return value.strip() or None


def _date(metadata: dict[str, Any], name: str) -> datetime | None:
    value = _string(metadata, name)
    if value is None:
        return None
    try:
        result = datetime.fromisoformat(value)
    except ValueError as exc:
        raise IngestionError(f"invalid_{name}") from exc
    if result.tzinfo is None:
        raise IngestionError(f"invalid_{name}")
    return result


def extract_markdown(raw: bytes) -> tuple[str, list[dict[str, object]]]:
    """ATX-заголовки учебного пакета; heading внутри fenced code остаётся текстом.

    Разделы сохраняются в порядке файла, в том числе повторяющиеся заголовки.
    Это структура документа, не ограниченные по размеру чанки M5.3.
    """
    try:
        decoded = raw.decode("utf-8-sig")
    except UnicodeError as exc:
        raise IngestionError("invalid_utf8") from exc
    if "\x00" in decoded:
        raise IngestionError("nul_in_text")
    if not decoded.strip():
        raise IngestionError("empty_text")
    sections: list[dict[str, object]] = []
    heading: str | None = None
    level = 0
    body: list[str] = []
    fence: str | None = None

    def finish() -> None:
        content = "\n".join(body).strip()
        if heading is not None or content:
            sections.append({"heading": heading, "level": level, "text": content})

    for line in decoded.splitlines():
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence is not None:
            body.append(line)
            if re.fullmatch(
                r" {0,3}" + re.escape(fence[0]) + r"{" + str(len(fence)) + r",}\s*", line
            ):
                fence = None
            continue
        if marker:
            fence = marker[1]
            body.append(line)
            continue
        match = re.match(r"^ {0,3}(#{1,6})(?:[ \t]+(.*)|[ \t]*)$", line)
        if match:
            finish()
            heading = re.sub(r"[ \t]+#+[ \t]*$", "", match[2] or "").strip()
            level = len(match[1])
            body = []
        else:
            body.append(line)
    finish()
    if not sections:
        raise IngestionError("empty_text")
    text = "\n\n".join(
        "\n".join(str(value) for value in (s["heading"], s["text"]) if value) for s in sections
    )
    if not text.strip():
        raise IngestionError("empty_text")
    return text, sections


def extract_csv(raw: bytes) -> tuple[str, list[dict[str, object]]]:
    """One FAQ record per section; row numbers exclude the header (row=0).

    csv.reader handles delimiters, escaping and multiline quoted values. Its strict
    mode still accepts quotes inside unquoted fields, so validate the consumed
    record's quoting grammar too, without splitting fields ourselves.
    """
    try:
        decoded = raw.decode("utf-8-sig")
    except UnicodeError as exc:
        raise IngestionError("invalid_utf8") from exc
    lines = io.StringIO(decoded, newline="").readlines()
    reader = csv.reader(lines, strict=True)
    field = r'(?:[^",\r\n]*|"(?:[^"]|"")*")'
    record_pattern = re.compile(field + r"(?:," + field + r")*(?:\r\n|\r|\n)?")

    def read_record(row: int) -> list[str] | None:
        start = reader.line_num
        try:
            values = next(reader, None)
        except csv.Error as exc:
            raise IngestionError(f"csv_parse_error: row={row}") from exc
        if values is None:
            return None
        original = "".join(lines[start : reader.line_num])
        if "\x00" in original:
            raise IngestionError(f"csv_nul: row={row}")
        if record_pattern.fullmatch(original) is None:
            raise IngestionError(f"csv_invalid_quotes: row={row}")
        return values

    header = read_record(0)
    if header is None or len(header) != 3 or set(header) != {"question", "answer", "section"}:
        raise IngestionError("csv_invalid_header: expected question,answer,section; row=0")
    sections: list[dict[str, object]] = []
    row = 1
    while (values := read_record(row)) is not None:
        if len(values) != len(header):
            raise IngestionError(f"csv_field_count: row={row}; expected=3; actual={len(values)}")
        fields = dict(zip(header, values, strict=True))
        for name, value in fields.items():
            if not value.strip():
                raise IngestionError(f"csv_empty_field: row={row}; field={name}")
        sections.append(
            {
                "heading": fields["section"],
                "level": 1,
                "text": f"Вопрос: {fields['question']}\nОтвет: {fields['answer']}",
            }
        )
        row += 1
    if not sections:
        raise IngestionError("csv_empty_data")
    text = "\n\n".join(f"{s['heading']}\n{s['text']}" for s in sections)
    return text, sections


def extract_xlsx(raw: bytes) -> tuple[str, list[dict[str, object]]]:
    """One section per nonempty data row; first row holds positional headers."""
    sections: list[dict[str, object]] = []
    try:
        workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=False, keep_links=False)
        try:
            for sheet in workbook.worksheets:
                rows = sheet.iter_rows()

                def values_for(cells: Any, title: str = sheet.title) -> list[str]:
                    values: list[str] = []
                    for cell in cells:
                        if cell.data_type == "f":
                            raise IngestionError(
                                f"xlsx_formula: sheet={title}; cell={cell.coordinate}"
                            )
                        if cell.data_type == "e":
                            raise IngestionError(
                                f"xlsx_cell_error: sheet={title}; cell={cell.coordinate}"
                            )
                        value = "" if cell.value is None else str(cell.value)
                        if "\x00" in value:
                            raise IngestionError("xlsx_nul")
                        values.append(value)
                    return values

                headers = values_for(next(rows, ()))
                # Ignore trailing formatting-only columns, never interior blanks.
                while headers and not headers[-1].strip():
                    headers.pop()
                if not headers or any(not h.strip() for h in headers):
                    raise IngestionError(f"xlsx_invalid_header: sheet={sheet.title}; row=1")
                if len(set(headers)) != len(headers):
                    raise IngestionError(f"xlsx_duplicate_header: sheet={sheet.title}; row=1")
                for row_number, cells in enumerate(rows, 2):
                    values = values_for(cells)
                    if not any(value.strip() for value in values):
                        continue
                    if any(value.strip() for value in values[len(headers) :]):
                        raise IngestionError(
                            f"xlsx_missing_header: sheet={sheet.title}; row={row_number}"
                        )
                    values = (values + [""] * len(headers))[: len(headers)]
                    sections.append(
                        {
                            "heading": f"{sheet.title} — строка {row_number}",
                            "level": 1,
                            "text": "\n".join(
                                f"{header}: {value}"
                                for header, value in zip(headers, values, strict=True)
                            ),
                        }
                    )
        finally:
            workbook.close()
    except IngestionError:
        raise
    except Exception as exc:
        # The third-party reader can fail during opening or lazy row iteration.
        raise IngestionError("xlsx_parse_error") from exc
    if not sections:
        raise IngestionError("xlsx_empty_data")
    text = "\n\n".join(f"{s['heading']}\n{s['text']}" for s in sections)
    return text, sections


def extract_docx(raw: bytes) -> tuple[str, list[dict[str, object]]]:
    """Main-body paragraphs and simple tables in document order; no page guesses."""
    sections: list[dict[str, object]] = []
    paragraph_number = table_number = 0
    try:
        document = Document(io.BytesIO(raw))
        for block in document.iter_inner_content():
            if isinstance(block, Paragraph):
                paragraph_number += 1
                if not block.text.strip():
                    continue
                is_title = block.style is not None and block.style.name == "Title"
                sections.append(
                    {
                        "heading": block.text if is_title else f"Абзац {paragraph_number}",
                        "level": 1 if is_title else 2,
                        "text": "" if is_title else block.text,
                    }
                )
            else:
                table_number += 1
                rows = list(block.rows)
                if not rows:
                    raise IngestionError("docx_invalid_table")
                # This step supports rectangular, unmerged tables only. Do not silently
                # flatten nested tables or invent column associations for merged cells.
                for row in rows:
                    if row.grid_cols_before or row.grid_cols_after:
                        raise IngestionError("docx_unsupported_table")
                    for cell in row.cells:
                        if cell.tables or cell._tc.grid_span != 1 or cell._tc.vMerge is not None:
                            raise IngestionError("docx_unsupported_table")
                headers = [cell.text for cell in rows[0].cells]
                if not headers or any(not h.strip() for h in headers):
                    raise IngestionError("docx_invalid_header")
                if len(set(headers)) != len(headers):
                    raise IngestionError("docx_duplicate_header")
                for row_number, row in enumerate(rows[1:], 2):
                    values = [cell.text for cell in row.cells]
                    if len(values) != len(headers):
                        raise IngestionError("docx_field_count")
                    if not any(value.strip() for value in values):
                        continue
                    sections.append(
                        {
                            "heading": f"Таблица {table_number} — строка {row_number}",
                            "level": 2,
                            "text": "\n".join(
                                f"{header}: {value}"
                                for header, value in zip(headers, values, strict=True)
                            ),
                        }
                    )
    except IngestionError:
        raise
    except Exception as exc:
        raise IngestionError("docx_parse_error") from exc
    if not sections:
        raise IngestionError("docx_empty_data")
    text = "\n\n".join(
        "\n".join(str(value) for value in (s["heading"], s["text"]) if value) for s in sections
    )
    return text, sections


def extract_pdf(raw: bytes, *, pdf_ocr: str = "off") -> tuple[str, list[dict[str, object]]]:
    """Every physical page must yield text before saving; OCR requires review."""
    if pdf_ocr not in {"off", "tesseract"}:
        raise IngestionError("invalid_pdf_ocr_mode")
    sections: list[dict[str, object]] = []
    try:
        reader = PdfReader(io.BytesIO(raw), strict=True)
        for number, page in enumerate(reader.pages, 1):
            content = page.extract_text().rstrip("\r\n")
            section: dict[str, object] = {
                "heading": f"Страница {number}",
                "level": 1,
                "page": number,
                "text": content,
            }
            if not content.strip():
                if pdf_ocr == "off":
                    raise IngestionError(f"pdf_no_text: page={number}")
                try:
                    section.update(recognize_page(raw, number))
                except OCRError as exc:
                    raise IngestionError(str(exc)) from exc
            sections.append(section)
    except IngestionError:
        raise
    except Exception as exc:
        # Opening, page traversal and content-stream decoding can all fail.
        raise IngestionError("pdf_parse_error") from exc
    if not sections:
        raise IngestionError("pdf_parse_error")
    text = "\n\n".join(f"{s['heading']}\n{s['text']}" for s in sections)
    return text, sections


def extract_png(raw: bytes) -> tuple[str, list[dict[str, object]]]:
    if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise IngestionError("png_parse_error")
    try:
        tsv, version = recognize_image(raw)
        sections = table_sections(tsv, version)
    except OCRError as exc:
        raise IngestionError(str(exc)) from exc
    text = "\n\n".join(f"{s['heading']}\n{s['text']}" for s in sections)
    return text, sections


@dataclass(frozen=True)
class _JSONNumber:
    # Constructed only by json.loads numeric hooks, after JSON grammar validation.
    token: str


def _render_json_value(value: Any) -> str:
    if isinstance(value, _JSONNumber):
        return value.token
    if isinstance(value, list):
        return "[" + ", ".join(_render_json_value(item) for item in value) + "]"
    if isinstance(value, dict):
        return (
            "{"
            + ", ".join(
                json.dumps(key, ensure_ascii=False) + ": " + _render_json_value(item)
                for key, item in value.items()
            )
            + "}"
        )
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def extract_json(raw: bytes) -> tuple[str, list[dict[str, object]]]:
    """KB objects only; strictness here does not change manifests or SQL reference imports."""

    def object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise IngestionError("json_duplicate_key")
            result[key] = value
        return result

    def reject_constant(value: str) -> Any:
        raise ValueError("nonstandard_json_constant")

    try:
        data = json.loads(
            raw,
            object_pairs_hook=object_pairs,
            parse_constant=reject_constant,
            parse_int=_JSONNumber,
            parse_float=_JSONNumber,
        )
        if not isinstance(data, dict) or not data:
            raise IngestionError("json_nonempty_object_required")
        sections: list[dict[str, object]] = [
            {
                "heading": key,
                "level": 1,
                "text": _render_json_value(value),
            }
            for key, value in data.items()
        ]
        text = "\n\n".join(
            "\n".join(str(v) for v in (s["heading"], s["text"]) if v) for s in sections
        )
        text.encode("utf-8")
        if "\x00" in text:
            raise IngestionError("json_invalid_text")
        return text, sections
    except IngestionError:
        raise
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise IngestionError("json_parse_error") from exc


def read_manifest(path: Path) -> list[dict[str, Any]]:
    try:
        entries = json.loads(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise IngestionError("unreadable_manifest") from exc
    if not isinstance(entries, list) or not all(isinstance(item, dict) for item in entries):
        raise IngestionError("invalid_manifest")
    return entries


@dataclass
class DocumentInput:
    values: dict[str, Any]
    admitted: bool
    trusted: bool


def prepare_metadata(manifest: Path, filename: str, entries: list[dict[str, Any]]) -> DocumentInput:
    root = manifest.resolve().parent
    path = (root / filename).resolve()
    if Path(filename).is_absolute() or not path.is_relative_to(root):
        raise IngestionError("path_outside_manifest_directory")
    if path.suffix.lower() not in {".md", ".csv", ".xlsx", ".docx", ".pdf", ".json", ".png"}:
        raise IngestionError("unsupported_format")
    relative = path.relative_to(root).as_posix()
    matches = [item for item in entries if item.get("file") == relative]
    if len(matches) > 1:
        raise IngestionError("ambiguous_manifest_entry")
    metadata = matches[0] if matches else {}
    source_id = _string(metadata, "source_id") or f"{_label(manifest)}#{relative}"
    expected = _string(metadata, "content_hash") or _string(metadata, "sha256")
    scope = _string(metadata, "scope")
    if scope is not None and re.fullmatch(r"all|client:[1-9][0-9]*", scope) is None:
        raise IngestionError("invalid_scope")
    manifest_status = _string(metadata, "status")
    status = manifest_status or "quarantine"
    reasons: list[str] = []
    if not matches:
        reasons.append("missing_metadata")
    if expected is None:
        reasons.append("missing_hash")
    if scope is None:
        reasons.append("missing_scope")
    if manifest_status != "published":
        reasons.append("not_published")
    if reasons:
        status = "quarantine"
    start, end = _date(metadata, "valid_from"), _date(metadata, "valid_to")
    if start is not None and end is not None and end <= start:
        raise IngestionError("invalid_validity_period")
    return DocumentInput(
        {
            "source_id": source_id,
            "version": _string(metadata, "version"),
            "content_hash": expected,
            "filename": _label(path),
            "section": None,
            "access_scope": scope,
            "status": status,
            "valid_from": start,
            "valid_to": end,
            "applies_to": _string(metadata, "applies_to"),
            "manifest_source": _label(manifest),
            "manifest_status": manifest_status,
            "ingestion_reason": ";".join(reasons) or None,
        },
        admitted=status == "published",
        trusted=bool(matches),
    )


def prepare_text(document: DocumentInput, pdf_ocr: str = "off") -> None:
    values = document.values
    path = PROJECT_ROOT / values["filename"]
    try:
        raw = path.read_bytes()
    except FileNotFoundError as exc:
        raise IngestionError("file_not_found") from exc
    except OSError as exc:
        raise IngestionError("file_unreadable") from exc
    digest = hashlib.sha256(raw).hexdigest()
    if values["content_hash"] is not None and values["content_hash"] != digest:
        raise IngestionError("content_hash_mismatch")
    parser = {
        ".md": extract_markdown,
        ".csv": extract_csv,
        ".xlsx": extract_xlsx,
        ".docx": extract_docx,
        ".pdf": extract_pdf,
        ".json": extract_json,
        ".png": extract_png,
    }[path.suffix.lower()]
    content, sections = (
        extract_pdf(raw, pdf_ocr=pdf_ocr) if path.suffix.lower() == ".pdf" else parser(raw)
    )
    if any(s.get("quality_review_required") for s in sections):
        values["status"] = "quarantine"
        document.admitted = False
        values["ingestion_reason"] = ";".join(
            filter(None, [values["ingestion_reason"], "ocr_quality_review_required"])
        )
    missing = [str(s["table_row"]) for s in sections if s.get("missing_price")]
    if missing:
        values["ingestion_reason"] = ";".join(
            filter(
                None, [values["ingestion_reason"], "ocr_missing_price: rows=" + ",".join(missing)]
            )
        )
    values.update(content_hash=digest, text=content, sections=sections)


async def existing_document(session: AsyncSession, values: dict[str, Any]) -> KBDocument | None:
    query = select(KBDocument).where(KBDocument.source_id == values["source_id"])
    if values["version"] is None:
        # Serialize importer writes even when no row exists. A nonunique index preserves
        # legacy duplicates; these require explicit resolution, never an arbitrary winner.
        identity = json.dumps([values["source_id"], values["filename"]])
        await session.execute(
            sql_text("SELECT pg_advisory_xact_lock(hashtextextended(:identity, 0))"),
            {"identity": identity},
        )
        query = query.where(KBDocument.version.is_(None), KBDocument.filename == values["filename"])
    else:
        query = query.where(KBDocument.version == values["version"])
    matches = (await session.scalars(query.with_for_update())).all()
    if len(matches) > 1:
        raise IngestionError("ambiguous_document_identity")
    return matches[0] if matches else None


async def restrict_after_file_error(session: AsyncSession, document: DocumentInput) -> bool:
    """Only trusted, validated metadata may reduce existing access without verified text."""
    if not document.trusted:
        return False
    values = document.values
    async with session.begin():
        current = await existing_document(session, values)
        if current is None:
            return False
        scope = values["access_scope"]
        # Never publish, broaden NULL, or switch between clients after a file failure.
        if values["status"] != "published" or scope is None:
            current.status = "quarantine"
            current.access_scope = None
        elif current.status == "published" and current.access_scope == "all" and scope != "all":
            current.access_scope = scope
        else:
            return False
        current.manifest_source = values["manifest_source"]
        current.manifest_status = values["manifest_status"]
        current.ingestion_reason = values["ingestion_reason"]
    return True


async def save_document(session: AsyncSession, values: dict[str, Any]) -> int:
    async with session.begin():
        if values["version"] is None:
            current = await existing_document(session, values)
            if current is None:
                current = KBDocument(**values)
                session.add(current)
            else:
                for key, value in values.items():
                    setattr(current, key, value)
            await session.flush()
            return current.id
        statement = insert(KBDocument).values(**values)
        statement = statement.on_conflict_do_update(
            constraint="uq_kb_documents_source_version",
            set_={key: statement.excluded[key] for key in values if key != "source_id"},
        )
        return (await session.execute(statement.returning(KBDocument.id))).scalar_one()


async def ingest_markdown(
    session: AsyncSession, manifest: Path, filenames: list[str], *, pdf_ocr: str = "off"
) -> dict[str, Any]:
    entries = await asyncio.to_thread(read_manifest, manifest)
    reports: list[dict[str, Any]] = []
    for filename in filenames:
        report: dict[str, Any] = {"manifest": _label(manifest), "file": filename}
        try:
            document = await asyncio.to_thread(prepare_metadata, manifest, filename, entries)
            try:
                await asyncio.to_thread(prepare_text, document, pdf_ocr)
            except IngestionError:
                report["access_restricted"] = await restrict_after_file_error(session, document)
                raise
            values = document.values
            doc_id = await save_document(session, values)
            report.update(
                outcome="loaded",
                document_id=doc_id,
                source_id=values["source_id"],
                version=values["version"],
                status=values["status"],
                admitted=document.admitted,
                reason=values["ingestion_reason"],
                sections=len(values["sections"]),
                content_hash=values["content_hash"],
            )
        except IngestionError as exc:
            report.update(outcome="error", admitted=False, reason=str(exc))
        except SQLAlchemyError:
            report.update(outcome="error", admitted=False, reason="database_error")
        reports.append(report)
    failed = sum(row["outcome"] == "error" for row in reports)
    return {
        "loaded": len(reports) - failed,
        "failed": failed,
        "incomplete": failed > 0,
        "reports": reports,
    }
