"""Serve dataset metadata through the gateway's private network binding."""

import argparse
import re
from datetime import date
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field, StringConstraints

from thesistrace.data.generation_store import GenerationStoreError
from thesistrace.data.market_catalog import read_versions
from thesistrace.data.published_dataset import read_published_dataset
from thesistrace.entrypoints.cloud_node import data_mount

_DIGEST = r"[0-9a-f]{64}"
_REFERENCE = r"[A-Za-z0-9][A-Za-z0-9._~-]{0,127}"
_DOCUMENT_KEY = re.compile(
    rf"data/(?:versions/{_REFERENCE}|catalogs/{_REFERENCE}|forward-coverage/{_DIGEST}"
    rf"|settlement/(?:marks/)?{_DIGEST}|membership/(?:pages/)?{_DIGEST})\.json"
)
DataReference = Annotated[str, StringConstraints(pattern=rf"^{_REFERENCE}$")]


class ReleasePosition(BaseModel):
    published_at: str = Field(max_length=64)
    data_ref: DataReference


class ResolveRelease(BaseModel, extra="forbid"):
    mode: Literal["resolve"]
    data_ref: DataReference | None = None
    catalog_ref: DataReference | None = None


class ReleaseHistory(BaseModel, extra="forbid"):
    mode: Literal["history"]
    catalog_ref: DataReference
    before: ReleasePosition
    limit: int = Field(ge=1, le=256)


class CatalogReleases(BaseModel, extra="forbid"):
    mode: Literal["catalog"]
    through: ReleasePosition
    after_ref: str = Field(max_length=128)
    term: str = Field(max_length=2048)
    ids: (
        list[Annotated[str, StringConstraints(min_length=1, max_length=200, pattern=r"^\S+$")]]
        | None
    ) = Field(default=None, max_length=50)
    limit: int = Field(ge=1, le=101)


def _release_page(rows, query):
    if isinstance(query, ResolveRelease):
        for row in rows:
            if query.data_ref:
                if row["data_ref"] == query.data_ref:
                    return [row]
            elif not query.catalog_ref or query.catalog_ref == row["catalog_ref"]:
                return [row]
        return []
    if isinstance(query, ReleaseHistory):
        before = (query.before.published_at, query.before.data_ref)
        return [
            row
            for row in rows
            if row["catalog_ref"] == query.catalog_ref
            and (row["published_at"], row["data_ref"]) < before
        ][: query.limit]
    through = (query.through.published_at, query.through.data_ref)
    matches = [
        row
        for row in rows
        if (row["published_at"], row["data_ref"]) <= through
        and row["data_ref"] > query.after_ref
        and (query.ids is None or row["data_ref"] in query.ids)
        and query.term in (row["data_ref"] + " Published research snapshot.").lower()
    ]
    return sorted(matches, key=lambda row: row["data_ref"])[: query.limit]


class FamilyCoverage(BaseModel):
    family: DataReference
    history: int = Field(ge=0)
    end: date


class SessionCoverage(BaseModel):
    session: date


class PreviousSessionCoverage(BaseModel):
    previous_session: date


class WarmupCoverage(BaseModel):
    warmup: int = Field(ge=0)


CoverageRequirement = FamilyCoverage | SessionCoverage | PreviousSessionCoverage | WarmupCoverage


class CoverageQuery(BaseModel):
    refs: list[DataReference] = Field(min_length=1, max_length=256)
    decision_from: date
    decision_to: date
    fields: list[DataReference] = Field(max_length=256)
    coverage: list[CoverageRequirement] = Field(default_factory=list, max_length=256)


def _covered(manifest, requirement: CoverageRequirement, first: int) -> bool:
    sessions = manifest["research_sessions"]
    if isinstance(requirement, SessionCoverage):
        return requirement.session.isoformat() in sessions
    if isinstance(requirement, PreviousSessionCoverage):
        return first > 0 and sessions[first - 1] == requirement.previous_session.isoformat()
    if isinstance(requirement, WarmupCoverage):
        return first >= requirement.warmup
    if first < requirement.history:
        return False
    begin, end = sessions[first - requirement.history], requirement.end.isoformat()
    bounds = manifest["family_coverage"].get(requirement.family)
    quality = manifest.get("field_coverage", {}).get(requirement.family)
    return (
        bounds is not None
        and bounds["start"] <= begin
        and bounds["end"] >= end
        and (
            quality is None
            or (
                (quality.get("published_through") or "") >= end
                and not any(
                    gap["from"] <= end and gap["to"] >= begin for gap in quality["known_gaps"]
                )
            )
        )
    )


def create_app(mount: Path) -> FastAPI:
    root = mount.resolve()
    app = FastAPI(openapi_url=None)

    def published():
        try:
            return read_versions(root)
        except (OSError, ValueError, GenerationStoreError) as error:
            raise HTTPException(503, "Market publication catalog unavailable") from error

    @app.post("/releases/query")
    def releases(
        query: Annotated[
            ResolveRelease | ReleaseHistory | CatalogReleases, Field(discriminator="mode")
        ],
    ):
        return {"rows": _release_page(published(), query)}

    @app.post("/coverage")
    def coverage(query: CoverageQuery):
        begin, end = query.decision_from.isoformat(), query.decision_to.isoformat()
        fields = set(query.fields)
        matches = []
        committed = {row["data_ref"]: row for row in published()}
        for ref in query.refs:
            if ref not in committed:
                return {"refs": matches, "incomplete": True}
            try:
                manifest = read_published_dataset(
                    root, ref, expected_sha256=committed[ref]["admission_sha256"]
                )
                sessions = manifest["research_sessions"]
                if (
                    begin not in sessions
                    or end not in sessions
                    or not fields.issubset(manifest["fields"])
                ):
                    continue
                first = sessions.index(begin)
                if all(_covered(manifest, required, first) for required in query.coverage):
                    matches.append(ref)
            except (GenerationStoreError, KeyError, TypeError):
                return {"refs": matches, "incomplete": True}
        return {"refs": matches}

    @app.get("/{key:path}")
    def document(key: str):
        if not _DOCUMENT_KEY.fullmatch(key):
            raise HTTPException(status_code=404)
        _, kind, name = key.split("/", 2)
        stem = name.removesuffix(".json")
        if "/" in stem:
            expected = stem.rsplit("/", 1)[1]
        else:
            coordinate, checksum = {
                "versions": ("data_ref", "admission_sha256"),
                "catalogs": ("catalog_ref", "catalog_sha256"),
                "forward-coverage": ("generation_sha256", "forward_coverage_sha256"),
                "settlement": ("generation_sha256", "settlement_sha256"),
                "membership": ("generation_sha256", "membership_sha256"),
            }[kind]
            release = next((row for row in published() if row[coordinate] == stem), None)
            if release is None:
                raise HTTPException(status_code=404)
            expected = release[checksum]
        path = root / key.removeprefix("data/")
        try:
            if path.resolve(strict=True) != path or not path.is_file():
                raise HTTPException(status_code=404)
            content = path.read_bytes()
        except (OSError, RuntimeError) as error:
            raise HTTPException(status_code=404) from error
        if sha256(content).hexdigest() != expected:
            raise HTTPException(503, "Published document failed checksum verification")
        return Response(content, media_type="application/json")

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    uvicorn.run(create_app(data_mount()), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
