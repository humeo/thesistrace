"""Read content-addressed generation files from private R2 through an expendable SSD cache."""

from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from thesistrace.data.generation_store import GenerationStoreError, MountedGenerationStore


class R2GenerationStore(MountedGenerationStore):
    def __init__(self, root: Path, download: Callable):
        super().__init__(root)
        self._download = download

    def _cached(self, path: Path, digest: str) -> Path:
        if path.is_file():
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        key = "data/" + path.relative_to(self._root).as_posix()
        temporary = None
        try:
            with NamedTemporaryFile(dir=path.parent, delete=False) as output:
                temporary = Path(output.name)
                self._download(key, output)
            with temporary.open("rb") as stream:
                checksum = sha256()
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    checksum.update(chunk)
            if checksum.hexdigest() != digest:
                raise GenerationStoreError("R2 generation file checksum mismatch")
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return path

    def _manifest_path(self, digest: str) -> Path:
        return self._cached(super()._manifest_path(digest), digest)

    def _object_path(self, digest: str) -> Path:
        return self._cached(super()._object_path(digest), digest)

    def _raw_financial_path(self, digest: str) -> Path:
        return self._cached(super()._raw_financial_path(digest), digest)

    def _raw_industry_path(self, digest: str) -> Path:
        return self._cached(super()._raw_industry_path(digest), digest)
