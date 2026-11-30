from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager, suppress
from functools import wraps
from pathlib import Path
from typing import Awaitable, Callable

from anyio import CancelScope
from mcp.server.fastmcp import FastMCP, Image
from mcp.server.transport_security import TransportSecuritySettings

from .config import Config
from .errors import AdapterError, RecordingError
from .miniapp import MiniAppOps
from .recording import DemoRecording
from .session import BrowserSession
from .telegram import TelegramOps


def create_server(cfg: Config, *, http_security: TransportSecuritySettings | None = None,
                  upload_dir: Path | None = None) -> tuple[FastMCP, Callable[[], Awaitable[None]]]:
    browser = BrowserSession(cfg)
    telegram = TelegramOps(browser)
    miniapp = MiniAppOps(browser, telegram)
    recording = DemoRecording(browser, cfg.recordings_dir)
    tool_lock = asyncio.Lock()
    idle_task: asyncio.Task | None = None
    login_pending = False

    async def close_when_idle(delay: float) -> None:
        nonlocal idle_task, login_pending
        await asyncio.sleep(delay)
        async with tool_lock:
            idle_task = None
            login_pending = False
            try:
                await browser.stop()
            except Exception:
                logging.getLogger(__name__).exception("Could not close the idle browser")

    async def shutdown() -> None:
        nonlocal idle_task, login_pending
        with CancelScope(shield=True):
            async with tool_lock:
                if idle_task is not None:
                    idle_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await idle_task
                    idle_task = None
                login_pending = False
                await recording.shutdown()

    @asynccontextmanager
    async def lifespan(_server):
        try:
            yield
        finally:
            await shutdown()

    mcp = FastMCP(
        "telegram-user",
        lifespan=lifespan if http_security is None else None,
        transport_security=http_security,
        stateless_http=True,
        json_response=True,
    )

    def tool(fn):
        @wraps(fn)
        async def invoke(*args, **kwargs):
            nonlocal idle_task
            async with tool_lock:
                if idle_task is not None:
                    idle_task.cancel()
                    idle_task = None
                try:
                    return await fn(*args, **kwargs)
                finally:
                    if cfg.idle_seconds > 0 and browser.is_open and not recording.active:
                        delay = max(cfg.idle_seconds, 300) if login_pending else cfg.idle_seconds
                        idle_task = asyncio.create_task(close_when_idle(delay))

        return mcp.tool()(invoke)

    def _json(data) -> str:
        return json.dumps(data, ensure_ascii=False)

    async def _run(coro) -> str:
        """Every tool returns JSON — never a raw traceback across MCP."""
        try:
            return _json(await coro)
        except AdapterError as e:
            return _json(e.to_payload())
        except Exception as e:
            return _json({"error": "internal",
                          "message": f"{type(e).__name__}: {e}",
                          "hint": "Unexpected UI state; use tg_screenshot to inspect."})

    @tool
    async def tg_status() -> str:
        """Report adapter mode, login state and profile location."""
        has_profile = (cfg.profile_dir / "Default").exists()
        logged_in = False
        if has_profile:
            try:
                logged_in = await browser.is_logged_in()
            except AdapterError as e:
                return _json(e.to_payload())
        return _json({"mode": cfg.mode, "logged_in": logged_in,
                      "profile_dir": str(cfg.profile_dir), "browser_open": browser.is_open,
                      "recording": recording.active, "idle_seconds": cfg.idle_seconds})

    @tool
    async def tg_login(timeout_s: int = 300) -> str:
        """Open a visible browser window for one-time Telegram login (QR or phone).
        The session persists in the profile afterwards."""
        return await _run(browser.login_interactive(timeout_s))

    @tool
    async def tg_login_phone(phone: str) -> str:
        """Headless login step 1: submit the phone number. The code arrives on
        the account's other logged-in devices (or SMS); pass it to tg_login_code."""
        nonlocal login_pending
        result = await _run(browser.login_phone_start(phone))
        login_pending = json.loads(result).get("status") == "code_sent"
        return result

    @tool
    async def tg_login_code(code: str) -> str:
        """Headless login step 2: submit the confirmation code. May return
        password_needed for 2FA accounts (then call tg_login_password)."""
        nonlocal login_pending
        result = await _run(browser.login_submit_code(code))
        if json.loads(result).get("status") == "logged_in":
            login_pending = False
        return result

    @tool
    async def tg_login_password(password: str) -> str:
        """Headless login step 3: submit the two-factor password (2FA only)."""
        nonlocal login_pending
        result = await _run(browser.login_submit_password(password))
        if json.loads(result).get("status") == "logged_in":
            login_pending = False
        return result

    @tool
    async def tg_open_chat(query: str) -> str:
        """Open a chat by @username or t.me link. Returns the last messages."""
        return await _run(telegram.open_chat(query))

    @tool
    async def tg_send_message(text: str, reply_to: int = 0) -> str:
        """Send a text message or /command to the currently open chat.
        reply_to: message id to reply to (0 = plain message)."""
        return await _run(telegram.send_message(text, reply_to or None))

    @tool
    async def tg_forward_message(message_id: int, to_chat: str = "") -> str:
        """Forward a message by id via the forward picker. Empty to_chat
        forwards to the current chat (typical bot-test loop)."""
        return await _run(telegram.forward_message(message_id, to_chat or None))

    def check_upload(path: str) -> str:
        if upload_dir is None:
            return path
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = upload_dir / candidate
        candidate = candidate.resolve()
        if not candidate.is_relative_to(upload_dir) or not candidate.is_file():
            raise AdapterError("Use a file in the server's upload directory.")
        return str(candidate)

    @tool
    async def tg_send_file(path: str, caption: str = "", kind: str = "auto") -> str:
        """Attach and send a file to the open chat.
        kind: auto (by extension) | photo | document."""
        try:
            return await _run(telegram.send_file(check_upload(path), caption or None, kind))
        except AdapterError as error:
            return _json(error.to_payload())

    @tool
    async def tg_send_voice(path: str, duration_s: float = 0) -> str:
        """Record and send a voice message using a fake microphone fed from a
        WAV file (PCM). Relaunches the browser on first use per file."""
        try:
            return await _run(telegram.send_voice(check_upload(path), duration_s or None))
        except AdapterError as error:
            return _json(error.to_payload())

    @tool
    async def tg_read_messages(limit: int = 20) -> str:
        """Read the last messages of the open chat as structured JSON
        (id, direction, text, time, button grid, media kind)."""
        return await _run(telegram.read_messages(limit))

    @tool
    async def tg_wait_for_message(timeout_s: float = 30, after_id: int = 0) -> str:
        """Block until the bot sends something new (the core test primitive).
        Returns the new incoming messages."""
        return await _run(telegram.wait_for_message(timeout_s, after_id or None))

    @tool
    async def tg_click_button(text: str = "", row: int = -1, col: int = -1,
                              message_id: int = 0) -> str:
        """Click an inline-keyboard button by text substring, or by 0-based row/col.
        Targets message_id or the last message that has buttons."""
        return await _run(telegram.click_button(
            text or None, row if row >= 0 else None,
            col if col >= 0 else None, message_id or None))

    @tool
    async def tg_click_reply_button(text: str) -> str:
        """Click a reply-keyboard button (the keyboard shown near the input)."""
        return await _run(telegram.click_reply_button(text))

    @tool
    async def tg_clear_chat() -> str:
        """Clear the open chat's history (test isolation between scenarios)."""
        return await _run(telegram.clear_chat())

    @tool
    async def tg_close_browser() -> str:
        """Release Chromium now. The next chat operation reopens the saved profile."""
        nonlocal login_pending
        if recording.active:
            return _json(RecordingError("Finish the active recording with tg_record_stop.").to_payload())
        login_pending = False
        try:
            await browser.stop()
            return _json({"status": "closed"})
        except Exception as error:
            return _json(AdapterError(f"Could not close the browser: {error}").to_payload())

    @tool
    async def tg_record_start(name: str = "demo", export_gif: bool = True) -> str:
        """Start recording the official Telegram Web UI before the demo steps."""
        return await _run(recording.start(name, export_gif))

    @tool
    async def tg_record_stop() -> str:
        """Finish the demo and return paths to the WebM and, by default, GIF."""
        result = json.loads(await _run(recording.stop()))
        if http_security is not None and "recording_id" in result:
            base = f"/artifacts/{result['recording_id']}"
            if "video_path" in result:
                result["video_url"] = f"{base}/demo.webm"
            if "gif_path" in result:
                result["gif_url"] = f"{base}/demo.gif"
        return _json(result)

    @tool
    async def tg_screenshot(scope: str = "chat", message_id: int = 0):
        """Screenshot the chat, a single message (scope='message' + message_id),
        or the whole window (scope='window')."""
        try:
            png = await telegram.screenshot(scope, message_id or None)
            return Image(data=png, format="png")
        except AdapterError as e:
            return _json(e.to_payload())
        except Exception as e:
            return _json({"error": "internal", "message": f"{type(e).__name__}: {e}",
                          "hint": "Unexpected UI state."})

    @tool
    async def tg_miniapp_open(button_text: str = "") -> str:
        """Open a Mini App via a web-app button on the last message (or by text)."""
        return await _run(miniapp.open(button_text or None))

    @tool
    async def tg_miniapp_snapshot(max_elements: int = 150) -> str:
        """List interactive elements inside the open Mini App as [ref] lines
        usable with tg_miniapp_click / tg_miniapp_type."""
        try:
            return await miniapp.snapshot(max_elements)
        except AdapterError as e:
            return _json(e.to_payload())
        except Exception as e:
            return _json({"error": "internal", "message": f"{type(e).__name__}: {e}",
                          "hint": "Unexpected UI state."})

    @tool
    async def tg_miniapp_click(ref: str) -> str:
        """Click an element inside the Mini App by its snapshot ref (e.g. 'e3')."""
        return await _run(miniapp.click(ref))

    @tool
    async def tg_miniapp_type(ref: str, text: str) -> str:
        """Type text into a Mini App input by its snapshot ref."""
        return await _run(miniapp.type(ref, text))

    @tool
    async def tg_miniapp_screenshot():
        """Screenshot the open Mini App."""
        try:
            return Image(data=await miniapp.screenshot(), format="png")
        except AdapterError as e:
            return _json(e.to_payload())
        except Exception as e:
            return _json({"error": "internal", "message": f"{type(e).__name__}: {e}",
                          "hint": "Unexpected UI state."})

    @tool
    async def tg_miniapp_close() -> str:
        """Close the open Mini App popup."""
        return await _run(miniapp.close())

    return mcp, shutdown


def build_server(config: Config | None = None) -> FastMCP:
    server, _ = create_server(config or Config.from_env())
    return server


mcp = build_server()
