from uuid import uuid4

import pytest

from thesistrace._paging import CollectionPagination
from thesistrace.research_access import ResearchActor
from thesistrace.research_agent import ResearchAgentCapabilityRegistry, ResearchAgentModules
from thesistrace.research_errors import ResearchOperationError
from thesistrace.research_run.reporting import report_tables
from thesistrace.research_run.reports import ResearchResults, ResultQuery


def test_unknown_settlement_only_refuses_the_visible_projected_page(monkeypatch):
    reader = ResearchResults(None, None, CollectionPagination(b"p" * 32), None)
    report = {
        "tables": [report_tables()["terminal_holdings"]],
        "coverage": {},
        "account_snapshot": {"as_of": "2026-08-05T15:00:00+08:00"},
    }
    monkeypatch.setattr(reader, "_published", lambda *a, **k: ({}, {}, None, report))
    monkeypatch.setattr(
        "thesistrace.research_run.reports._portfolio_rows",
        lambda *a: [
            {"asset": "A", "shares": 100, "sellable_shares": 100},
            {"asset": "B", "shares": 200, "sellable_shares": None},
        ],
    )
    actor = ResearchActor.owner(uuid4())
    base = {"result_ref": "archive", "table": "terminal_holdings"}

    def read(**arguments):
        return reader.read(actor, ResultQuery.model_validate({**base, **arguments})).root

    selected = {"select": ["asset", "sellable_shares"], "limit": 1}
    first = read(**selected)
    assert first["rows"] == [{"values": {"asset": "A", "sellable_shares": 100}}]
    assert first["next_cursor"]
    with pytest.raises(ResearchOperationError) as error:
        read(**selected, cursor=first["next_cursor"])
    reason = error.value.response.error.model_dump(mode="json", exclude_none=True)
    assert reason["code"] == "INPUT_NOT_READY"
    assert reason["missing_input"] == {"session": "2026-08-05", "catalog_id": "execution_events"}
    registry = ResearchAgentCapabilityRegistry(
        authority=actor,
        modules=ResearchAgentModules(None, None, None, reader, None, None, None),
    )
    rejected = registry.invoke("read_result", {**base, **selected, "cursor": first["next_cursor"]},
                               trace_id="archive_read")
    public = rejected.error.response().error.model_dump(mode="json", exclude_none=True)
    assert {k: v for k, v in public.items() if k != "trace_id"} == reason
    assert [r["values"]["shares"] for r in read(select=["shares"])["rows"]] == [100, 200]
