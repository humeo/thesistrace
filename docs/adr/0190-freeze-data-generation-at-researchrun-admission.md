# Freeze the Data Generation at ResearchRun admission

Superseded for historical experiments on Cloudflare and Contabo by [ADR-0264](0264-run-research-apis-on-cloudflare-and-compute-on-contabo.md). The original decision follows.

ResearchRun admission freezes and retains the current validated Data Generation before queueing, and every Attempt uses that same Generation through success, failure, or cancellation. Queue delay, retry, Worker loss, and concurrent Refresh therefore cannot change the accepted research question.
