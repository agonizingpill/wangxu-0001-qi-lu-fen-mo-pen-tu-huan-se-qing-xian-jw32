"""Serialise booth changeovers onto the one shared powder extractor.

The extractor is a single machine, so two booths cannot purge at the same time.
Planning picks the shortest same-direction purge that keeps the carryover risk
below the live threshold; the booking then places that duration in the first
gap the machine can still finish.  Two plans submitted together therefore never
overlap: whoever books second slides to the earliest slot where it can finish.

A cleanout that runs past its reservation holds the machine until the end of
the shift and voids every reservation that could no longer start on time.  The
displaced plans return in their original sequence and with their original
durations.  Recovery only re-reads the durable voided rows, so retrying after an
interruption never adds occupancy.
"""
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from core.errors import DomainError
from domain.changeover_book import find_changeover
from domain.grade_policy import CONTAMINATION_THRESHOLD, Phase
from domain.risk_model import choose_purge_duration, planned_risk, reference_rows

DEFAULT_TIMEZONE = "Asia/Shanghai"


def utc(moment):
    if moment is None:
        return None
    if moment.tzinfo is None:
        raise DomainError(422, "Times must include an offset")
    return moment.astimezone(timezone.utc)


class ExtractorRegistration(BaseModel):
    code: str = Field(min_length=3, max_length=50, pattern=r"^[A-Z0-9][A-Z0-9-]+$")
    name: str = Field(min_length=3, max_length=80)
    shift_start: time = time(8, 0)
    shift_end: time = time(17, 0)
    timezone: str = Field(default=DEFAULT_TIMEZONE, min_length=1, max_length=40)


class ReservationRequest(BaseModel):
    changeover_code: str = Field(min_length=3, max_length=50)
    requested_start: datetime | None = None


class OverrunReport(BaseModel):
    finished_at: datetime


def add_extractor(conn, body):
    try:
        ZoneInfo(body.timezone)
    except Exception:
        raise DomainError(422, "Unknown timezone") from None
    if body.shift_end <= body.shift_start:
        raise DomainError(422, "The shift must end after it starts")
    return conn.execute(
        """
        INSERT INTO powder_extractors(code,name,shift_start,shift_end,timezone)
        VALUES (%s,%s,%s,%s,%s) RETURNING *
        """,
        (body.code, body.name, body.shift_start, body.shift_end, body.timezone),
    ).fetchone()


def find_extractor(conn, code, *, lock=False):
    record = conn.execute(
        "SELECT * FROM powder_extractors WHERE code=%s" + (" FOR UPDATE" if lock else ""), (code,),
    ).fetchone()
    if record is None:
        raise DomainError(404, "Powder extractor not found")
    return record


def shift_window(extractor, moment):
    """The first working window whose shift end is still ahead of the moment."""
    zone = ZoneInfo(extractor["timezone"])
    local = utc(moment).astimezone(zone)
    for offset in (-1, 0, 1, 2):
        day = local.date() + timedelta(days=offset)
        start = datetime.combine(day, extractor["shift_start"], tzinfo=zone)
        end = datetime.combine(day, extractor["shift_end"], tzinfo=zone)
        if end > local:
            return start, end
    raise DomainError(409, "No extractor shift covers the requested time")


def live_reservations(conn, extractor_code, *, lock=False):
    return conn.execute(
        "SELECT * FROM extractor_reservations WHERE extractor_code=%s "
        "AND status IN ('active','running') ORDER BY scheduled_start,id" + (" FOR UPDATE" if lock else ""),
        (extractor_code,),
    ).fetchall()


def lock_reservation(conn, reservation_id):
    """Serialise two callers that might both act on the same reservation row."""
    return conn.execute(
        "SELECT * FROM extractor_reservations WHERE id=%s FOR UPDATE", (reservation_id,),
    ).fetchone()


def running_reservation(conn, extractor_code):
    return conn.execute(
        "SELECT * FROM extractor_reservations WHERE extractor_code=%s AND status='running'",
        (extractor_code,),
    ).fetchone()


def machine_hold_until(conn, extractor_code):
    row = conn.execute(
        "SELECT max(occupied_until) AS until FROM extractor_reservations WHERE extractor_code=%s",
        (extractor_code,),
    ).fetchone()
    return row["until"]


def sweep_expired(conn, extractor, now):
    """Release reservations that can no longer start; they await a later refill."""
    for booking in live_reservations(conn, extractor["code"]):
        if booking["status"] == "active" and utc(booking["scheduled_end"]) <= now:
            conn.execute(
                "UPDATE extractor_reservations SET status='voided', reschedule_anchor=%s WHERE id=%s",
                (now, booking["id"]),
            )


def earliest_slot(booked, day_start, day_end, duration, anchor):
    """First start after the anchor that finishes before the shift ends."""
    candidate = max(day_start, anchor)
    for reservation in sorted(booked, key=lambda row: (row["scheduled_start"], row["id"])):
        start, end = utc(reservation["scheduled_start"]), utc(reservation["scheduled_end"])
        if end <= candidate:
            continue
        if start >= candidate + timedelta(seconds=duration):
            break
        candidate = max(candidate, end)
    if candidate + timedelta(seconds=duration) > day_end:
        return None
    return candidate


def insert_reservation(conn, extractor, change, *, purge_seconds, probability, digest, count,
                       requested, slot, day_end, reschedule_of=None, anchor=None, restored_at=None):
    return conn.execute(
        """
        INSERT INTO extractor_reservations(extractor_code,changeover_code,line_code,requested_start,
            purge_seconds,scheduled_start,scheduled_end,shift_ends_at,risk_probability,risk_threshold,
            training_count,training_digest,reschedule_of,reschedule_anchor,restored_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        RETURNING *
        """,
        (extractor["code"], change["code"], change["line_code"], requested, purge_seconds,
         slot, slot + timedelta(seconds=purge_seconds), day_end, probability,
         CONTAMINATION_THRESHOLD, count, digest, reschedule_of, anchor, restored_at),
    ).fetchone()


def pending_voids(conn, extractor_code):
    """Voided plans a recovery still owes, in original sequence.

    A plan is settled once a durable recovery pass has recorded its outcome, so
    a retry after a completed pass places nothing.  A plan absorbed by a direct
    booking after an interrupted pass is marked superseded instead.
    """
    return conn.execute(
        """
        SELECT r.id, r.changeover_code, r.line_code, r.purge_seconds, r.requested_start,
            r.training_count, r.reschedule_anchor
        FROM extractor_reservations r
        LEFT JOIN extractor_reservations replacement ON replacement.reschedule_of = r.id
        WHERE r.extractor_code=%s AND r.status='voided' AND r.superseded_by IS NULL
            AND r.restored_at IS NULL AND replacement.id IS NULL
        ORDER BY r.scheduled_start, r.id
        """,
        (extractor_code,),
    ).fetchall()


def supersede_pending(conn, changeover_code, live_id):
    """A direct booking after an interruption absorbs a still-pending voided plan."""
    conn.execute(
        """
        UPDATE extractor_reservations SET superseded_by=%s
        WHERE changeover_code=%s AND status='voided'
            AND reschedule_of IS NULL AND restored_at IS NULL AND superseded_by IS NULL
        """,
        (live_id, changeover_code),
    )


def choose_duration(conn, change):
    history = reference_rows(conn)
    seconds, probability, digest = choose_purge_duration(
        history, change["previous_color"], change["target_color"])
    return seconds, probability, digest, len(history)


def reserve(conn, extractor_code, request):
    """Choose the risk-safe purge and give it the earliest workable slot."""
    extractor = find_extractor(conn, extractor_code, lock=True)
    change = find_changeover(conn, request.changeover_code)
    if change["phase"] not in (Phase.PLANNED, Phase.HELD):
        raise DomainError(409, "Only a planned or held changeover can reserve extractor time")
    now = datetime.now(timezone.utc)
    sweep_expired(conn, extractor, now)
    held = conn.execute(
        "SELECT id FROM extractor_reservations WHERE changeover_code=%s AND status IN ('active','running')",
        (change["code"],),
    ).fetchone()
    if held:
        raise DomainError(409, "The changeover already holds extractor time")
    requested = utc(request.requested_start) if request.requested_start else now
    hold = machine_hold_until(conn, extractor["code"])
    anchor = max(requested, now, utc(hold) if hold else now)
    day_start, day_end = shift_window(extractor, anchor)
    anchor = max(anchor, day_start)
    seconds, probability, digest, count = choose_duration(conn, change)
    verdict = {"scheduled": False, "reservation": None, "purge_seconds": seconds,
               "risk_probability": probability, "risk_threshold": CONTAMINATION_THRESHOLD}
    if seconds is None:
        return {**verdict, "reason":
                "No same-direction purge clears the risk threshold; the changeover stays unscheduled"}
    slot = earliest_slot(live_reservations(conn, extractor["code"]), day_start, day_end, seconds, anchor)
    if slot is None:
        return {**verdict, "reason": "The extractor has no gap that can finish this purge in the shift"}
    reservation = insert_reservation(
        conn, extractor, change, purge_seconds=seconds, probability=probability,
        digest=digest, count=count, requested=requested, slot=slot, day_end=day_end)
    supersede_pending(conn, change["code"], reservation["id"])
    return {"scheduled": True, "purge_seconds": seconds, "risk_probability": probability,
            "reservation": reservation}


def start(conn, extractor_code, reservation_id):
    """Work only begins on an idle machine for a reservation that is still valid."""
    extractor = find_extractor(conn, extractor_code, lock=True)
    booking = lock_reservation(conn, reservation_id)
    if booking is None or booking["extractor_code"] != extractor["code"]:
        raise DomainError(404, "Reservation not found")
    if booking["status"] != "active":
        raise DomainError(409, "Only an active reservation can start")
    change = find_changeover(conn, booking["changeover_code"])
    if change["phase"] not in (Phase.PLANNED, Phase.HELD):
        raise DomainError(409, "The changeover is no longer waiting for cleanout")
    now = datetime.now(timezone.utc)
    if running_reservation(conn, extractor["code"]) is not None:
        raise DomainError(409, "The extractor is still running another reservation")
    hold = machine_hold_until(conn, extractor["code"])
    if hold and utc(hold) > now:
        raise DomainError(409, "An overrun cleanout holds the extractor until the shift ends")
    if utc(booking["scheduled_start"]) > now:
        raise DomainError(409, "The reservation's scheduled start has not arrived")
    if utc(booking["scheduled_end"]) <= now:
        raise DomainError(409, "The reservation expired before the extractor was free")
    earlier = conn.execute(
        "SELECT id FROM extractor_reservations WHERE extractor_code=%s AND status='active' "
        "AND scheduled_start <= %s AND scheduled_end > %s AND id <> %s "
        "ORDER BY scheduled_start,id LIMIT 1",
        (extractor["code"], now, now, booking["id"]),
    ).fetchone()
    if earlier:
        raise DomainError(409, "An earlier reservation is still waiting for the extractor")
    return conn.execute(
        "UPDATE extractor_reservations SET status='running', started_at=%s WHERE id=%s RETURNING *",
        (now, reservation_id),
    ).fetchone()


def report_run(conn, extractor_code, body):
    """Finish the running cleanout; an overrun holds the machine to the shift end."""
    extractor = find_extractor(conn, extractor_code, lock=True)
    running = running_reservation(conn, extractor["code"])
    if running is None:
        raise DomainError(409, "No cleanout is running on this extractor")
    finished = utc(body.finished_at)
    shift_end = utc(running["shift_ends_at"])
    overran = finished > utc(running["scheduled_end"])
    conn.execute(
        "UPDATE extractor_reservations SET status='completed', finished_at=%s, overran=%s, "
        "occupied_until=%s WHERE id=%s",
        (finished, overran, shift_end if overran else None, running["id"]),
    )
    voided = []
    if overran:
        # Every booking that came due before the held shift ended is now stale.
        for booking in live_reservations(conn, extractor["code"]):
            if utc(booking["scheduled_start"]) < shift_end:
                conn.execute(
                    "UPDATE extractor_reservations SET status='voided', reschedule_anchor=%s WHERE id=%s",
                    (shift_end, booking["id"]),
                )
                voided.append(booking["id"])
    return {"reservation": conn.execute(
        "SELECT * FROM extractor_reservations WHERE id=%s", (running["id"],)).fetchone(),
        "overran": overran, "voided": voided}


def restore(conn, extractor_code):
    """Re-place voided plans in the following shift, original order and duration.

    The whole pass is one transaction over the extractor lock.  A durable
    ``restored_at`` attests the outcome, so retrying a completed pass places
    nothing; a plan absorbed by a direct booking is superseded and skipped.
    """
    extractor = find_extractor(conn, extractor_code, lock=True)
    now = datetime.now(timezone.utc)
    pending = pending_voids(conn, extractor["code"])
    placed = []
    for reservation in pending:
        change = find_changeover(conn, reservation["changeover_code"])
        anchor = utc(reservation["reschedule_anchor"])
        day_start, day_end = shift_window(extractor, anchor)
        probability, digest = planned_risk(
            reference_rows(conn), change["previous_color"], change["target_color"],
            reservation["purge_seconds"])
        slot = earliest_slot(live_reservations(conn, extractor["code"]), day_start, day_end,
                             reservation["purge_seconds"], max(day_start, anchor))
        if slot is None:
            raise DomainError(409, "No replacement slot fits in the shift after the overrun")
        placed.append(insert_reservation(
            conn, extractor, change, purge_seconds=reservation["purge_seconds"],
            probability=probability, digest=digest, count=reservation["training_count"],
            requested=reservation["requested_start"], slot=slot, day_end=day_end,
            reschedule_of=reservation["id"], anchor=anchor, restored_at=anchor))
    if pending:
        conn.execute(
            """
            UPDATE extractor_reservations SET restored_at=%s
            WHERE extractor_code=%s AND status='voided' AND reschedule_of IS NULL
                AND superseded_by IS NULL AND restored_at IS NULL
            """,
            (now, extractor["code"]),
        )
    return placed


def schedule(conn, extractor_code):
    """The dispatcher list only shows periods that can still occupy the machine."""
    find_extractor(conn, extractor_code)
    now = datetime.now(timezone.utc)
    return conn.execute(
        """
        SELECT * FROM extractor_reservations
        WHERE extractor_code=%s AND (
            status='running' OR (status='active' AND scheduled_end > %s))
        ORDER BY scheduled_start,id
        """,
        (extractor_code, now),
    ).fetchall()
