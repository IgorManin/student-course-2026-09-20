"""Проверка всей партии до SQL upsert. Эталоны и документы не читаются."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.reference import Client, Price, ServiceZone

Kind = Literal["clients", "price", "zones"]
MODELS = {"clients": Client, "price": Price, "zones": ServiceZone}
KEYS = {"clients": "client_id", "price": "code", "zones": "district"}


class ImportFormatError(ValueError):
    """Некорректный файл целиком; импорт не начинается."""


class RowError(ValueError):
    """Стабильный reason непригодной строки, без персональных значений."""


def normalize_district(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def _text(row: dict[str, Any], key: str, *, required: bool = True) -> str | None:
    value = row.get(key)
    if value is None or value == "":
        if required:
            raise RowError(f"missing_{key}")
        return None
    if not isinstance(value, str):
        raise RowError(f"invalid_{key}")
    if "\x00" in value:
        raise RowError(f"nul_in_{key}")
    value = value.strip()
    if not value:
        if required:
            raise RowError(f"missing_{key}")
        return None
    return value


def _key(kind: Kind, row: dict[str, Any]) -> str | int:
    if kind == "clients":
        value = row.get("client_id")
        if type(value) is not int or not 0 < value < 2**63:
            raise RowError("invalid_client_id")
        return int(value)
    value = _text(row, KEYS[kind])
    if value is None:  # _text(required=True) уже отклоняет пустое значение.
        raise RowError(f"missing_{KEYS[kind]}")
    return normalize_district(value) if kind == "zones" else value


def _active(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in ("true", "false", "0", "1"):
        return value.strip().lower() in ("true", "1")
    raise RowError("invalid_active")


def _price(value: object) -> Decimal:
    if value is None or (isinstance(value, str) and not value.strip()):
        raise RowError("missing_price")
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise RowError("invalid_price")
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise RowError("invalid_price") from exc
    if not result.is_finite():
        raise RowError("invalid_price")
    if result < 0:
        raise RowError("negative_price")
    if result >= Decimal("1000000000000"):
        raise RowError("price_out_of_range")
    if result != result.quantize(Decimal("0.01")):
        raise RowError("price_precision")
    return result


def _values(kind: Kind, row: dict[str, Any], key: str | int) -> dict[str, Any]:
    if kind == "clients":
        return {
            "client_id": key,
            "name": _text(row, "name"),
            "phone": _text(row, "phone"),
            "access_identity": _text(row, "access_identity", required=False),
        }
    if kind == "price":
        price = _price(row.get("price"))
        active = _active(row.get("active"))
        return {
            "code": key,
            "price": price,
            "active": active,
            "category": _text(row, "category", required=False),
            "name": _text(row, "name", required=active),
            "unit": _text(row, "unit", required=active),
            "version": _text(row, "version", required=False),
        }
    return {
        "district": key,
        "active": _active(row.get("active")),
        "note": _text(row, "note", required=False),
        "version": _text(row, "version", required=False),
    }


@dataclass
class Issue:
    source: str
    row: int  # Позиция объекта в JSON-массиве, начиная с 1.
    key: str | int | None
    reason: str
    admitted: bool = False
    validation_reason: str | None = None


@dataclass
class Batch:
    kind: Kind
    source: str
    source_hash: str
    total: int
    values: list[dict[str, Any]] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)

    def report(self) -> dict[str, Any]:
        conflicts = sum(issue.reason == "conflicting_duplicate" for issue in self.issues)
        incomplete = any(issue.reason != "duplicate_row" for issue in self.issues)
        return {
            "table": MODELS[self.kind].__tablename__,
            "source": self.source,
            "source_hash": self.source_hash,
            "total": self.total,
            "loaded": len(self.values),
            "skipped": len(self.issues) - conflicts,
            "conflicting": conflicts,
            "incomplete": incomplete,
            "issues": [asdict(issue) for issue in sorted(self.issues, key=lambda x: x.row)],
        }


def prepare_batch(kind: Kind, path: Path) -> Batch:
    """Одна JSON-партия. Конфликтующий ключ целиком исключается до записи в БД."""
    try:
        raw = path.read_bytes()
        rows = json.loads(raw, parse_float=Decimal)
    except (OSError, ValueError) as exc:
        raise ImportFormatError(f"{path}: unreadable_json") from exc
    if not isinstance(rows, list):
        raise ImportFormatError(f"{path}: expected_array")
    batch = Batch(kind, str(path), hashlib.sha256(raw).hexdigest(), len(rows))
    groups: dict[str | int, list[tuple[int, dict[str, Any] | None, str | None]]] = defaultdict(list)
    for position, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            batch.issues.append(Issue(str(path), position, None, "expected_object"))
            continue
        try:
            key = _key(kind, row)
        except RowError as exc:
            batch.issues.append(Issue(str(path), position, None, str(exc)))
            continue
        try:
            groups[key].append((position, _values(kind, row, key), None))
        except RowError as exc:
            groups[key].append((position, None, str(exc)))

    for key, entries in groups.items():
        first = entries[0][1]
        conflict = len(entries) > 1 and (
            any(error for _, _, error in entries) or any(v != first for _, v, _ in entries)
        )
        for index, (position, values, error) in enumerate(entries):
            if conflict:
                batch.issues.append(
                    Issue(
                        str(path), position, key, "conflicting_duplicate", validation_reason=error
                    )
                )
            elif error:
                batch.issues.append(Issue(str(path), position, key, error))
            elif index:
                batch.issues.append(Issue(str(path), position, key, "duplicate_row"))
            elif values is not None:
                batch.values.append(
                    {
                        **values,
                        "source": str(path),
                        "source_row": position,
                        "source_hash": batch.source_hash,
                    }
                )
    return batch


async def import_batches(session: AsyncSession, batches: list[Batch]) -> list[dict[str, Any]]:
    """Транзакцией управляет вызывающий код; отчёт публикуется только после commit."""
    if len({batch.kind for batch in batches}) != len(batches):
        raise ImportFormatError("one_batch_per_reference_required")
    for batch in batches:
        model = MODELS[batch.kind]
        key = KEYS[batch.kind]
        # Один порядок ключей уменьшает риск взаимных блокировок параллельных импортов.
        for values in sorted(batch.values, key=lambda value: str(value[key])):
            statement = insert(model).values(**values)
            statement = statement.on_conflict_do_update(
                index_elements=[key],
                set_={column: statement.excluded[column] for column in values if column != key},
            )
            await session.execute(statement)
    return [batch.report() for batch in batches]
