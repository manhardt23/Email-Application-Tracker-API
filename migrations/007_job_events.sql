-- Phase 58: interviews, assessments, and due dates on a tracker application.
-- An event has no meaning without its job. Deleting the application
-- CASCADE-deletes that job's events.
-- create_all does not ALTER an existing database, so startup runs this file
-- and creates the table (including ON DELETE CASCADE) when it is missing.
CREATE TABLE IF NOT EXISTS job_events (
    id SERIAL PRIMARY KEY,
    application_id INTEGER NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
    event_type VARCHAR(32) NOT NULL CHECK (
        event_type IN (
            'interview',
            'assessment',
            'application_due',
            'task_due',
            'other'
        )
    ),
    start_or_due TIMESTAMPTZ NOT NULL,
    end_at TIMESTAMPTZ,
    duration_minutes INTEGER CHECK (duration_minutes IS NULL OR duration_minutes > 0),
    notes TEXT,
    link_url VARCHAR(2000),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    source VARCHAR(16) NOT NULL CHECK (source IN ('manual', 'mcp')),
    CONSTRAINT uq_job_event_job_type_start UNIQUE (application_id, event_type, start_or_due)
);

CREATE INDEX IF NOT EXISTS ix_job_events_application_id ON job_events (application_id);
CREATE INDEX IF NOT EXISTS ix_job_events_start_or_due ON job_events (start_or_due);
