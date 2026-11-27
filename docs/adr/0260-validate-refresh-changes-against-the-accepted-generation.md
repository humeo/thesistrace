# Validate Refresh changes against the accepted Generation

Data Refresh validates changed Market session blocks against the published predecessor, reuses its unchanged immutable partitions, and verifies Financial statements and indicators through their existing incremental source-projection validators. Composition checks Family references, Coverage, calendar coordinates, source identities and fields. The first release receives full validation. Subsequent updates validate their changes and publish the complete release under the same volume lock. Repeating the command reads the current predecessor and checks the requested market date again. This refines the complete release rule in [ADR-0254](0254-publish-data-refresh-as-one-retryable-generation.md).

Readers verify untouched historical files when they open them. A separate `thesistrace-data-operator audit-generation --generation-manifest-sha256 <sha256>` command validates the entire stored generation on the selected mount.
