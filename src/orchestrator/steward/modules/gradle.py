from __future__ import annotations
import pathlib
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
            out.append((pathlib.Path(g["wrapper"]) / "dists", None, g.get("wrapper_keep_last", 3), "*"))
        return out
