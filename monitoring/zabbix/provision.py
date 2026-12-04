#!/usr/bin/env python3
"""Idempotent Zabbix bootstrap: availability checks for backend HTTP + Postgres TCP."""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

ZABBIX_URL = os.environ.get("ZABBIX_URL", "http://zabbix-web:8080").rstrip("/")
ZABBIX_USER = os.environ.get("ZABBIX_USER", "Admin")
ZABBIX_PASSWORD = os.environ.get("ZABBIX_PASSWORD", "zabbix")
API = f"{ZABBIX_URL}/api_jsonrpc.php"
GROUP_NAME = "Todoapp"
WAIT_SECONDS = int(os.environ.get("ZABBIX_PROVISION_WAIT_SECONDS", "180"))


def rpc(method: str, params: dict | list, auth: str | None = None, req_id: int = 1) -> object:
    payload: dict = {
        "jsonrpc": "2.0",
        "method": method,
        "params": params,
        "id": req_id,
    }
    if auth is not None:
        payload["auth"] = auth
    data = json.dumps(payload).encode()
    request = urllib.request.Request(
        API,
        data=data,
        headers={"Content-Type": "application/json-rpc"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        body = json.loads(response.read().decode())
    if "error" in body:
        raise RuntimeError(f"{method}: {body['error']}")
    return body["result"]


def wait_for_api() -> str:
    deadline = time.time() + WAIT_SECONDS
    last_error = "unknown"
    while time.time() < deadline:
        try:
            auth = rpc(
                "user.login",
                {"username": ZABBIX_USER, "password": ZABBIX_PASSWORD},
            )
            if isinstance(auth, str) and auth:
                return auth
        except Exception as exc:  # noqa: BLE001 — retry until ready
            last_error = str(exc)
            time.sleep(5)
    raise RuntimeError(f"Zabbix API not ready after {WAIT_SECONDS}s: {last_error}")


def ensure_group(auth: str) -> str:
    existing = rpc(
        "hostgroup.get",
        {"filter": {"name": [GROUP_NAME]}, "output": ["groupid"]},
        auth=auth,
    )
    if existing:
        return existing[0]["groupid"]
    created = rpc("hostgroup.create", {"name": GROUP_NAME}, auth=auth)
    return created["groupids"][0]


def ensure_host(
    auth: str,
    *,
    host: str,
    name: str,
    dns: str,
    groupid: str,
) -> str:
    existing = rpc(
        "host.get",
        {"filter": {"host": [host]}, "output": ["hostid"]},
        auth=auth,
    )
    if existing:
        return existing[0]["hostid"]
    created = rpc(
        "host.create",
        {
            "host": host,
            "name": name,
            "groups": [{"groupid": groupid}],
            "interfaces": [
                {
                    "type": 1,
                    "main": 1,
                    "useip": 0,
                    "ip": "127.0.0.1",
                    "dns": dns,
                    "port": "10050",
                }
            ],
        },
        auth=auth,
    )
    return created["hostids"][0]


def ensure_item(auth: str, hostid: str, item: dict) -> None:
    existing = rpc(
        "item.get",
        {
            "hostids": hostid,
            "filter": {"key_": item["key_"]},
            "output": ["itemid"],
        },
        auth=auth,
    )
    if existing:
        return
    payload = {"hostid": hostid, **item}
    rpc("item.create", payload, auth=auth)


def ensure_trigger(auth: str, description: str, expression: str) -> None:
    existing = rpc(
        "trigger.get",
        {"filter": {"description": [description]}, "output": ["triggerid"]},
        auth=auth,
    )
    if existing:
        return
    rpc(
        "trigger.create",
        {
            "description": description,
            "expression": expression,
            "priority": 4,
            "manual_close": 1,
        },
        auth=auth,
    )


def disable_default_zabbix_server_host(auth: str) -> None:
    """Default image host points at 127.0.0.1:10050 (no agent there) — noisy and irrelevant."""
    existing = rpc(
        "host.get",
        {"filter": {"host": ["Zabbix server"]}, "output": ["hostid", "status"]},
        auth=auth,
    )
    if not existing:
        return
    hostid = existing[0]["hostid"]
    if str(existing[0].get("status")) == "1":
        return
    rpc("host.update", {"hostid": hostid, "status": 1}, auth=auth)
    print("Disabled default host 'Zabbix server' (no local agent on 127.0.0.1)")


def remove_agent_items(auth: str, hostids: list[str]) -> None:
    """Clean up leftover agent items/triggers if agents were removed."""
    for key in ("agent.ping", "agent.version"):
        items = rpc(
            "item.get",
            {"hostids": hostids, "filter": {"key_": [key]}, "output": ["itemid"]},
            auth=auth,
        )
        if items:
            rpc("item.delete", [i["itemid"] for i in items], auth=auth)
    for desc in ("Backend Zabbix agent is down", "Postgres Zabbix agent is down"):
        triggers = rpc(
            "trigger.get",
            {"filter": {"description": [desc]}, "output": ["triggerid"]},
            auth=auth,
        )
        if triggers:
            rpc("trigger.delete", [t["triggerid"] for t in triggers], auth=auth)


def main() -> int:
    print(f"Waiting for Zabbix API at {API} …")
    try:
        auth = wait_for_api()
    except Exception as exc:  # noqa: BLE001
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1

    disable_default_zabbix_server_host(auth)
    groupid = ensure_group(auth)

    backend_id = ensure_host(
        auth,
        host="todoapp-backend",
        name="Todoapp backend",
        dns="backend",
        groupid=groupid,
    )
    db_id = ensure_host(
        auth,
        host="todoapp-db",
        name="Todoapp Postgres",
        dns="db",
        groupid=groupid,
    )

    remove_agent_items(auth, [backend_id, db_id])

    # Simple checks need an explicit host in the key (DNS name on the Compose network).
    ensure_item(
        auth,
        backend_id,
        {
            "name": "Backend HTTP available",
            "key_": "net.tcp.service[http,backend,8080]",
            "type": 3,
            "value_type": 3,
            "delay": "10s",
            "history": "7d",
        },
    )
    ensure_item(
        auth,
        db_id,
        {
            "name": "Postgres TCP available",
            "key_": "net.tcp.service[tcp,db,5432]",
            "type": 3,
            "value_type": 3,
            "delay": "10s",
            "history": "7d",
        },
    )

    ensure_trigger(
        auth,
        "Backend HTTP is down",
        "max(/todoapp-backend/net.tcp.service[http,backend,8080],#3)=0",
    )
    ensure_trigger(
        auth,
        "Postgres TCP is down",
        "max(/todoapp-db/net.tcp.service[tcp,db,5432],#3)=0",
    )

    rpc("user.logout", [], auth=auth)
    print("Zabbix provisioned: backend HTTP :8080 + Postgres TCP :5432")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except urllib.error.URLError as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1)
