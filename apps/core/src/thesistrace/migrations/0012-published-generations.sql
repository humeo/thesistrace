CREATE TABLE data.published_generations (
    manifest_sha256 text PRIMARY KEY CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$'),
    source_market_sha256 text CHECK (source_market_sha256 ~ '^[0-9a-f]{64}$'),
    benchmark_snapshot_sha256 text CHECK (benchmark_snapshot_sha256 ~ '^[0-9a-f]{64}$'),
    ordinal bigint GENERATED ALWAYS AS IDENTITY UNIQUE NOT NULL
);
