"""Serve dataset metadata through the gateway's private network binding."""

import argparse
import re
from hashlib import sha256
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response

from thesistrace.data.generation_store import GenerationStoreError
from thesistrace.data.market_catalog import locked_market_directory, read_current
from thesistrace.data.market_files import published_pages
from thesistrace.data.published_dataset import read_published_dataset
from thesistrace.entrypoints.cloud_node import data_mount

_DIGEST = r"[0-9a-f]{64}"
_REFERENCE = r"[A-Za-z0-9][A-Za-z0-9._~-]{0,127}"
_DOCUMENT_KEY = re.compile(
    rf"data/(?:versions/{_REFERENCE}|catalogs/{_REFERENCE}|forward-coverage/{_DIGEST}"
    rf"|settlement/(?:marks/)?{_DIGEST}|membership/(?:pages/)?{_DIGEST})\.json"
)


def create_app(mount: Path) -> FastAPI:
    root = mount.resolve()
    app = FastAPI(openapi_url=None)

    @app.get("/current")
    def published():
        try:
            return read_current(root)
        except (OSError, ValueError, GenerationStoreError) as error:
            raise HTTPException(503, "Market publication catalog unavailable") from error

    @app.get("/current/overview")
    def overview():
        try:
            with locked_market_directory(root, shared=True):
                row = read_current(root)
                if row is None:
                    return None
                manifest = read_published_dataset(
                    root, row["data_ref"], expected_sha256=row["admission_sha256"]
                )
                return {
                    "data_ref": row["data_ref"], "catalog_ref": row["catalog_ref"],
                    "coverage": manifest["data_coverage"], "fields": manifest["fields"],
                    "family_coverage": manifest["field_coverage"],
                }
        except (OSError, ValueError, KeyError, GenerationStoreError) as error:
            raise HTTPException(503, "Market overview unavailable") from error

    @app.get("/{key:path}")
    def document(key: str):
        if not _DOCUMENT_KEY.fullmatch(key):
            raise HTTPException(status_code=404)
        _, kind, name = key.split("/", 2)
        stem = name.removesuffix(".json")
        release = published()
        if release is None:
            raise HTTPException(status_code=404)
        if "/" in stem:
            expected = stem.rsplit("/", 1)[1]
            try:
                allowed = published_pages(root, release, kind)
            except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
                raise HTTPException(503, "Published page index unavailable") from error
            if expected not in allowed:
                raise HTTPException(status_code=404)
        else:
            coordinate, checksum = {
                "versions": ("data_ref", "admission_sha256"),
                "catalogs": ("catalog_ref", "catalog_sha256"),
                "forward-coverage": ("generation_sha256", "forward_coverage_sha256"),
                "settlement": ("generation_sha256", "settlement_sha256"),
                "membership": ("generation_sha256", "membership_sha256"),
            }[kind]
            if release[coordinate] != stem:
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
