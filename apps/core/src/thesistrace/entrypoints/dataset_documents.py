"""Serve dataset metadata through the gateway's private network binding."""

import argparse
import re
from datetime import date
from pathlib import Path
from typing import Annotated

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, StringConstraints

from thesistrace.data.generation_store import GenerationStoreError
from thesistrace.data.published_dataset import read_published_dataset
from thesistrace.entrypoints.cloud_node import data_mount

_DIGEST = r"[0-9a-f]{64}"
_REFERENCE = r"[A-Za-z0-9][A-Za-z0-9._~-]{0,127}"
_DOCUMENT_KEY = re.compile(
    rf"data/(?:versions/{_REFERENCE}|catalogs/{_REFERENCE}|forward-coverage/{_DIGEST}"
    rf"|settlement/(?:marks/)?{_DIGEST}|membership/(?:pages/)?{_DIGEST})\.json"
    rf"|data-refresh/{_REFERENCE}/release\.json"
)
DataReference = Annotated[str, StringConstraints(pattern=rf"^{_REFERENCE}$")]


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
        bounds is not None and bounds["start"] <= begin and bounds["end"] >= end
        and (quality is None or (
            (quality.get("published_through") or "") >= end
            and not any(gap["from"] <= end and gap["to"] >= begin for gap in quality["known_gaps"])
        ))
    )


def create_app(mount: Path) -> FastAPI:
    root = mount.resolve()
    app = FastAPI(openapi_url=None)

    @app.post("/coverage")
    def coverage(query: CoverageQuery):
        begin, end = query.decision_from.isoformat(), query.decision_to.isoformat()
        fields = set(query.fields)
        matches = []
        for ref in query.refs:
            try:
                manifest = read_published_dataset(root, ref)
                sessions = manifest["research_sessions"]
                if (
                    begin not in sessions or end not in sessions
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
        path = root / key.removeprefix("data/")
        try:
            if path.resolve(strict=True) != path or not path.is_file():
                raise HTTPException(status_code=404)
        except (OSError, RuntimeError) as error:
            raise HTTPException(status_code=404) from error
        return FileResponse(path, media_type="application/json")

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    uvicorn.run(create_app(data_mount()), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
