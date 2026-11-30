import json

from starlette.testclient import TestClient

from telegram_user_mcp.config import Config
from telegram_user_mcp.http import build_http_app


BASE_URL = "http://127.0.0.1:8765"
ACCEPT = {"Accept": "application/json, text/event-stream"}
RUN = "test-a123bcde"


def call_tool(client, name, arguments=None, *, headers=None):
    return client.post("/mcp", headers={**ACCEPT, **(headers or {})}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": arguments or {}},
    })


def test_http_keys_profiles_and_artifacts_are_isolated(tmp_path):
    first = Config(profile_dir=tmp_path / "qa-1")
    second = Config(profile_dir=tmp_path / "qa-2")
    for config, video in ((first, b"first"), (second, b"second")):
        folder = config.recordings_dir / RUN
        folder.mkdir(parents=True)
        (folder / "demo.webm").write_bytes(video)
        (folder / "private.txt").write_bytes(b"private")

    key_one, key_two = "Bearer first-key", "Bearer second-key"
    with (
        TestClient(build_http_app(first, "first-key"), base_url=BASE_URL) as client_one,
        TestClient(build_http_app(second, "second-key"), base_url=BASE_URL) as client_two,
    ):
        assert call_tool(client_one, "tg_status").status_code == 401
        assert call_tool(client_one, "tg_status",
                         headers={"Authorization": key_two}).status_code == 401
        headers_one = {"Authorization": key_one}
        headers_two = {"Authorization": key_two}
        for client, headers, config in ((client_one, headers_one, first),
                                        (client_two, headers_two, second)):
            response = call_tool(client, "tg_status", headers=headers)
            assert response.status_code == 200
            payload = json.loads(response.json()["result"]["content"][0]["text"])
            assert payload["profile_dir"] == str(config.profile_dir)
            assert payload["browser_open"] is False

        url = f"/artifacts/{RUN}/demo.webm"
        assert client_one.get(url, headers=headers_one).content == b"first"
        assert client_one.get(url, headers=headers_two).status_code == 401
        assert client_two.get(url, headers=headers_two).content == b"second"
        assert client_one.get(f"/artifacts/{RUN}/private.txt", headers=headers_one).status_code == 404
        assert client_one.get(url, headers={**headers_one, "Origin": "https://other.invalid"}).status_code == 403


def test_remote_file_tools_reject_paths_outside_the_upload_directory(tmp_path):
    other_file = tmp_path / "not-for-upload.txt"
    other_file.write_text("outside the configured uploads", encoding="utf-8")
    config = Config(profile_dir=tmp_path / "account")
    app = build_http_app(config, "test-key", upload_dir=tmp_path / "uploads")
    with TestClient(app, base_url=BASE_URL) as client:
        response = call_tool(client, "tg_send_file", {"path": str(other_file)},
                             headers={"Authorization": "Bearer test-key"})
        assert response.status_code == 200
        payload = json.loads(response.json()["result"]["content"][0]["text"])
        assert payload["error"] == "adapter_error"
        assert "upload directory" in payload["message"]
