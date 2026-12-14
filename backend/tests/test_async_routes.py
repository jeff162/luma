"""An `async def` route does no work of its own on the event loop.

FastAPI runs a plain `def` route on a worker thread, and an `async def` one on the event loop itself, where
anything synchronous it does holds every other request until it returns: the Tasks poll, an import's
progress poll, sign-in. So a route is `async def` only to await its upload, and hands the rest to
`run_in_threadpool` (`docs/architecture.md` → *Database concurrency*). Checked over the routers' own
tables, so a new route is covered without being listed.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import pkgutil
import textwrap
import unittest

from fastapi import APIRouter

import backend.routers as routers_package

_CONNECTION_OPENERS = {"get_db", "get_control_db"}


def _async_routes():
    seen = set()
    for info in pkgutil.walk_packages(routers_package.__path__, routers_package.__name__ + "."):
        router = getattr(importlib.import_module(info.name), "router", None)
        if not isinstance(router, APIRouter):
            continue
        for route in router.routes:
            endpoint = getattr(route, "endpoint", None)
            if inspect.iscoroutinefunction(endpoint) and endpoint not in seen:
                seen.add(endpoint)
                yield f"{info.name}.{endpoint.__name__}", endpoint


def _called_names(endpoint) -> set[str]:
    tree = ast.parse(textwrap.dedent(inspect.getsource(endpoint)))
    return {
        getattr(node.func, "id", getattr(node.func, "attr", None))
        for node in ast.walk(tree) if isinstance(node, ast.Call)
    }


class AsyncRouteTests(unittest.TestCase):
    def test_async_routes_hand_their_work_to_the_threadpool(self):
        routes = list(_async_routes())
        self.assertGreater(len(routes), 3, "the route walk found too few async routes to mean anything")
        offenders = []
        for name, endpoint in routes:
            called = _called_names(endpoint)
            if "run_in_threadpool" not in called:
                offenders.append(f"{name}: works on the event loop; make it a plain def, or run_in_threadpool "
                                 "everything after its await")
            elif called & _CONNECTION_OPENERS:
                offenders.append(f"{name}: opens a database connection on the event loop")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
