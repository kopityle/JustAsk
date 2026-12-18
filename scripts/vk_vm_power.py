#!/usr/bin/env python3
"""Stop or start a VM in VK Cloud (OpenStack Nova API).

Uses only Python standard library. Credentials are read from environment:
  VK_AUTH_URL            Keystone v3 URL (default: https://infra.mail.ru:35357/v3)
  VK_USERNAME            OpenStack user name/login
  VK_PASSWORD            OpenStack password
  VK_PROJECT_ID          Project ID (preferred) or VK_PROJECT_NAME
  VK_PROJECT_NAME        Project name (used if VK_PROJECT_ID is empty)
  VK_USER_DOMAIN_NAME    default: users
  VK_PROJECT_DOMAIN_NAME default: users
  VK_REGION_NAME         optional region filter from service catalog
  VK_COMPUTE_URL         optional explicit Nova endpoint override
  VK_VM_ID               VM (server) ID
  VK_ACTION_TIMEOUT      seconds to wait for state change (default: 900)

Usage:
  python scripts/vk_vm_power.py stop
  python scripts/vk_vm_power.py start
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Optional, Tuple


def env(name: str, default: str = "") -> str:
    value = os.environ.get(name, "").strip()
    return value or default


def require(name: str) -> str:
    value = env(name)
    if not value:
        print(f"ERROR: required environment variable {name} is not set", file=sys.stderr)
        sys.exit(2)
    return value


def http_json(
    method: str,
    url: str,
    headers: Optional[dict] = None,
    payload: Optional[dict] = None,
    timeout: int = 30,
) -> Tuple[int, dict, Any, str]:
    body = None
    req_headers = {"Accept": "application/json", "User-Agent": "justask-vk-vm-power/1.0"}
    if headers:
        req_headers.update(headers)
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            data = json.loads(raw) if raw.strip() else None
            return resp.status, hdrs, data, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        hdrs = {k.lower(): v for k, v in exc.headers.items()}
        try:
            data = json.loads(raw) if raw.strip() else None
        except json.JSONDecodeError:
            data = None
        return exc.code, hdrs, data, raw
    except urllib.error.URLError as exc:
        print(f"ERROR: request to {url} failed: {exc.reason}", file=sys.stderr)
        sys.exit(1)


def error_text(data: Any, raw: str) -> str:
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            return err.get("message") or err.get("title") or raw[:500]
        if data.get("message"):
            return str(data["message"])
        if data.get("detail"):
            return str(data["detail"])
    return raw[:500]


def authenticate() -> Tuple[str, str]:
    auth_url = env("VK_AUTH_URL", "https://infra.mail.ru:35357/v3").rstrip("/")
    if not auth_url.endswith("/v3"):
        auth_url = auth_url + "/v3"

    username = require("VK_USERNAME")
    password = require("VK_PASSWORD")
    project_id = env("VK_PROJECT_ID")
    project_name = env("VK_PROJECT_NAME")
    if not project_id and not project_name:
        print("ERROR: set VK_PROJECT_ID (or VK_PROJECT_NAME)", file=sys.stderr)
        sys.exit(2)

    user_domain = env("VK_USER_DOMAIN_NAME", "users")
    project_domain = env("VK_PROJECT_DOMAIN_NAME", "users")

    auth_body: dict = {
        "auth": {
            "identity": {
                "methods": ["password"],
                "password": {
                    "user": {
                        "name": username,
                        "domain": {"name": user_domain},
                        "password": password,
                    }
                },
            },
            "scope": {
                "project": (
                    {"id": project_id}
                    if project_id
                    else {"name": project_name, "domain": {"name": project_domain}}
                )
            },
        }
    }

    status, headers, data, raw = http_json("POST", f"{auth_url}/auth/tokens", payload=auth_body)
    if status not in (200, 201):
        print(f"ERROR: Keystone auth failed ({status}): {error_text(data, raw)}", file=sys.stderr)
        sys.exit(1)

    token = headers.get("x-subject-token", "")
    if not token:
        print("ERROR: Keystone response has no X-Subject-Token header", file=sys.stderr)
        sys.exit(1)

    compute_url = env("VK_COMPUTE_URL").rstrip("/")
    if not compute_url:
        region = env("VK_REGION_NAME")
        catalog = (data or {}).get("token", {}).get("catalog", [])
        candidates = []
        for service in catalog:
            if service.get("type") != "compute":
                continue
            for ep in service.get("endpoints", []):
                if ep.get("interface") != "public":
                    continue
                if region and ep.get("region") != region:
                    continue
                url = (ep.get("url") or "").rstrip("/")
                if url:
                    candidates.append(url)
        if not candidates:
            print("ERROR: no public compute endpoint found in Keystone catalog", file=sys.stderr)
            print("Hint: set VK_REGION_NAME or VK_COMPUTE_URL", file=sys.stderr)
            sys.exit(1)
        compute_url = candidates[0]

    return token, compute_url


def get_server(token: str, compute_url: str, vm_id: str) -> dict:
    status, _, data, raw = http_json(
        "GET",
        f"{compute_url}/servers/{vm_id}",
        headers={"X-Auth-Token": token},
    )
    if status != 200:
        print(f"ERROR: cannot read VM {vm_id} ({status}): {error_text(data, raw)}", file=sys.stderr)
        sys.exit(1)
    return (data or {}).get("server", {})


def main() -> None:
    parser = argparse.ArgumentParser(description="Start/stop a VK Cloud VM via OpenStack Nova API")
    parser.add_argument("action", choices=["stop", "start"])
    args = parser.parse_args()

    vm_id = require("VK_VM_ID")
    action = args.action
    token, compute_url = authenticate()

    server = get_server(token, compute_url, vm_id)
    current = server.get("status", "UNKNOWN")
    name = server.get("name", vm_id)
    print(f"VM {name} ({vm_id}): current status={current}, requested action={action}")

    already = {
        "stop": {"SHUTOFF", "STOPPED"},
        "start": {"ACTIVE"},
    }[action]
    if current in already:
        print(f"Nothing to do: VM is already {current}")
        return

    payload = {"os-stop": None} if action == "stop" else {"os-start": None}
    status, _, data, raw = http_json(
        "POST",
        f"{compute_url}/servers/{vm_id}/action",
        headers={"X-Auth-Token": token},
        payload=payload,
    )
    if status not in (200, 202, 204):
        print(f"ERROR: {action} action failed ({status}): {error_text(data, raw)}", file=sys.stderr)
        sys.exit(1)

    timeout = int(env("VK_ACTION_TIMEOUT", "900"))
    deadline = time.time() + timeout
    last_status = None
    target = {"stop": {"SHUTOFF", "STOPPED"}, "start": {"ACTIVE"}}[action]
    while time.time() < deadline:
        server = get_server(token, compute_url, vm_id)
        current = server.get("status", "UNKNOWN")
        if current != last_status:
            print(f"status={current} task_state={server.get('task_state')}")
            last_status = current
        if current in target and server.get("task_state") in (None, ""):
            print(f"OK: VM {name} is {current}")
            return
        if current == "ERROR":
            print(f"ERROR: VM entered ERROR state (task_state={server.get('task_state')})", file=sys.stderr)
            sys.exit(1)
        time.sleep(5)

    print(f"ERROR: timeout after {timeout}s waiting for {action}; last status={last_status}", file=sys.stderr)
    sys.exit(1)


if __name__ == "__main__":
    main()
