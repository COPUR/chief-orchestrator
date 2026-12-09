"""A small JSON HTTP client for source/sink adapters: rate-limit aware (429 Retry-After, 5xx and network errors with capped
exponential backoff), GET/POST/PUT only (an adapter can never DELETE or PATCH at the source), no credential in any error or
log (headers are never echoed, bodies are masked)."""
from __future__ import annotations
import json, time, urllib.error, urllib.parse, urllib.request
from ..mask import mask

ALLOWED_METHODS = ("GET", "POST", "PUT")


class HttpError(RuntimeError):
    def __init__(self, status, msg):
        super().__init__(f"HTTP {status}: {mask(msg)[:300]}")
        self.status = status


class MethodRefused(PermissionError):
    pass


class RetriesExhausted(RuntimeError):
    pass


class JsonClient:
    def __init__(self, base: str, headers: dict, opts: dict, opener=urllib.request.urlopen, sleep=time.sleep):
        self.base, self._headers, self.o, self.opener, self.sleep = base.rstrip("/"), dict(headers), opts, opener, sleep
        self.waits = []          # observable backoff decisions (seconds), for tests and metrics

    def _delay(self, attempt, retry_after=None):
        if retry_after:
            try:
                return min(float(retry_after), float(self.o["backoff_max_s"]))
            except ValueError:
                pass
        return min(float(self.o["backoff_base_s"]) * (2 ** attempt), float(self.o["backoff_max_s"]))

    def request(self, method, path, query=None, body=None, raw=False):
        method = method.upper()
        if method not in ALLOWED_METHODS:
            raise MethodRefused(f"{method} is not allowed: adapters never delete or patch at the source")
        url = self.base + path + (("?" + urllib.parse.urlencode(query, doseq=True)) if query else "")
        data = json.dumps(body).encode() if body is not None else None
        hdrs = {"Accept": "application/json", **self._headers}
        if data is not None:
            hdrs["Content-Type"] = "application/json"
        last = None
        for attempt in range(int(self.o["max_retries"]) + 1):
            req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
            try:
                with self.opener(req, timeout=float(self.o["timeout_s"])) as r:
                    payload = r.read(int(self.o.get("max_download_bytes", 65536)) + 1 if raw else -1)
                    if raw:
                        if len(payload) > int(self.o.get("max_download_bytes", 65536)):
                            raise HttpError(413, "download larger than max_download_bytes")
                        return payload
                    return json.loads(payload) if payload.strip() else {}
            except urllib.error.HTTPError as e:
                if e.code == 429 or 500 <= e.code < 600:
                    last = f"HTTP {e.code}"
                    if attempt < int(self.o["max_retries"]):
                        w = self._delay(attempt, e.headers.get("Retry-After") if e.headers else None)
                        self.waits.append(w); self.sleep(w)
                        continue
                    break
                try:
                    msg = e.read().decode("utf-8", "replace")
                except Exception:
                    msg = ""
                raise HttpError(e.code, msg) from None
            except urllib.error.URLError as e:
                last = f"network: {type(e.reason).__name__ if hasattr(e, 'reason') else type(e).__name__}"
                if attempt < int(self.o["max_retries"]):
                    w = self._delay(attempt); self.waits.append(w); self.sleep(w)
                    continue
                break
        raise RetriesExhausted(f"{method} {urllib.parse.urlparse(url).path}: gave up after retries ({last})")
