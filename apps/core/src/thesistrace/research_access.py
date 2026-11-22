"""Verified identity and grants for research operations on either transport."""

from enum import StrEnum
from typing import Annotated, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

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
