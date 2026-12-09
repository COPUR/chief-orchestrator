from __future__ import annotations
from .. import core as K


@K.register
class RunnerWork(K.ArtifactCollector):
    """Runner _work is cleaned INSIDE the runner by the post-job hook (bin/runner-post-job.sh). This module is the event-side record
    and fallback: on ci_job_done it plans the job's leftover temp dir via the same allowlisted in-container clean."""
    name = "runner_work"

    def discover(self):
        return [K.Item(self.name, "runner_clean", r["container"], 0, f"runner {r['container']} _work/_temp", owner={"repo": r.get("repo")})
                for r in self.rules.get("runners", [])]

    def classify_owner(self, item):
        return dict(item.owner)

    def plan(self, event):
        if event.type != "ci_job_done" or event.type not in self.obsolete_on():
            return []
        if (event.data or {}).get("hook_cleaned"):
            return []                               # the post-job hook already cleaned this job
        want = (event.data or {}).get("runner")
        return [i for i in self.discover() if want and i.ref == want]
