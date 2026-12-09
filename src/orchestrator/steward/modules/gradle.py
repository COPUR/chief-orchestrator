from __future__ import annotations
import pathlib, re
from .. import core as K
from ._paths import PathCollector

GRADLE_FILES = ["build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts", "gradlew"]


@K.register
class Gradle(PathCollector):
    name = "gradle"
    patterns = ("build", ".gradle")
    markers = {"build": GRADLE_FILES, ".gradle": GRADLE_FILES}
    reason = "Gradle build output"

    def aged_specs(self):
        g = self.rules.get("global_caches") or {}
        out = []
        if g.get("path"):
            out.append((pathlib.Path(g["path"]) / "build-cache-1", g.get("max_age_days", 14), 0, "*"))
        if g.get("daemons"):
            out.append((g["daemons"], g.get("daemon_max_age_days", 3), 0, "*"))
        if g.get("wrapper"):
            out.append((pathlib.Path(g["wrapper"]) / "dists", None, g.get("wrapper_keep_last", 3), "gradle-*"))
        return out

    def referenced_wrappers(self):
        """Wrapper distributions still pinned by a checkout (gradle/wrapper/gradle-wrapper.properties, depth <= 2 under the roots
        and the work root)."""
        roots = [pathlib.Path(r) for r in self.rules.get("roots", [])] + [pathlib.Path(self.ctx.platform.var("work_root"))]
        names = set()
        for r in roots:
            for pat in ("*/gradle/wrapper/gradle-wrapper.properties", "*/*/gradle/wrapper/gradle-wrapper.properties"):
                for f in (r.glob(pat) if r.is_dir() else []):
                    m = re.search(r"distributions/(gradle-[^/]+?)\.zip", f.read_text(errors="replace"))
                    if m:
                        names.add(m.group(1)); names.add(re.sub(r"-(bin|all)$", "", m.group(1)))
        return names

    def aged(self):
        items = super().aged()
        w = (self.rules.get("global_caches") or {}).get("wrapper")
        if not w:
            return items
        dists, keep = str(pathlib.Path(w) / "dists"), self.referenced_wrappers()
        return [i for i in items if not (i.meta.get("root") == dists and pathlib.Path(i.ref).name in keep)]
