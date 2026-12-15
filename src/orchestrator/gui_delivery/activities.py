"""Temporal gui-delivery activity with RBAC enforcement."""
from __future__ import annotations

from temporalio import activity

from .. import auth as _auth
from . import port


@activity.defn
def run_gui_delivery_activity(
    cfg: dict,
    actor: dict | None = None,
    order_id: str = "",
    chief: str = "",
    chat_title: str = "",
    app_bundle_id: str = "",
    order_text: str = "",
    runtime=None,
) -> dict:
    role = (actor or {}).get("role")
    if not (_auth.can(role, "gui.deliver") and _auth.can(role, "gui.read")):
        raise PermissionError(f"actor role {role!r} denied gui.deliver/gui.read")
    gd_cfg = cfg["gui_delivery"]
    adapter = port.build_adapter(gd_cfg["adapter"], gd_cfg, runtime=runtime)
    req = port.DeliveryRequest(
        order_id=order_id,
        chief=chief,
        chat_title=chat_title,
        app_bundle_id=app_bundle_id,
        order_text=order_text,
    )
    return adapter.deliver(req, release_cfg=cfg.get("release"))
