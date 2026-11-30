-- Support efficient bounded cleanup of workflow execution records.
CREATE INDEX IF NOT EXISTS workflow_runs_retention_idx
    ON workflow_runs (started_at);
