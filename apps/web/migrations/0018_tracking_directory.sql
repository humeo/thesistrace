-- Snapshot a tracking strategy's name at registration, including existing registrations.
CREATE TABLE forward_names (
    track_id TEXT PRIMARY KEY NOT NULL REFERENCES forward_tests(id) ON DELETE CASCADE,
    name TEXT NOT NULL CHECK(length(trim(name)) > 0)
);
CREATE VIEW forward_registration_names AS
SELECT f.id,
    coalesce((
        SELECT min(e.name) FROM experiments e
        WHERE e.researcher_id=f.researcher_id AND e.plan_ref=f.plan_ref
          AND e.kind='strategy_backtest' AND e.deleted_at IS NULL AND trim(e.name)<>''
          AND julianday(e.created_at)<=julianday(f.registered_at)
        HAVING count(DISTINCT e.name)=1
    ),CASE json_extract(f.frozen_json,'$.plan.task.strategy.policy.kind')
        WHEN 'top_k_equal_weight' THEN '前 ' || json_extract(f.frozen_json,'$.plan.task.strategy.policy.k') || ' 名等权组合'
        WHEN 'buy_notional' THEN json_extract(f.frozen_json,'$.plan.task.strategy.policy.asset') || ' 定额买入策略'
        WHEN 'framework' THEN '组合框架策略'
        WHEN 'direct_python' THEN 'Python 策略'
        ELSE '策略追踪'
    END) AS name
FROM forward_tests f;
INSERT INTO forward_names SELECT id,name FROM forward_registration_names;
CREATE TRIGGER record_forward_name AFTER INSERT ON forward_tests BEGIN
    INSERT INTO forward_names SELECT id,name FROM forward_registration_names WHERE id=NEW.id;
END;
-- Reusable index of immutable published report values. A missing row has not been read yet.
CREATE TABLE forward_report_metrics (
    result_ref TEXT PRIMARY KEY NOT NULL REFERENCES published_results(result_ref) ON DELETE CASCADE,
    daily_return REAL, cumulative_return REAL, max_drawdown REAL
);
