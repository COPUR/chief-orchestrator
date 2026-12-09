"""Suite-wide: tests never write to the production iam_audit store (it is append-only and cannot be cleaned).
Unless a test opts in (the PG integration tests build their own throwaway schema), AAA audit goes to a temp file."""
import os, pathlib, sys, tempfile
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
os.environ.setdefault("AAA_AUDIT_STORE", "file")
os.environ.setdefault("AAA_AUDIT_FILE", str(pathlib.Path(tempfile.mkdtemp(prefix="aaa-test-")) / "audit.jsonl"))
