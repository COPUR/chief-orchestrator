# Temporal Workflow Versioning Policy (PLT-212)

- **Standard**: All command-sequence changes in `@workflow.defn` classes MUST be guarded with `workflow.patched("<immutable-patch-id>")` and recorded in `policy/workflow-versioning-inventory.json`.
- **Single worker pool**: `workflow.patched` is mandatory whenever a single worker pool polls a task queue. Multi-build worker build-ID versioning applies only when multi-build worker pools are explicitly active in deployment config.
- **Pure non-command edits**: Docstrings, comments, and type annotations that leave the normalized command AST fingerprint unchanged do not require a patch ID.
- **Three-stage patch removal**:
  1. `workflow.patched(id)` active in production.
  2. `workflow.deprecate_patch(id)` only after `evaluate_patch_retirement` confirms `0` open pre-patch executions in the family namespace.
  3. Full branch deletion only after `0` Stage-1 executions remain open.
