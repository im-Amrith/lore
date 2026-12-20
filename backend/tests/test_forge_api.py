"""Lore for Jira (Forge): FIT verification, JSON-RPC parsing and the A2A task flow, with a local RSA key."""

import asyncio
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lore import forge_api
from lore.config import get_settings

APP_ID = "ari:cloud:ecosystem::app/00000000-0000-0000-0000-000000000000"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def fit(cloud="cloud-1", key=KEY, **over):
    claims = {
        "iss": "forge/invocation-token", "aud": APP_ID, "exp": int(time.time()) + 300, "iat": int(time.time()),
        "app": {"id": APP_ID, "tenantApiBaseUrl": f"https://api.atlassian.com/ex/jira/{cloud}"},
        "context": {"cloudId": cloud},
    }
    claims.update(over)
    return jwt.encode(claims, key, algorithm="RS256")


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(get_settings(), "forge_app_id", APP_ID)
    monkeypatch.setattr(forge_api, "INSTALLS_FILE", tmp_path / "installs.json")
    forge_api.TASKS.clear()
    calls = []

    async def handler(f, token, inv):
        calls.append((f.cloud_id, token, inv))
        return f"Commented on {inv.issue_key}."

    app = FastAPI()
    app.include_router(forge_api.router)
    app.state.fit_key_for = lambda token: KEY.public_key()
    app.state.forge_handler = handler
    with TestClient(app) as c:
        c.calls = calls
        yield c


def headers(token=None, system="sys-token"):
    h = {"Authorization": f"Bearer {token or fit()}"}
    if system:
        h["x-forge-oauth-system"] = system
    return h


ASSIGN = {
    "jsonrpc": "2.0", "id": "r1", "method": "SendMessage",
    "params": {"message": {"role": "ROLE_USER", "messageId": "m1", "parts": [
        {"text": "You have been assigned to a work item \"Rebalance storm\". Get started."},
        {"data": {"userAccountId": "u", "agentAccountId": "a", "invocationType": "ISSUE_ASSIGNMENT",
                  "issue": {"id": "10001", "fields": {"key": "LORE-1", "summary": "Rebalance storm",
                                                      "description": "KAFKA-12345"}}}},
    ]}},
}


# ------------------------------------------------------------------ FIT

def test_fit_rejects_missing_wrong_key_wrong_aud_expired(client):
    assert client.post("/a2a", json=ASSIGN).status_code == 401
    assert client.post("/a2a", json=ASSIGN, headers=headers(fit(key=OTHER_KEY))).status_code == 401
    assert client.post("/a2a", json=ASSIGN, headers=headers(fit(aud="ari:cloud:ecosystem::app/other"))).status_code == 401
    assert client.post("/a2a", json=ASSIGN, headers=headers(fit(exp=int(time.time()) - 120))).status_code == 401
    assert client.post("/a2a", json=ASSIGN, headers=headers(fit(iss="someone-else"))).status_code == 401


def test_fit_rejects_isolated_cloud_and_missing_base_url(client):
    ic = fit(context={"cloudId": "c", "icLabel": "ic-1"})
    assert client.post("/a2a", json=ASSIGN, headers=headers(ic)).status_code == 401
    no_base = fit(app={"id": APP_ID})
    assert client.post("/a2a", json=ASSIGN, headers=headers(no_base)).status_code == 401


def test_fit_refuses_everything_without_app_id(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "forge_app_id", "")
    assert client.post("/a2a", json=ASSIGN, headers=headers()).status_code == 401


def test_parse_fit_falls_back_to_installation_contexts():
    f = forge_api.parse_fit({"app": {"id": APP_ID, "tenantApiBaseUrl": "https://x/",
                                     "installation": {"contexts": [{"cloudId": "c9"}]}}}, APP_ID)
    assert (f.cloud_id, f.api_base_url) == ("c9", "https://x")


# ------------------------------------------------------------------ JSON-RPC

def test_parse_message_assignment_and_mention():
    inv = forge_api.parse_message(ASSIGN["params"])
    assert (inv.invocation_type, inv.issue_key, inv.issue_id, inv.summary) == ("ISSUE_ASSIGNMENT", "LORE-1", "10001", "Rebalance storm")
    mention = forge_api.parse_message({"message": {"parts": [{"text": "mentioned"}, {"data": {
        "invocationType": "ISSUE_COMMENT_MENTION", "issue": {"id": "2", "fields": {"key": "LORE-2"}},
        "comment": {"id": "91", "body": "who knows this?"}}}]}})
    assert (mention.comment_id, mention.comment_body) == ("91", "who knows this?")
    chat = forge_api.parse_message({"message": {"parts": [{"text": "hi"}]}})
    assert (chat.invocation_type, chat.issue_key, chat.text) == ("CHAT", "", "hi")


def test_rpc_errors(client):
    h = headers()
    assert client.post("/a2a", content=b"{not json", headers=h).json()["error"]["code"] == -32700
    assert client.post("/a2a", json={"id": 1, "method": "SendMessage"}, headers=h).json()["error"]["code"] == -32600
    assert client.post("/a2a", json={"jsonrpc": "2.0", "id": 1, "method": "Nope"}, headers=h).json()["error"]["code"] == -32601
    r = client.post("/a2a", json={"jsonrpc": "2.0", "id": 2, "method": "GetTask", "params": {"id": "missing"}}, headers=h)
    assert r.json()["error"]["code"] == -32001


# ------------------------------------------------------------------ task flow

def test_assignment_creates_task_then_completes(client):
    r = client.post("/a2a", json=ASSIGN, headers=headers())
    body = r.json()
    assert body["id"] == "r1"
    task = body["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_WORKING"
    assert task["id"] and task["contextId"] and task["status"]["message"]["role"] == "ROLE_AGENT"
    for _ in range(50):
        got = client.post("/a2a", json={"jsonrpc": "2.0", "id": "r2", "method": "GetTask",
                                        "params": {"id": task["id"]}}, headers=headers()).json()["result"]
        if got["status"]["state"] != "TASK_STATE_WORKING":
            break
        time.sleep(0.02)
    assert got["status"]["state"] == "TASK_STATE_COMPLETED"
    assert got["status"]["message"]["parts"][0]["text"] == "Commented on LORE-1."
    assert "task" not in got  # GetTask returns the task itself
    cloud, token, inv = client.calls[0]
    assert (cloud, token, inv.issue_key) == ("cloud-1", "sys-token", "LORE-1")


def test_tasks_are_isolated_per_site(client):
    task = client.post("/a2a", json=ASSIGN, headers=headers()).json()["result"]["task"]
    r = client.post("/a2a", json={"jsonrpc": "2.0", "id": 3, "method": "GetTask", "params": {"id": task["id"]}},
                    headers=headers(fit(cloud="cloud-2")))
    assert r.json()["error"]["code"] == -32001


def test_send_without_system_token_is_an_error(client):
    r = client.post("/a2a", json=ASSIGN, headers=headers(system=None))
    assert r.json()["error"]["code"] == -32603
    assert not client.calls


def test_chat_without_issue_completes_with_help(client):
    msg = {"jsonrpc": "2.0", "id": 4, "method": "SendMessage", "params": {"message": {"parts": [{"text": "hi"}]}}}
    task = client.post("/a2a", json=msg, headers=headers()).json()["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    assert not client.calls


def test_failed_handler_marks_task_failed(client):
    async def boom(f, token, inv):
        raise RuntimeError("Jira comment failed: HTTP 403")
    client.app.state.forge_handler = boom
    task = client.post("/a2a", json=ASSIGN, headers=headers()).json()["result"]["task"]
    for _ in range(50):
        state = forge_api.TASKS[("cloud-1", task["id"])].state
        if state != "TASK_STATE_WORKING":
            break
        time.sleep(0.02)
    assert state == "TASK_STATE_FAILED"


def test_cancel(client):
    async def slow(f, token, inv):
        await asyncio.sleep(5)
        return "late"
    client.app.state.forge_handler = slow
    task = client.post("/a2a", json=ASSIGN, headers=headers()).json()["result"]["task"]
    r = client.post("/a2a", json={"jsonrpc": "2.0", "id": 5, "method": "CancelTask", "params": {"id": task["id"]}},
                    headers=headers()).json()
    assert r["result"]["status"]["state"] == "TASK_STATE_CANCELED"
    again = client.post("/a2a", json={"jsonrpc": "2.0", "id": 6, "method": "CancelTask", "params": {"id": task["id"]}},
                        headers=headers()).json()
    assert again["error"]["code"] == -32002


# ------------------------------------------------------------------ install

def test_installed_records_site(client):
    r = client.post("/forge/installed", json={"eventType": "avi:forge:installed:app"}, headers=headers(system=None))
    assert r.status_code == 204
    data = forge_api.json.loads(forge_api.INSTALLS_FILE.read_text(encoding="utf-8"))
    assert data["cloud-1"]["last_event"] == "avi:forge:installed:app"
    assert client.post("/forge/installed", json={}).status_code == 401


def test_adf_comment_shape():
    doc = forge_api.adf([forge_api.t("a", strong=True), forge_api.t("b", href="https://x")])
    para = doc["content"][0]["content"]
    assert doc["type"] == "doc" and para[0]["marks"] == [{"type": "strong"}]
    assert para[1]["marks"][0]["attrs"]["href"] == "https://x"
