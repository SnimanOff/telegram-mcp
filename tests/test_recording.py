import asyncio
import json
from pathlib import Path

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from telegram_user_mcp.config import Config
from telegram_user_mcp.errors import RecordingError
from telegram_user_mcp.recording import _ffmpeg_executable
from telegram_user_mcp.server import build_server
from telegram_user_mcp.session import BrowserSession


class FixtureConfig(Config):
    @property
    def base_url(self) -> str:
        return (self.profile_dir.parent / "chat.html").as_uri()


def payload(result) -> dict:
    return json.loads(result.content[0].text)


async def test_two_browser_profiles_run_in_parallel(tmp_path):
    (tmp_path / "chat.html").write_text('<div id="page-chats">Test chat</div>', encoding="utf-8")
    first = BrowserSession(FixtureConfig(profile_dir=tmp_path / "first"))
    second = BrowserSession(FixtureConfig(profile_dir=tmp_path / "second"))
    try:
        await asyncio.gather(first.start(), second.start())
        await first.page.evaluate("localStorage.setItem('account', 'first')")
        await second.page.evaluate("localStorage.setItem('account', 'second')")
        assert await first.page.evaluate("localStorage.getItem('account')") == "first"
        assert await second.page.evaluate("localStorage.getItem('account')") == "second"
        await first.stop()
        await first.ensure_started()
        assert await first.page.evaluate("localStorage.getItem('account')") == "first"
    finally:
        await asyncio.gather(first.stop(), second.stop())


@pytest.mark.parametrize("export_gif", [False, True], ids=["webm", "webm-and-gif"])
async def test_recording_saves_browser_artifacts(tmp_path, export_gif):
    if export_gif:
        try:
            _ffmpeg_executable()
        except RecordingError:
            pytest.skip("Install FFmpeg or the recording extra to test GIF export.")
    (tmp_path / "chat.html").write_text(
        '<div id="page-chats">Demo reply</div><script>'
        "setInterval(() => document.body.style.background = "
        "Date.now() % 400 < 200 ? '#f2fffb' : '#dddfff', 100);</script>",
        encoding="utf-8",
    )
    config = FixtureConfig(profile_dir=tmp_path / "profile", idle_seconds=0.05)
    server = build_server(config)
    async with create_connected_server_and_client_session(server._mcp_server) as client:
        regular = payload(await client.call_tool("tg_status"))
        assert not regular["browser_open"]
        assert not config.recordings_dir.exists()

        started = payload(await client.call_tool("tg_record_start", {
            "name": "start-flow", "export_gif": export_gif,
        }))
        assert started["status"] == "recording", started
        await asyncio.sleep(0.7)
        status = payload(await client.call_tool("tg_status"))
        assert status["browser_open"] and status["recording"]

        finished = payload(await client.call_tool("tg_record_stop"))
        assert finished["status"] == "saved", finished
        video = Path(finished["video_path"])
        assert video.read_bytes().startswith(b"\x1aE\xdf\xa3")
        assert video.parent.name == started["recording_id"]
        if export_gif:
            assert Path(finished["gif_path"]).read_bytes().startswith(b"GIF")
        else:
            assert "gif_path" not in finished
