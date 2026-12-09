"""Minimal Docker Engine API client over the unix socket (stdlib only). No CLI scraping, no volume removal method at all."""
from __future__ import annotations
import http.client, json, socket, struct, urllib.parse


class DockerError(RuntimeError):
    pass


def _q(s):
    return urllib.parse.quote(str(s), safe=":")


class _Conn(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self._path)
        self.sock = s


class DockerAPI:
    def __init__(self, socket_path, timeout=120):
        self.path, self.timeout = socket_path, timeout

    def _req(self, method, url, body=None, raw=False):
        c = _Conn(self.path, self.timeout)
        try:
            data = json.dumps(body).encode() if body is not None else None
            c.request(method, url, body=data, headers={"Content-Type": "application/json"} if data else {})
            r = c.getresponse()
            out = r.read()
        finally:
            c.close()
        if r.status >= 400:
            try:
                msg = json.loads(out).get("message")
            except ValueError:
                msg = out[:200]
            raise DockerError(f"{method} {url.split('?')[0]}: {r.status} {msg}")
        if raw:
            return out
        return json.loads(out) if out else None

    def ping(self):
        try:
            return self._req("GET", "/_ping", raw=True) == b"OK"
        except OSError:
            return False

    def images(self):
        return self._req("GET", "/images/json?all=0")

    def containers(self, all=True):
        return self._req("GET", f"/containers/json?all={1 if all else 0}")

    def inspect_container(self, cid):
        return self._req("GET", f"/containers/{_q(cid)}/json")

    def system_df(self):
        return self._req("GET", "/system/df")

    def remove_image(self, iid):
        return self._req("DELETE", f"/images/{_q(iid)}?noprune=0")

    def remove_container(self, cid, force=False):
        return self._req("DELETE", f"/containers/{_q(cid)}?force={1 if force else 0}&v=0")   # v=0: never its volumes

    def prune_build_cache(self, keep_storage):
        return self._req("POST", f"/build/prune?keep-storage={int(keep_storage)}")

    def exec_run(self, container, cmd):
        e = self._req("POST", f"/containers/{_q(container)}/exec", {"Cmd": list(cmd), "AttachStdout": True, "AttachStderr": True})
        raw = self._req("POST", f"/exec/{e['Id']}/start", {"Detach": False, "Tty": False}, raw=True)
        out, i = [], 0
        while i + 8 <= len(raw):                       # multiplexed stream frames: 8-byte header + payload
            n = struct.unpack(">I", raw[i + 4:i + 8])[0]
            out.append(raw[i + 8:i + 8 + n]); i += 8 + n
        info = self._req("GET", f"/exec/{e['Id']}/json") or {}
        return {"exit": info.get("ExitCode"), "output": b"".join(out).decode(errors="replace")}
