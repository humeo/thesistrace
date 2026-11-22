"""Verified identity and grants for research operations on either transport."""

from enum import StrEnum
from typing import Annotated, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

from thesistrace.research_errors import ResearchOperationError


class ResearchScope(StrEnum):
    RESEARCH_READ = "research:read"
    RESEARCH_EXECUTE = "research:execute"
    RESEARCH_CANCEL = "research:cancel"
    TRACKING_READ = "tracking:read"
    TRACKING_EXECUTE = "tracking:execute"
    TRACKING_STOP = "tracking:stop"


class ResearchActor(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    subject: Annotated[str, Field(min_length=1, max_length=200)]
    researcher_id: UUID
    scopes: frozenset[ResearchScope]
    owner_session: bool = False

    _source_grants: list[list[str]] | None = PrivateAttr(default=None)

    def recording_sources(self):
        """Record the grants needed to replay this admission after its sources are deleted."""
        caller = self.model_copy()
        caller._source_grants = []
        return caller

    @property
    def source_grants(self):
        return list(self._source_grants or ())

    def require_source(self, *scopes):
        if not any(self.permits(scope) for scope in scopes):
            self.require(scopes[0])
        group = sorted(scope.value for scope in scopes)
        if self._source_grants is not None and group not in self._source_grants:
            self._source_grants.append(group)

    def permits_recorded_sources(self, groups):
        return bool(groups) and all(any(self.permits(ResearchScope(s)) for s in g) for g in groups)

    def require_recorded_sources(self, groups):
        for group in groups:
            self.require_source(*(ResearchScope(scope) for scope in group))

    def permits(self, scope: ResearchScope) -> bool:
        return scope in self.scopes

    @classmethod
    def owner(cls, researcher_id: UUID) -> Self:
        return cls(
            subject=str(researcher_id),
            researcher_id=researcher_id,
            scopes=frozenset(ResearchScope),
            owner_session=True,
        )

    def require(self, scope: ResearchScope) -> None:
        if not self.permits(scope):
            raise ResearchOperationError("FORBIDDEN", f"Operation requires {scope.value}")
