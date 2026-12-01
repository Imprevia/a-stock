"""Explicit personal ledger operations and local read endpoints."""

from __future__ import annotations

from calendar import monthrange
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from pydantic import Field, StringConstraints
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from ....application.commands.trading_pnl import PnlCommandError
from ....domain.models.trading_pnl import (
    MAX_IMAGE_BYTES, MAX_IMAGES, EvidenceBatch, FundingConfirmation, LedgerDate, LedgerInput, LedgerUnavailable, Opening,
    ScreenshotError, Security, Trade,
)
from ..dependencies import _request_container


DraftId = Annotated[str, Path(pattern=r"^[a-f0-9]{32}$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Month = Annotated[str, Query(pattern=r"^20[0-9]{2}-(0[1-9]|1[0-2])$")]


class DraftEdit(LedgerInput):
    digest: Digest
    row_number: Annotated[int, Field(ge=0, lt=120)]
    fields: Annotated[dict, Field(max_length=30)]
    name_edited: bool | None = None


class Decision(DraftEdit):
    decision: Literal["add", "skip", "keep-distinct"]


class Review(LedgerInput):
    rows: Annotated[list[DraftEdit], Field(max_length=MAX_IMAGES * 120)]


class Confirm(LedgerInput):
    revision: Annotated[int, Field(ge=0)]
    key: Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{16,100}$")]
    rows: Annotated[list[Decision], Field(min_length=1, max_length=MAX_IMAGES * 120)]


class LedgerDateRange(LedgerInput):
    start: LedgerDate
    end: LedgerDate
    revision: Annotated[int, Field(ge=0)]


class FuyaoBackfill(LedgerDateRange):
    scope: Literal["valuations", "review-closes"] = "valuations"
    preview: bool = False


class Coverage(LedgerDateRange):
    kind: Literal["complete", "no-trades"]

class BatchCoverage(LedgerInput):
    dates: Annotated[list[LedgerDate], Field(min_length=1, max_length=MAX_IMAGES * 120)]
    revision: Annotated[int, Field(ge=0)]


class Correction(LedgerInput):
    trade: Trade
    revision: Annotated[int, Field(ge=0)]
    keep_distinct: bool = False


class ReviewNote(LedgerInput):
    text: Annotated[str, StringConstraints(max_length=1000, pattern=r"^[^\x00]*$")]
    revision: Annotated[int, Field(ge=0, lt=2**63 - 1)]


def _no_cache(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/api/trading-pnl", tags=["Personal trading ledger"], dependencies=[Depends(_no_cache)])


def _service(request: Request, *, write: bool = False):
    container = _request_container(request)
    service = container.commands.trading_pnl if write else container.reads.trading_pnl
    if service is None:
        raise HTTPException(503, "个人台账需要 PostgreSQL 环境")
    return service


def _call(operation, *args):
    try:
        return operation(*args)
    except PnlCommandError as exc:
        raise HTTPException(exc.status, exc.detail) from exc
    except ScreenshotError as exc:
        raise HTTPException(422, str(exc)) from exc
    except LedgerUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc


async def _bounded_upload(request: Request):
    maximum = (MAX_IMAGE_BYTES + 8192) * MAX_IMAGES
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > maximum:
            raise MultiPartException("截图批次超过上传限制")
        yield chunk


@router.get("/months/{month}")
def month_summary(request: Request, month: Annotated[str, Path(pattern=r"^20[0-9]{2}-(0[1-9]|1[0-2])$")]):
    year, number = (int(part) for part in month.split("-"))
    return _call(_service(request).month, year, number)


def _month_bounds(month: str) -> tuple[date, date]:
    start = date.fromisoformat(f"{month}-01")
    return start, start.replace(day=monthrange(start.year, start.month)[1])


@router.get("/trades")
def trade_records(request: Request, month: Month, before_date: LedgerDate | None = None,
                  before_id: Annotated[int, Query(gt=0, le=2**63 - 1)] | None = None,
                  limit: Annotated[int, Query(ge=1, le=100)] = 50):
    start, end = _month_bounds(month)
    if (before_date is None) != (before_id is None) or before_date is not None and not start <= before_date <= end:
        raise HTTPException(422, "分页游标须包含所选月份的日期和记录编号")
    before = (before_date, before_id) if before_date is not None and before_id is not None else None
    return _call(_service(request).trades, start, end, before, limit)


@router.get("/details")
def review_details(request: Request, month: Month):
    return _call(_service(request).details, *_month_bounds(month))


@router.put("/details/{day}/{security}/note")
def save_review_note(request: Request, day: LedgerDate, security: Security, data: ReviewNote):
    return _call(_service(request, write=True).save_review_note, day, security, data.text, data.revision,
                 _service(request).settled_through())


@router.get("/days/{day}")
def day_details(request: Request, day: date, after: Annotated[int, Query(ge=0)] = 0, limit: Annotated[int, Query(ge=1, le=100)] = 50):
    if not date(2000, 1, 1) <= day <= date(2099, 12, 31):
        raise HTTPException(422, "交易日期超出支持范围")
    return _call(_service(request).day, day, after, limit)


@router.post("/drafts")
async def upload_screenshots(request: Request):
    if not request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
        raise HTTPException(415, "请上传截图文件")
    service = _service(request, write=True)
    try:
        form = await MultiPartParser(request.headers, _bounded_upload(request), max_files=MAX_IMAGES, max_fields=0).parse()
    except MultiPartException as exc:
        raise HTTPException(422, "请上传最多 6 张、每张不超过 5 MB 的截图") from exc
    try:
        files = [item for key, item in form.multi_items() if key == "images" and isinstance(item, UploadFile)]
        if not files or len(files) != len(form.multi_items()):
            raise HTTPException(422, "请用 images 字段上传截图")
        blobs = [await item.read(MAX_IMAGE_BYTES + 1) for item in files]
        if any(not blob or len(blob) > MAX_IMAGE_BYTES for blob in blobs):
            raise HTTPException(422, "每张截图限 5 MB")
    finally:
        await form.close()
    return await run_in_threadpool(_call, service.upload, blobs)


@router.get("/drafts/{identifier}")
def get_draft(request: Request, identifier: DraftId):
    return _call(_service(request, write=True).preview, identifier, [])


@router.get("/drafts/{identifier}/images/{digest}")
def get_preview_image(request: Request, identifier: DraftId, digest: Digest):
    content = _call(_service(request, write=True).preview_image, identifier, digest)
    return Response(content, media_type="image/jpeg", headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.post("/drafts/{identifier}/preview")
def preview_edits(request: Request, identifier: DraftId, data: Review):
    return _call(_service(request, write=True).preview, identifier, [row.model_dump() for row in data.rows])


@router.post("/drafts/{identifier}/confirm")
def confirm_draft(request: Request, identifier: DraftId, data: Confirm):
    return _call(_service(request, write=True).confirm, identifier, data.key, data.revision,
                 [row.model_dump(exclude={"name_edited"}) for row in data.rows])


def _calculation(request: Request):
    service = _request_container(request).commands.trading_pnl_calculation
    if service is None:
        raise HTTPException(503, "个人台账需要 PostgreSQL 环境")
    return service


@router.post("/calculations/{batch_id}")
def calculate_pnl(request: Request, batch_id: DraftId):
    return _call(_calculation(request).run, batch_id)


@router.get("/calculations/{batch_id}")
def calculation_status(request: Request, batch_id: DraftId):
    return _call(_calculation(request).status, batch_id)


@router.post("/opening")
def configure_opening(request: Request, data: Opening):
    return _call(_service(request, write=True).opening, data)


@router.post("/coverage")
def confirm_coverage(request: Request, data: Coverage):
    return _call(_service(request, write=True).cover, data.start, data.end, data.kind, data.revision)

@router.get("/batches/{batch_id}/coverage")
def batch_coverage(request: Request, batch_id: DraftId):
    result = _call(_service(request).batch_coverage, batch_id)
    if result is None:
        raise HTTPException(404, "找不到有新增记录的入账批次")
    return result


@router.post("/batches/{batch_id}/coverage")
def confirm_batch_coverage(request: Request, batch_id: DraftId, data: BatchCoverage):
    return _call(_service(request, write=True).cover_batch, batch_id, data.dates, data.revision)


@router.post("/funding")
def confirm_funding(request: Request, data: FundingConfirmation):
    return _call(_service(request, write=True).confirm_funding, data, _service(request).settled_through())


@router.post("/trades/{identifier}/correction")
def correct_trade(request: Request, identifier: Annotated[int, Path(gt=0)], data: Correction):
    return _call(_service(request, write=True).correct, identifier, data.trade, data.revision, data.keep_distinct)


@router.post("/evidence")
def import_local_evidence(request: Request, data: EvidenceBatch):
    return _call(_service(request, write=True).import_evidence, data)


@router.post("/evidence/fuyao")
def backfill_fuyao_evidence(request: Request, data: FuyaoBackfill):
    service = _request_container(request).commands.trading_pnl_backfill
    if service is None:
        raise HTTPException(503, "个人台账需要 PostgreSQL 环境")
    if data.scope == "review-closes":
        return _call(service.run_review, data.start, data.end, data.revision, data.preview)
    if data.preview:
        raise HTTPException(422, "仅逐股收盘价补齐支持预检")
    return _call(service.run, data.start, data.end, data.revision)
