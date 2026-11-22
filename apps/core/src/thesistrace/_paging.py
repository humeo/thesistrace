"""Complete-record business pages; callers own ordering and authenticated cursors."""

import hashlib
import json
from base64 import urlsafe_b64encode
from collections.abc import Callable

from cryptography.fernet import Fernet, InvalidToken
from pydantic import BaseModel

BUSINESS_PAGE_BYTES = 32 * 1024


class PageCapacityError(ValueError):
    """A record or fixed metadata violates the domain's bounded-page contract."""


def fit_page[Record, Page: BaseModel](
    records: list[Record], build: Callable[[list[Record]], Page],
    *, byte_budget: int = BUSINESS_PAGE_BYTES,
) -> Page:
    """Return the largest fitting prefix, with metadata rebuilt for that prefix.

    The caller must derive its continuation from the actual last retained record.
    Neither numeric values nor record fields are transformed. Oversize single
    records are contract errors, never an empty page with a non-advancing cursor.
    """
    minimum = 1 if records else 0
    for count in range(len(records), minimum - 1, -1):
        page = build(records[:count])
        if len(page.model_dump_json().encode("utf-8")) <= byte_budget:
            return page
    raise PageCapacityError("Business page exceeds its declared record or metadata limit")


class InvalidPageCursor(ValueError):
    pass


class CollectionPagination:
    def __init__(self, secret: bytes) -> None:
        self._cipher = Fernet(urlsafe_b64encode(secret))

    @staticmethod
    def _query_key(identity: str, query: dict) -> str:
        return hashlib.sha256(json.dumps(
            [identity, query], ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest()

    def _decode(self, token: str, identity: str, query: dict) -> dict:
        try:
            payload = json.loads(self._cipher.decrypt(token.encode("ascii")))
            if (not isinstance(payload, dict)
                    or set(payload) != {"query", "scope", "after", "version"}
                    or payload["query"] != self._query_key(identity, query)):
                raise ValueError
            return payload
        except (InvalidToken, ValueError, UnicodeError, TypeError) as error:
            raise InvalidPageCursor("Page cursor is invalid for this query") from error

    def version(self, token: str, *, identity: str, query: dict) -> str | None:
        return self._decode(token, identity, query)["version"]

    def page[Item: BaseModel, Page: BaseModel](
        self,
        items: list[Item],
        *,
        identity: str,
        query: dict[str, object],
        cursor: str | None,
        limit: int,
        build: Callable[[list[Item], str | None], Page],
        byte_budget: int = BUSINESS_PAGE_BYTES,
        version: str | None = None,
    ) -> Page:
        if isinstance(limit, bool) or not 1 <= limit <= 100:
            raise ValueError("Page limit must be between 1 and 100")
        # A changed record/order invalidates the cursor instead of silently skipping data.
        scope = hashlib.sha256(
            json.dumps(
                [item.model_dump(mode="json") for item in items],
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        offset = 0
        if cursor is not None:
            payload = self._decode(cursor, identity, query)
            offset = payload["after"]
            if (payload["scope"] != scope or type(offset) is not int or not 0 < offset < len(items)
                    or payload["version"] != version):
                raise InvalidPageCursor("Page cursor is invalid for this query")


        def render(kept: list[Item]) -> Page:
            after = offset + len(kept)
            next_cursor = None
            if after < len(items):
                next_cursor = self._cipher.encrypt(
                    json.dumps({"query": self._query_key(identity, query), "scope": scope,
                                "after": after, "version": version}, separators=(",", ":")).encode()
                ).decode("ascii")
            return build(kept, next_cursor)

        return fit_page(items[offset : offset + limit], render, byte_budget=byte_budget)

    def immutable_page[Item: BaseModel, Page: BaseModel](
        self, *, identity: str, query: dict, version: str, cursor: str | None, limit: int,
        read: Callable[[list | None, int], list[tuple[list, Item]]],
        build: Callable[[list[Item], str | None], Page],
    ) -> Page:
        """Resume an immutable, sorted report at the last row actually sent."""
        key = self._query_key(identity, query)
        after = None
        if cursor:
            token = self._decode(cursor, identity, query)
            if (token["scope"] != "rows" or token["version"] != version
                    or not isinstance(token["after"], list)):
                raise InvalidPageCursor("Cursor does not select this result version")
            after = token["after"]
        selected = read(after, limit + 1)

        def render(kept: list[Item]) -> Page:
            continuation = None
            if len(kept) < len(selected) and kept:
                payload = {"query": key, "scope": "rows", "version": version,
                           "after": selected[len(kept) - 1][0]}
                continuation = self._cipher.encrypt(json.dumps(payload).encode()).decode("ascii")
            return build(kept, continuation)

        return fit_page([item for _, item in selected[:limit]], render)
