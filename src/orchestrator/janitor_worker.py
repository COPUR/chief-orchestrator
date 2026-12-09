"""Service slot `janitor` (platform-services registry: module orchestrator.janitor_worker) -> the Artifact Steward worker."""
from .steward.worker import main  # noqa: F401
