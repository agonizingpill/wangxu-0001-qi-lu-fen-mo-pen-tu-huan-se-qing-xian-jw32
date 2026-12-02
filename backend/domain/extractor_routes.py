"""HTTP surface for the shared powder extractor's reservations."""
from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from domain.extractor_schedule import (ExtractorRegistration, OverrunReport, ReservationRequest,
                                       add_extractor, report_run, reserve, restore, schedule, start)

router = APIRouter(prefix="/extractors", tags=["抽粉机排程"])


@router.post("", status_code=201)
def register_extractor(body: ExtractorRegistration, _actor=Depends(allow("admin"))):
    with transaction() as conn:
        return add_extractor(conn, body)


@router.get("/{code}/schedule")
def list_schedule(code: str, _actor=Depends(allow())):
    with transaction() as conn:
        return {"extractor": code, "reservations": schedule(conn, code)}


@router.post("/{code}/reservations", status_code=201)
def book(code: str, body: ReservationRequest, _actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        result = reserve(conn, code, body)
        result["extractor"] = code
        return result


@router.post("/{code}/reservations/{reservation_id}/start")
def begin(code: str, reservation_id: int, _actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return start(conn, code, reservation_id)


@router.post("/{code}/run", status_code=201)
def finish_run(code: str, body: OverrunReport, _actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return report_run(conn, code, body)


@router.post("/{code}/restore")
def recover(code: str, _actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return {"extractor": code, "replaced": restore(conn, code)}
