from __future__ import annotations

import asyncio
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp

from .errors import RecordingError
from .session import BrowserSession


RECORDING_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
RECORDING_FILES = {"demo.webm", "demo.gif"}


def artifact_path(root: Path, run: str, filename: str) -> Path | None:
    if filename not in RECORDING_FILES or not re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}-[a-z0-9_]{8}", run
    ):
        return None
    directory = root.resolve()
    candidate = (directory / run / filename).resolve()
    if candidate.parent == directory / run and candidate.is_file():
        return candidate
    return None


def _ffmpeg_executable() -> str:
    executable = shutil.which("ffmpeg")
    if executable:
        return executable
    try:
        from imageio_ffmpeg import get_ffmpeg_exe

        return get_ffmpeg_exe()
    except (ImportError, RuntimeError) as error:
        raise RecordingError(
            "FFmpeg is required to export a GIF.",
            hint="Install the recording extra or put ffmpeg on PATH.",
        ) from error


async def _export_gif(executable: str, video: Path, gif: Path) -> None:
    with TemporaryDirectory(dir=gif.parent) as workspace:
        temporary_gif = Path(workspace) / gif.name
        process = await asyncio.create_subprocess_exec(
            executable, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(video),
            "-filter_complex_threads", "1", "-filter_complex",
            "fps=8,scale=720:-2:flags=lanczos,split[a][b];"
            "[a]palettegen[p];[b][p]paletteuse=diff_mode=rectangle",
            "-loop", "0", str(temporary_gif),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await process.communicate()
        except asyncio.CancelledError:
            if process.returncode is None:
                process.kill()
            await process.wait()
            raise
        if process.returncode:
            detail = stderr.decode(errors="replace").strip()
            raise RecordingError(f"FFmpeg could not export the GIF: {detail[-1500:]}")
        temporary_gif.replace(gif)


class DemoRecording:
    def __init__(self, browser: BrowserSession, directory: Path):
        self.browser = browser
        self.directory = directory
        self.run_dir: Path | None = None
        self.raw_dir: TemporaryDirectory | None = None
        self.raw_video: Path | None = None
        self.gif_encoder: str | None = None

    @property
    def active(self) -> bool:
        return self.run_dir is not None

    async def start(self, name: str, export_gif: bool) -> dict:
        if self.active:
            raise RecordingError("A recording is already in progress.")
        if not RECORDING_NAME.fullmatch(name):
            raise RecordingError("Use 1–64 letters, digits, hyphens or underscores for the name.")
        encoder = _ffmpeg_executable() if export_gif else None
        await self.browser.ensure_logged_in()
        self.directory.mkdir(parents=True, exist_ok=True)
        run_dir = Path(mkdtemp(prefix=f"{name}-", dir=self.directory.resolve()))
        try:
            self.raw_dir = TemporaryDirectory(dir=run_dir)
            await self.browser.start(record_video_dir=Path(self.raw_dir.name))
            await self.browser.ensure_logged_in()
            video = self.browser.page.video
            if video is None:
                raise RecordingError("The browser did not create a video.")
            self.raw_video = await video.path()
        except (Exception, asyncio.CancelledError):
            try:
                await self.browser.stop()
            finally:
                self._reset()
                run_dir.rmdir()
            raise
        self.run_dir = run_dir
        self.gif_encoder = encoder
        return {"status": "recording", "recording_id": run_dir.name, "export_gif": export_gif}

    async def stop(self) -> dict:
        if self.run_dir is None or self.raw_video is None:
            raise RecordingError("No recording is in progress.")
        run_dir = self.run_dir
        video = run_dir / "demo.webm"
        encoder = self.gif_encoder
        try:
            await self.browser.stop()
            self.raw_video.replace(video)
        finally:
            self._reset()
        payload = {"status": "saved", "recording_id": run_dir.name, "video_path": str(video)}
        if encoder:
            gif = run_dir / "demo.gif"
            try:
                await _export_gif(encoder, video, gif)
            except (OSError, RecordingError) as error:
                raise RecordingError(str(error), recording_id=run_dir.name,
                                     video_path=str(video)) from error
            payload["gif_path"] = str(gif)
        return payload

    async def shutdown(self) -> None:
        try:
            if self.active:
                # Finish the WebM on shutdown. The GIF is generated by the explicit
                # stop tool, which reports any conversion errors to its caller.
                self.gif_encoder = None
                await self.stop()
            else:
                await self.browser.stop()
        finally:
            self._reset()

    def _reset(self) -> None:
        raw_dir = self.raw_dir
        self.run_dir = None
        self.raw_dir = None
        self.raw_video = None
        self.gif_encoder = None
        if raw_dir is not None:
            raw_dir.cleanup()
