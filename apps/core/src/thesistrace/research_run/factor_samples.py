"""Bounded per-horizon partitions of the optional stock-level factor measurements."""

from collections import Counter
from itertools import batched, groupby

import pyarrow as pa
import pyarrow.parquet as pq

from thesistrace.publication import ParquetRowsPayload
from thesistrace.publication.serialization import ParquetWriterContract

SAMPLE_CONTRACT = ParquetWriterContract(
    name="research-factor-samples",
    version=1,
    schema=pa.schema(
        [
            pa.field("session", pa.string(), nullable=False),
            pa.field("asset", pa.string(), nullable=False),
            pa.field("horizon_sessions", pa.int64(), nullable=False),
            pa.field("score", pa.float64()),
            pa.field("forward_return", pa.float64()),
            pa.field("label_status", pa.string(), nullable=False),
            pa.field("reason", pa.string()),
        ]
    ),
    sort_keys=("session", "asset", "horizon_sessions"),
)


def key(row):
    return [row["session"], row["asset"], row["horizon_sessions"]]


def stage_samples(samples, daily, stage):
    """Verify counts against the measured cross-section before recording a checkpoint."""
    expected = {
        (d["horizon"], d["session"]): (
            d["alpha_candidate_count"],
            d["alpha_sample_count"],
            d["sample_count"],
        )
        for d in daily
        if d["alpha_candidate_count"]
    }
    counts, scored, paired = Counter(), Counter(), Counter()
    partitions = {}
    previous = None
    for horizon, group in groupby(samples, key=lambda r: r["horizon_sessions"]):
        for rows in batched(group, 2048):
            for row in rows:
                coord = horizon, row["session"]
                current = (*coord, row["asset"])
                if coord not in expected or (previous is not None and current <= previous):
                    raise ValueError("Factor sample coordinates differ from daily observations")
                counts[coord] += 1
                if row["score"] is not None:
                    scored[coord] += 1
                    paired[coord] += int(row["forward_return"] is not None)
                previous = current
            payload = stage(ParquetRowsPayload(rows=rows, contract=SAMPLE_CONTRACT))
            partitions[f"factor_samples.part-{len(partitions):06d}"] = (
                payload,
                {"first": key(rows[0]), "last": key(rows[-1]), "count": len(rows)},
            )
    if {coord: (n, scored[coord], paired[coord]) for coord, n in counts.items()} != expected:
        raise ValueError("Factor sample counts differ from daily observations")
    return partitions


def read_partition(content):
    table = pq.read_table(pa.BufferReader(content))
    if not table.schema.equals(SAMPLE_CONTRACT.schema):
        raise ValueError("Unexpected factor sample partition schema")
    return table.to_pylist()


def expiring_sample_names(names):
    return frozenset(
        n for n in names if n == "factor_samples" or n.startswith("factor_samples.part-")
    )
