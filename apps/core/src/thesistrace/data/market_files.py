"""Reclaim files outside the one committed release while the publisher owns the mount."""

import hashlib
import json
import os
import re
import shutil

from thesistrace.data.daily_basic_evidence import MARKET_SOURCE_RECEIPT_DIRECTORY
from thesistrace.data.generation_files import AddressedFileStore
from thesistrace.data.generation_store import GenerationFileRef
from thesistrace.data.market_catalog import CATALOG_FILE, locked_market_directory
from thesistrace.data.published_dataset import locked_version_file, read_published_dataset

_DOCUMENTS = {
    "versions": "data_ref",
    "catalogs": "catalog_ref",
    "benchmarks": "benchmark_sha256",
    "forward-coverage": "generation_sha256",
    "settlement": "generation_sha256",
    "membership": "generation_sha256",
}
_PAGE_INDEX = {"settlement": ("marks", "sessions"), "membership": ("pages", "pages")}


def published_pages(root, row, kind):
    _, field = _PAGE_INDEX[kind]
    path = root / kind / (row["generation_sha256"] + ".json")
    index = json.loads(AddressedFileStore(root).read(path, row[f"{kind}_sha256"]))
    return frozenset(index[field].values())


def reclaim_market_files(store, current, *, progress=None):
    root = store.root
    if current:
        read_published_dataset(
            root, current["data_ref"], expected_sha256=current["admission_sha256"]
        )
        # A retry can observe a rename whose directory fsync previously failed.
        with locked_market_directory(root, shared=True) as directory:
            os.fsync(directory)
    # The operator is the only writer. Once current switches and the claim handoff
    # releases the directory lock, no new reader can enter any retired release.
    for manifest in (root / "versions").glob("*.json"):
        if current and manifest.stem == current["data_ref"]:
            continue
        with locked_version_file(root, manifest.stem, exclusive=True, on_wait=progress):
            pass
    retained = set()
    documents = set()
    receipt_groups = set()
    if current:
        generation = current["generation_sha256"]
        retained.update(store.referenced_files(generation))
        industry = store.inspect_root(generation).industry_publication_coordinate
        retained.add(GenerationFileRef("raw_industry", industry))
        receipt_groups = {
            hashlib.sha256(entry["collection_key"].encode()).hexdigest()
            for entry in store.daily_basic_source_evidence(generation)
        }
        documents.update(root / kind / (current[key] + ".json") for kind, key in _DOCUMENTS.items())
        for kind, (folder, _) in _PAGE_INDEX.items():
            documents.update(
                root / kind / folder / (digest + ".json")
                for digest in published_pages(root, current, kind)
            )

    files = AddressedFileStore(root)
    for folder in (*_DOCUMENTS, "membership/pages", "settlement/marks"):
        for path in (root / folder).glob("*.json"):
            if path not in documents:
                files.delete(path)
    for ref in store.inventory() - retained:
        store.delete_file(ref)
    # A killed process may have fsynced a temporary file just before installing it.
    for folder in (*_DOCUMENTS, "membership/pages", "settlement/marks",
                   "objects/sha256/*", "manifests/sha256/*",
                   "financial/raw/sha256/*", "industry/raw/sha256/*"):
        for path in root.glob(f"{folder}/.candidate-*"):
            if re.fullmatch(r"\.candidate-[a-f0-9]{24}", path.name):
                files.delete(path)
    for path in root.glob(f".{CATALOG_FILE}-*"):
        if re.fullmatch(r"[a-f0-9]{24}", path.name.rsplit("-", 1)[1]):
            files.delete(path)
    # Only reclaim collection-scoped request groups. Existing supplier archives stay on
    # the mount. Completed indicator observations live in the addressed raw store.
    for directory, keep in (
        (MARKET_SOURCE_RECEIPT_DIRECTORY, receipt_groups),
        (".operator/indicator-requests", set()),
    ):
        base = root / directory
        if base.resolve() != base:
            raise ValueError("Unsafe market receipt directory")
        for group in base.glob("*"):
            if re.fullmatch("[a-f0-9]{64}", group.name) and group.name not in keep:
                shutil.rmtree(group)
