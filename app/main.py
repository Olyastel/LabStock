"""LabStock API. Quantities are stored as integer thousandths."""
import fcntl
import json
import logging
import os
import tempfile
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

DATA_FILE = Path(os.getenv("DATA_FILE", "/data/labstock.json"))
LOCAL_ZONE = ZoneInfo(os.getenv("REPORT_TIMEZONE", "Europe/Moscow"))
UNITS = {"шт.", "уп.", "г", "кг", "мл", "л", "м"}
WHOLE_UNITS = {"шт.", "уп."}
MAX_QUANTITY = Decimal(os.getenv("MAX_QUANTITY", "1000000000"))
log = logging.getLogger("uvicorn.error")
app = FastAPI(title="LabStock API", version="1.0")


def fail(message, status=422):
    raise HTTPException(status_code=status, detail=message)


def ticks(value, unit):
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number < 0 or number > MAX_QUANTITY:
            raise ValueError
        scaled = number * 1000
        if scaled != scaled.to_integral_value():
            fail("Допускается не более трёх знаков после запятой")
        if unit in WHOLE_UNITS and number != number.to_integral_value():
            fail("Для шт. и уп. допускаются только целые количества")
        return int(scaled)
    except (InvalidOperation, ValueError):
        fail(f"Количество должно быть числом от 0 до {MAX_QUANTITY}")


def amount(value):
    return value // 1000 if value % 1000 == 0 else float(Decimal(value) / 1000)


def clean(value, label):
    result = value.strip()
    if not result:
        fail(f"Поле «{label}» обязательно")
    return result


def load():
    if not DATA_FILE.exists():
        return {"version": 2, "items": [], "operations": []}
    data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    if isinstance(data, list):
        migrated = []
        for row in data:
            if row.get("quantity") != 0 or row["unit"] not in UNITS:
                raise ValueError("Данные старого формата требуют ручной миграции")
            migrated.append({"id": row["id"], "name": row["name"],
                             "unit": row["unit"],
                             "minimum_ticks": ticks(row["minimum"], row["unit"])})
        data = {"version": 2, "items": migrated, "operations": []}
    if data.get("version") != 2 or not isinstance(data.get("items"), list) or not isinstance(data.get("operations"), list):
        raise ValueError("Неизвестный формат хранилища")
    ids = set()
    for row in data["items"]:
        if type(row["id"]) is not int or row["id"] in ids or row["unit"] not in UNITS or not row["name"].strip():
            raise ValueError("Некорректная карточка")
        ids.add(row["id"])
        if type(row["minimum_ticks"]) is not int or row["minimum_ticks"] < 0:
            raise ValueError("Некорректный порог")
    seen = set()
    balances = dict.fromkeys(ids, 0)
    for op in data["operations"]:
        if op["id"] in seen or op["item_id"] not in ids or op["kind"] not in {"receipt", "issue"}:
            raise ValueError("Некорректная операция")
        seen.add(op["id"])
        if type(op["quantity_ticks"]) is not int or op["quantity_ticks"] <= 0 or not op["basis"].strip():
            raise ValueError("Некорректное количество или основание")
        if datetime.fromisoformat(op["timestamp"]).tzinfo is None:
            raise ValueError("Время операции без часового пояса")
        balances[op["item_id"]] += signed(op)
        if balances[op["item_id"]] < 0:
            raise ValueError("История приводит к отрицательному остатку")
    return data


def save(data):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=DATA_FILE.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, DATA_FILE)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@contextmanager
def storage(write=False):
    try:
        DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(str(DATA_FILE) + ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                data = load()
                yield data
                if write:
                    save(data)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
    except HTTPException:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        log.exception("Ошибка доступа к хранилищу LabStock")
        fail("Хранилище недоступно или повреждено. Проверьте журналы API. Успех операции не подтверждён.", 503)


def get_item(data, item_id):
    for row in data["items"]:
        if row["id"] == item_id:
            return row
    fail("Материал не найден", 404)


def signed(op):
    return op["quantity_ticks"] * (1 if op["kind"] == "receipt" else -1)


def balance(data, item_id):
    return sum(signed(op) for op in data["operations"] if op["item_id"] == item_id)


def item_view(data, row):
    stock = balance(data, row["id"])
    return {"id": row["id"], "name": row["name"], "unit": row["unit"],
            "minimum": amount(row["minimum_ticks"]), "quantity": amount(stock),
            "low_stock": stock < row["minimum_ticks"],
            "deficit": amount(max(0, row["minimum_ticks"] - stock))}


def op_view(op):
    return {key: value for key, value in op.items() if key != "quantity_ticks"} | {"quantity": amount(op["quantity_ticks"])}


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ItemInput(Input):
    name: str = Field(min_length=1, max_length=100)
    unit: str = Field(min_length=1, max_length=20)
    minimum: Decimal = Field(default=Decimal(0), ge=0, allow_inf_nan=False)


class MinimumInput(Input):
    minimum: Decimal = Field(ge=0, allow_inf_nan=False)


class MovementInput(Input):
    item_id: int = Field(strict=True, gt=0)
    kind: str
    quantity: Decimal = Field(gt=0, allow_inf_nan=False)
    basis: str = Field(min_length=1, max_length=300)
    comment: str = Field(default="", max_length=1000)


@app.get("/api/health")
def health():
    with storage():
        # Check that creating files on the data volume is possible.
        with tempfile.TemporaryFile(dir=DATA_FILE.parent) as probe:
            probe.write(b"ok")
            probe.flush()
    return {"status": "ok", "service": "labstock-api"}


@app.get("/api/units")
def units():
    return {"units": sorted(UNITS), "integer_units": sorted(WHOLE_UNITS), "precision": 3}


@app.get("/api/items")
def list_items(q: str = Query(default="", max_length=100)):
    with storage() as data:
        query = q.strip().casefold()
        return [item_view(data, row) for row in data["items"]
                if not query or query in row["name"].casefold() or query == str(row["id"])]


@app.post("/api/items", status_code=201)
def create_item(item: ItemInput):
    name = clean(item.name, "Название")
    unit = item.unit.strip()
    if unit not in UNITS:
        fail("Выберите единицу: шт., уп., г, кг, мл, л, м")
    minimum = ticks(item.minimum, unit)
    with storage(write=True) as data:
        if any(row["name"].casefold() == name.casefold() for row in data["items"]):
            fail("Материал с таким названием уже есть", 409)
        row = {"id": max((r["id"] for r in data["items"]), default=0) + 1,
               "name": name, "unit": unit, "minimum_ticks": minimum}
        data["items"].append(row)
        result = item_view(data, row)
    return result


@app.patch("/api/items/{item_id}/minimum")
def change_minimum(item_id: int, request: MinimumInput):
    with storage(write=True) as data:
        row = get_item(data, item_id)
        row["minimum_ticks"] = ticks(request.minimum, row["unit"])
        result = item_view(data, row)
    return result


@app.post("/api/operations", status_code=201)
def register_movement(request: MovementInput):
    if request.kind not in {"receipt", "issue"}:
        fail("Тип операции: receipt (поступление) или issue (выдача)")
    basis = clean(request.basis, "Источник или назначение")
    with storage(write=True) as data:
        row = get_item(data, request.item_id)
        quantity = ticks(request.quantity, row["unit"])
        stock = balance(data, row["id"])
        if request.kind == "issue" and quantity > stock:
            fail(f"Недостаточно материала: доступно {amount(stock)} {row['unit']}", 409)
        if request.kind == "receipt" and stock + quantity > int(MAX_QUANTITY * 1000):
            fail("Превышен допустимый максимальный остаток")
        op = {"id": str(uuid4()), "item_id": row["id"],
              "timestamp": datetime.now(timezone.utc).isoformat(),
              "kind": request.kind, "quantity_ticks": quantity,
              "basis": basis, "comment": request.comment.strip()}
        data["operations"].append(op)
        result = {"operation": op_view(op), "item": item_view(data, row)}
    log.info("Движение сохранено: %s %s материал=%s", op["id"], op["kind"], op["item_id"])
    return result


def bounds(start, end):
    if start and end and start > end:
        fail("Начальная дата должна быть не позже конечной")
    if end == date.max:
        fail("Конечная дата должна быть раньше 9999-12-31")
    left = datetime.combine(start, time.min, LOCAL_ZONE) if start else None
    right = datetime.combine(end + timedelta(days=1), time.min, LOCAL_ZONE) if end else None
    return left, right


def in_period(op, left, right):
    instant = datetime.fromisoformat(op["timestamp"])
    return (left is None or instant >= left) and (right is None or instant < right)


@app.get("/api/operations")
def history(item_id: int | None = None, start: date | None = None, end: date | None = None):
    left, right = bounds(start, end)
    with storage() as data:
        if item_id is not None:
            get_item(data, item_id)
        return [op_view(op) for op in data["operations"]
                if (item_id is None or op["item_id"] == item_id) and in_period(op, left, right)]


@app.get("/api/report")
def report(item_id: int, start: date, end: date):
    left, right = bounds(start, end)
    with storage() as data:
        row = get_item(data, item_id)
        operations = [op for op in data["operations"] if op["item_id"] == item_id]
        opening = sum(signed(op) for op in operations if datetime.fromisoformat(op["timestamp"]) < left)
        selected = [op for op in operations if in_period(op, left, right)]
        receipts = sum(op["quantity_ticks"] for op in selected if op["kind"] == "receipt")
        issues = sum(op["quantity_ticks"] for op in selected if op["kind"] == "issue")
        return {"item_id": item_id, "name": row["name"], "unit": row["unit"],
                "start": start, "end": end, "timezone": str(LOCAL_ZONE),
                "opening": amount(opening), "receipts": amount(receipts),
                "issues": amount(issues), "closing": amount(opening + receipts - issues),
                "operations": [op_view(op) for op in selected]}
