import asyncio, concurrent.futures, pathlib, subprocess, sys, uuid
import pytest
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from temporalio.worker import Worker
from orchestrator.client import connect
from orchestrator import worker as W


@pytest.fixture()
def run_in_worker():
    """Run an async scenario with an in-process worker (all workflows + activities) on a throwaway task queue
    of the REAL Temporal server (namespace agentops), so workflow and activity code is measured by coverage."""
    def runner(scenario):
        async def go():
            c = await connect()
            q = f"it-{uuid.uuid4().hex[:8]}"
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                w = Worker(c, task_queue=q, workflows=W.WORKFLOWS, activities=W.ACTS, activity_executor=ex)
                async with w:
                    return await scenario(c, q)
        return asyncio.run(go())
    return runner


def _g(r, *a):
    return subprocess.run(["git", *a], cwd=r, check=True, text=True, capture_output=True).stdout.strip()


class LocalRepo:
    def __init__(self, path, base, branch):
        self.path, self.base, self.branch = path, base, branch

    def __str__(self):
        return str(self.path)


@pytest.fixture()
def local_repo(tmp_path):
    r = tmp_path / "fx"; r.mkdir()
    _g(r, "init", "-q", "-b", "main"); _g(r, "config", "user.email", "t@x.invalid"); _g(r, "config", "user.name", "t")
    (r / "package.json").write_text('{"name":"fx","version":"1.0.0"}')
    (r / "package-lock.json").write_text('{"name":"fx","version":"1.0.0","lockfileVersion":3,"requires":true,"packages":{"":{"name":"fx","version":"1.0.0"}}}')
    (r / "ok.js").write_text("exports.add=(a,b)=>a+b;\n")
    _g(r, "add", "-A"); _g(r, "commit", "-qm", "base")
    base = _g(r, "rev-parse", "HEAD")

    def branch(name, files):
        _g(r, "checkout", "-q", "-b", name, base)
        for p, c in files.items():
            (r / p).write_text(c)
        _g(r, "add", "-A"); _g(r, "commit", "-qm", name)
        return _g(r, "rev-parse", "HEAD")
    return LocalRepo(r, base, branch)
