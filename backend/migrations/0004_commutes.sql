-- Accounts and commutes (see docs/DESIGN.md section 15). A user signs in with Google and saves
-- commutes: a chain of rides and walks, and when they usually make it. Deleting a user deletes
-- everything below them.
CREATE TABLE app_user (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    google_sub        text        NOT NULL UNIQUE,
    email             text        NOT NULL,
    phone             text,
    phone_verified_at timestamptz,
    sms_opt_in        boolean     NOT NULL DEFAULT false,
    created_at        timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE commute (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id      bigint      NOT NULL REFERENCES app_user ON DELETE CASCADE,
    name         text        NOT NULL,
    -- ISO weekdays: 1 is Monday, 7 is Sunday.
    days         smallint[]  NOT NULL CHECK (cardinality(days) BETWEEN 1 AND 7),
    -- New York local times of the same day: when the user leaves their door, and the deadline.
    leave_time   time        NOT NULL,
    arrive_by    time        NOT NULL CHECK (arrive_by > leave_time),
    start_walk_s integer     NOT NULL DEFAULT 0 CHECK (start_walk_s >= 0),
    end_walk_s   integer     NOT NULL DEFAULT 0 CHECK (end_walk_s >= 0),
    margin_s     integer     NOT NULL DEFAULT 600 CHECK (margin_s >= 0),
    gap_s        integer     NOT NULL DEFAULT 600 CHECK (gap_s >= 0),
    active       boolean     NOT NULL DEFAULT true,
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX commute_user_id_idx ON commute (user_id);

-- The route and station ids are not foreign keys: a reload of the dataset replaces those tables,
-- and must not touch what users saved.
CREATE TABLE commute_leg (
    commute_id      bigint   NOT NULL REFERENCES commute ON DELETE CASCADE,
    position        smallint NOT NULL,
    kind            text     NOT NULL CHECK (kind IN ('ride', 'walk')),
    route_id        text,
    from_station_id text,
    to_station_id   text,
    direction       text     CHECK (direction IN ('N', 'S')),
    walk_s          integer  NOT NULL DEFAULT 0 CHECK (walk_s >= 0),
    PRIMARY KEY (commute_id, position),
    CHECK (kind = 'walk' OR (route_id IS NOT NULL AND from_station_id IS NOT NULL
                             AND to_station_id IS NOT NULL AND direction IS NOT NULL))
);

-- A code sent by SMS to prove a phone is the user's. Only its hash is kept.
CREATE TABLE phone_verification (
    user_id           bigint      PRIMARY KEY REFERENCES app_user ON DELETE CASCADE,
    phone             text        NOT NULL,
    code_hash         text        NOT NULL,
    expires_at        timestamptz NOT NULL,
    attempts          integer     NOT NULL DEFAULT 0,
    -- Codes sent since window_started_at, to limit how many a user can ask for.
    sends             integer     NOT NULL DEFAULT 0,
    window_started_at timestamptz NOT NULL DEFAULT now()
);

-- What the watcher has told a user about a commute on one local date (see app/notify.py).
CREATE TABLE notify_state (
    commute_id        bigint  NOT NULL REFERENCES commute ON DELETE CASCADE,
    service_date      date    NOT NULL,
    status            text    NOT NULL,
    sent_problem      boolean NOT NULL,
    sent_count        integer NOT NULL,
    last_sent_slack_s integer,
    PRIMARY KEY (commute_id, service_date)
);

CREATE TABLE notification_log (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    commute_id   bigint      NOT NULL REFERENCES commute ON DELETE CASCADE,
    service_date date        NOT NULL,
    kind         text        NOT NULL,
    body         text        NOT NULL,
    error        text,
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX notification_log_commute_idx ON notification_log (commute_id, created_at, id);
