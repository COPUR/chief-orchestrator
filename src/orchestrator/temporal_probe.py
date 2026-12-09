"""Pure Temporal API probes (no host specifics): which pollers Temporal sees on a task queue."""
from __future__ import annotations


async def pollers(client, queue: str) -> dict:
    """{"workflow": [identity...], "activity": [identity...]}; an identity is `<pid>@<hostname>`."""
    from temporalio.api.enums.v1 import TaskQueueType
    from temporalio.api.taskqueue.v1 import TaskQueue
    from temporalio.api.workflowservice.v1 import DescribeTaskQueueRequest
    out = {}
    for kind, t in (("workflow", TaskQueueType.TASK_QUEUE_TYPE_WORKFLOW), ("activity", TaskQueueType.TASK_QUEUE_TYPE_ACTIVITY)):
        r = await client.workflow_service.describe_task_queue(
            DescribeTaskQueueRequest(namespace=client.namespace, task_queue=TaskQueue(name=queue), task_queue_type=t))
        out[kind] = [p.identity for p in r.pollers]
    return out
