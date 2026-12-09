"""Built-in stack modules (one per stack). Importing this package registers them with the core registry."""
from . import (agent_caches, agent_scratch, buildx_cache, codeql_db, dind_volumes, docker_containers, docker_images, git_worktree, gradle, kind, logs,  # noqa: F401
               node, python, release_package, runner_work, scanner_db)
