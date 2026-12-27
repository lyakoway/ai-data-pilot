"""Every registered route must answer, not crash.

The scenario-run route answered 500 to every call for a month while the whole
suite stayed green: no test touched it. This smoke pass over every
route/method pair guards against that class of regression. It catches "route
crashes" — not "route misbehaves".
"""
from __future__ import annotations

import re

from fastapi.testclient import TestClient

from app.tenancy import DEFAULT_WORKSPACE_ID


def test_every_route_is_reachable(tmp_db):
    from fastapi.routing import APIRoute

    from app.main import create_app

    app = create_app()
    client = TestClient(app, raise_server_exceptions=False)
    broken = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        path = re.sub(r"\{[^}]+\}", "zz", route.path)
        for method in sorted(route.methods):
            if method in ("HEAD", "OPTIONS"):
                continue
            r = client.request(method, path, json={},
                               headers={"X-Workspace-Id": DEFAULT_WORKSPACE_ID})
            if r.status_code >= 500:
                broken.append(f"{method} {route.path} -> {r.status_code}")
    assert broken == [], broken
