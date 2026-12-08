"""Read-only CLI: list card runs by search attributes and print results (masked)."""
import asyncio, json, sys
from .client import connect
from .mask import mask


async def main(argv):
    c = await connect()
    if argv[0] == "list":
        q = argv[1] if len(argv) > 1 else 'Chief="DEN"'
        async for w in c.list_workflows(q):
            sa = {k: v for k, v in (w.search_attributes or {}).items()}
            print(w.id, w.status.name if w.status else "?", json.dumps(sa, default=str))
    elif argv[0] == "result":
        r = await c.get_workflow_handle(argv[1]).result()
        print(mask(json.dumps(r, indent=1, default=str)))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
