-- Keep the expiry index authoritative for cleanup of historical execution events.
CREATE TABLE historical_report_upgrade_guard (
    no_pending_experiments INTEGER NOT NULL CHECK(no_pending_experiments=1)
);
INSERT INTO historical_report_upgrade_guard VALUES(NOT EXISTS (
    SELECT 1 FROM experiments WHERE state IN ('queued','running','cancelling')
));

UPDATE report_evidence AS e
SET expires_at=(
    SELECT strftime('%Y-%m-%dT%H:%M:%fZ',r.published_at,'+7 days')
    FROM published_results r WHERE r.result_ref=e.result_ref
)
WHERE e.table_name='execution_events' AND e.availability='available'
    AND EXISTS (
        SELECT 1 FROM published_results r
        WHERE r.result_ref=e.result_ref AND r.owner_kind='experiment'
            AND e.expires_at IS NOT strftime('%Y-%m-%dT%H:%M:%fZ',r.published_at,'+7 days')
    );

DROP TABLE historical_report_upgrade_guard;
