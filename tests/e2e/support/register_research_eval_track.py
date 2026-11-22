"""Register a manual tracking fixture on the recorded evaluation calendar."""

import json
import os
import sys
from datetime import datetime
from uuid import UUID

from thesistrace.entrypoints.runtime import CoreSettings, open_core_runtime
from thesistrace.research_access import ResearchActor
from thesistrace.research_authoring.forward import StartForward


def main():
    if os.environ.get("THESISTRACE_ENVIRONMENT") != "test":
        raise RuntimeError("Isolated test environment required")
    owner, plan_ref, source_ref, session = sys.argv[1:]
    with open_core_runtime(CoreSettings.from_environment()) as runtime:
        runtime.forward_tests.clock = lambda: datetime.fromisoformat(session + "T09:00:00+08:00")
        receipt = runtime.forward_tests.start(
            ResearchActor.owner(UUID(owner)),
            StartForward(
                request_id="evaluation-forward-fixture",
                plan={"plan_ref": plan_ref},
                data_source_ref=source_ref,
                initial_state={"kind": "cash", "currency": "CNY", "amount": "100000.00"},
            ),
        )
        print(json.dumps({"forward_test_id": receipt.forward_test_id}))


if __name__ == "__main__":
    main()
