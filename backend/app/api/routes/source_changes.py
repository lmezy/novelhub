from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import naive_now
from app.core.database import get_db
from app.models import CrawlTask, Source, SourceChange, User
from app.schemas.source_change import SourceChangeCreate, SourceChangeOut, SourceChangeReview
from app.services.auth import get_current_user, require_admin
from app.services.book_rating import apply_global_ratings, locked_global_ratings, refresh_rating_index
from app.services.source_patch import apply_source_patch

router = APIRouter(prefix="/source-changes", tags=["source-changes"])

#: Actions the API accepts.  ``update`` carries a field patch for an existing
#: source and is what an AI diagnosis proposal uses.
ACTIONS = ("create", "delete", "update")


async def _enqueue_global_sync(
    db: AsyncSession,
    source_id: str,
    user_id: str,
) -> None:
    task = CrawlTask(
        id=str(uuid4()),
        source=source_id,
        mode="discover_all",
        max_pages=0,
        status="pending",
        user_id=user_id,
    )
    db.add(task)
    await db.commit()


@router.get("", response_model=list[SourceChangeOut])
async def list_changes(
    status: str | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    q = select(SourceChange).order_by(SourceChange.created_at.desc())
    if status:
        q = q.where(SourceChange.status == status)
    if user.role == "user":
        q = q.where(SourceChange.user_id == user.id)
    result = await db.scalars(q)
    return list(result)


@router.post("", response_model=SourceChangeOut, status_code=201)
async def create_change(
    payload: SourceChangeCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if payload.action not in ACTIONS:
        raise HTTPException(
            status_code=400,
            detail="Action must be one of: create, delete, update",
        )
    if payload.action == "update" and not payload.source_id:
        raise HTTPException(status_code=400, detail="update requires source_id")

    if user.role in ("admin", "super_admin"):
        if payload.action == "create" and payload.source_data:
            sd = payload.source_data
            if await db.get(Source, sd.get("id")):
                raise HTTPException(status_code=409, detail="Source already exists")
            sd.setdefault("submitter_id", user.id)
            sd.setdefault("show_contributor", True)
            source = Source(**sd)
            db.add(source)
            await db.commit()
            await _enqueue_global_sync(db, sd["id"], user.id)
        elif payload.action == "delete" and payload.source_id:
            source = await db.get(Source, payload.source_id)
            if source:
                await db.delete(source)
                await db.commit()
        elif payload.action == "update" and payload.source_id:
            source = await db.get(Source, payload.source_id)
            if source is None:
                raise HTTPException(status_code=404, detail="Source not found")
            apply_source_patch(source, (payload.source_data or {}).get("patch"))
            await db.commit()
        change = SourceChange(
            id=str(uuid4()),
            user_id=user.id,
            action=payload.action,
            source_id=payload.source_id,
            source_data=payload.source_data,
            status="approved",
            reviewer_id=user.id,
            reviewed_at=naive_now(),
        )
        return change

    change = SourceChange(
        id=str(uuid4()),
        user_id=user.id,
        action=payload.action,
        source_id=payload.source_id,
        source_data={
            **(payload.source_data or {}),
            "submitter_id": user.id,
            "show_contributor": (payload.source_data or {}).get(
                "show_contributor",
                True,
            ),
        },
        status="pending",
    )
    db.add(change)
    await db.commit()
    await db.refresh(change)
    return change


@router.post("/{change_id}/review", response_model=SourceChangeOut)
async def review_change(
    change_id: str,
    payload: SourceChangeReview,
    reviewer: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    change = await db.get(SourceChange, change_id)
    if change is None:
        raise HTTPException(status_code=404, detail="Change not found")
    rating_books = {}
    if change.action == "confirm_r18" and change.source_data:
        # Match the sync worker's lock order. Another source may have joined the
        # review, or a book may have changed title or become private.
        data = change.source_data
        rating_books = await locked_global_ratings(db, data.get("book_ids") or [], data.get("title") or "")
        await db.refresh(change, attribute_names=["status", "source_data"], with_for_update=True)
        if change.source_data != data:
            raise HTTPException(status_code=409, detail="Rating conflict changed. Refresh before reviewing.")
    if change.status != "pending":
        raise HTTPException(status_code=400, detail="Change already reviewed")

    if payload.action == "approve":
        if change.action == "create" and change.source_data:
            sd = change.source_data
            if not await db.get(Source, sd.get("id")):
                sd.setdefault("submitter_id", change.user_id)
                sd.setdefault("show_contributor", True)
                source = Source(**sd)
                db.add(source)
        elif change.action == "delete" and change.source_id:
            source = await db.get(Source, change.source_id)
            if source:
                await db.delete(source)
        elif change.action == "update" and change.source_id:
            source = await db.get(Source, change.source_id)
            if source is None:
                raise HTTPException(status_code=404, detail="Source not found")
            applied = apply_source_patch(source, (change.source_data or {}).get("patch"))
            logger.info(
                "Applied source update proposal {} to {}: {}",
                change.id, change.source_id, applied,
            )
        change.status = "approved"
    elif payload.action == "reject":
        change.status = "rejected"
    else:
        raise HTTPException(status_code=400, detail="Review action must be 'approve' or 'reject'")

    affected = set()
    if rating_books:
        original = change.source_data.get("original_r18") or {}
        ratings = (
            dict.fromkeys(rating_books, True) if payload.action == "approve"
            else {key: bool(original[key]) for key in rating_books if key in original}
        )
        affected = await apply_global_ratings(db, ratings)

    change.reviewer_id = reviewer.id
    change.review_note = payload.note
    change.reviewed_at = naive_now()
    await db.commit()
    await db.refresh(change)
    await refresh_rating_index(db, affected)
    if payload.action == "approve" and change.action == "create" and change.source_data:
        await _enqueue_global_sync(db, change.source_data["id"], reviewer.id)
    return change
