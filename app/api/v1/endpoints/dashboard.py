from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import case, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from app.api.v1.endpoints.auth import RoleChecker
from app.db.database import get_db
from app.db.models import ClientInquiry, Project, Withdrawal, ClientInvoice

router = APIRouter()
allow_admin = RoleChecker(["CEO", "Admin"])


@router.get("/overview")
async def overview(db: AsyncSession = Depends(get_db), _=Depends(allow_admin)) -> Any:
    # Single query for ClientInquiry table
    total_leads = (await db.execute(select(func.count(ClientInquiry.id)))).scalar_one()

    # Single query for Withdrawal table
    pending_withdrawals = (await db.execute(select(func.count(Withdrawal.id)).where(Withdrawal.status == "pending"))).scalar_one()

    # Combined query for Project table (was 2 separate queries)
    proj_row = (await db.execute(
        select(
            func.count(case((Project.status.in_(["active", "in_progress"]), 1))).label("active"),
            func.count(case((Project.status == "completed", 1))).label("completed"),
        )
    )).first()
    active_projects = proj_row.active
    completed_projects = proj_row.completed

    # Combined query for ClientInvoice table (was 3 separate queries)
    inv_row = (await db.execute(
        select(
            func.coalesce(
                func.sum(case((ClientInvoice.status == "paid", ClientInvoice.total_amount))), 0
            ).label("total_revenue"),
            func.count(case((ClientInvoice.status.in_(["draft", "sent", "payment_pending"]), 1))).label("pending_invoices"),
            func.count(case((ClientInvoice.status == "paid", 1))).label("paid_invoices"),
        )
    )).first()
    total_revenue = inv_row.total_revenue
    pending_invoices = inv_row.pending_invoices
    paid_invoices = inv_row.paid_invoices

    return {
        "total_leads": total_leads,
        "active_projects": active_projects,
        "completed_projects": completed_projects,
        "pending_withdrawals": pending_withdrawals,
        "total_revenue": str(total_revenue),
        "pending_invoices": pending_invoices,
        "paid_invoices": paid_invoices,
    }


@router.get("/leads")
async def leads(db: AsyncSession = Depends(get_db), _=Depends(allow_admin)) -> Any:
    rows = await db.execute(select(ClientInquiry.status, func.count(ClientInquiry.id)).group_by(ClientInquiry.status))
    return {"pipeline": {status: count for status, count in rows.all()}}


@router.get("/projects")
async def projects(db: AsyncSession = Depends(get_db), _=Depends(allow_admin)) -> Any:
    rows = await db.execute(select(Project.status, func.count(Project.id)).group_by(Project.status))
    return {"projects": {status: count for status, count in rows.all()}}


@router.get("/revenue")
async def revenue(db: AsyncSession = Depends(get_db), _=Depends(allow_admin)) -> Any:
    # Combined query for ClientInvoice table (was 2 separate queries)
    rev_row = (await db.execute(
        select(
            func.coalesce(
                func.sum(case((ClientInvoice.status == "paid", ClientInvoice.total_amount))), 0
            ).label("paid_total"),
            func.coalesce(
                func.sum(case((ClientInvoice.status == "payment_pending", ClientInvoice.total_amount))), 0
            ).label("pending_total"),
        )
    )).first()
    return {"paid_revenue": str(rev_row.paid_total), "pending_revenue": str(rev_row.pending_total)}


@router.get("/payouts")
async def payouts(db: AsyncSession = Depends(get_db), _=Depends(allow_admin)) -> Any:
    rows = await db.execute(select(Withdrawal.status, func.count(Withdrawal.id)).group_by(Withdrawal.status))
    return {"withdrawals": {status: count for status, count in rows.all()}}
