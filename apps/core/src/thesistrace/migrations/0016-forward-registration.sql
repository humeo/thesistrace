ALTER TABLE daily_tracks.tracks
    ALTER COLUMN seed_run_id DROP NOT NULL,
    ADD COLUMN first_session date,
    ADD COLUMN decision_through date,
    ADD COLUMN data_through date,
    ADD COLUMN result_ref text,
    ADD COLUMN last_advance jsonb,
    ADD COLUMN missing_input jsonb,
    ADD COLUMN stop_cutoff timestamptz;
ALTER TABLE daily_tracks.tracks DROP CONSTRAINT tracks_lifecycle_state_check;
ALTER TABLE daily_tracks.tracks ADD CONSTRAINT tracks_lifecycle_state_check CHECK (
    (status IN ('active', 'stopping', 'stopped') AND blocked_reason IS NULL AND blocked_progression_id IS NULL)
    OR (status = 'blocked' AND blocked_reason IS NOT NULL AND
        (blocked_progression_id IS NOT NULL OR missing_input IS NOT NULL))
);
ALTER TABLE daily_tracks.session_progressions ALTER COLUMN predecessor_checkpoint_manifest_sha256 DROP NOT NULL;
ALTER TABLE daily_tracks.session_checkpoints DROP CONSTRAINT session_checkpoints_check;
ALTER TABLE daily_tracks.session_checkpoints ADD CONSTRAINT session_checkpoints_check CHECK (
    progression_id IS NOT NULL OR predecessor_manifest_sha256 IS NULL
);
ALTER TABLE daily_tracks.session_progressions DROP CONSTRAINT session_progressions_status_check;
ALTER TABLE daily_tracks.session_progressions ADD CONSTRAINT session_progressions_status_check CHECK (
    status IN ('queued','running','stopping','succeeded','blocked','cancelled')
);
