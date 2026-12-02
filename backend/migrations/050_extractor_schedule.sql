-- One shared powder extractor serves every coating booth.  A reservation is
-- the unit of occupancy and carries the risk evidence that justified its purge
-- duration, so a dispatcher can audit why a slot was chosen.
CREATE TABLE powder_extractors (
    code text PRIMARY KEY,
    name text NOT NULL UNIQUE,
    shift_start time NOT NULL DEFAULT '08:00:00',
    shift_end time NOT NULL DEFAULT '17:00:00',
    timezone text NOT NULL DEFAULT 'Asia/Shanghai',
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (shift_end > shift_start),
    CHECK (length(timezone) BETWEEN 1 AND 40)
);

CREATE TABLE extractor_reservations (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    extractor_code text NOT NULL REFERENCES powder_extractors(code),
    changeover_code text NOT NULL REFERENCES color_changeovers(code),
    line_code text NOT NULL REFERENCES coating_lines(code),
    requested_start timestamptz NOT NULL,
    purge_seconds integer NOT NULL CHECK (purge_seconds BETWEEN 15 AND 900),
    scheduled_start timestamptz NOT NULL,
    scheduled_end timestamptz NOT NULL,
    -- The end of the shift this reservation was placed in, so a recovery knows
    -- which working window displaced plans return to.
    shift_ends_at timestamptz NOT NULL,
    status text NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'running', 'completed', 'voided')),
    risk_probability double precision NOT NULL CHECK (risk_probability BETWEEN 0 AND 1),
    risk_threshold double precision NOT NULL CHECK (risk_threshold BETWEEN 0 AND 1),
    training_count integer NOT NULL CHECK (training_count >= 0),
    training_digest text NOT NULL CHECK (length(training_digest) = 64),
    -- An overrun cleanout keeps the machine out of service until shift end.
    occupied_until timestamptz,
    overran boolean NOT NULL DEFAULT false,
    -- At most one replacement per voided plan.  When recovery is interrupted
    -- part-way, a later direct booking may already satisfy a still-pending
    -- voided plan; ``superseded_by`` points at that reservation and keeps the
    -- retried recovery from placing the same work a second time.  ``restored_at``
    -- records a recovery pass that settled the plan, so retrying a completed
    -- pass is a no-op rather than a second placement.
    reschedule_of bigint UNIQUE REFERENCES extractor_reservations(id),
    superseded_by bigint REFERENCES extractor_reservations(id),
    reschedule_anchor timestamptz,
    restored_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    finished_at timestamptz,
    CHECK (scheduled_end > scheduled_start),
    CHECK (superseded_by IS NULL OR status = 'voided'),
    CHECK (status <> 'voided' OR reschedule_anchor IS NOT NULL)
);

CREATE UNIQUE INDEX one_live_reservation_per_changeover
    ON extractor_reservations(changeover_code)
    WHERE status IN ('active', 'running');

CREATE INDEX extractor_reservation_queue
    ON extractor_reservations(extractor_code, scheduled_start, id)
    WHERE status IN ('active', 'running');

CREATE INDEX extractor_reservation_history
    ON extractor_reservations(extractor_code, status, scheduled_start);
