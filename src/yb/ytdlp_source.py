"""Download YouTube audio with yt-dlp (the primary download backend).

pytubefix (``authClients.py``) is kept as a last-resort fallback, but YouTube
now protects most streams with SABR + PO tokens, which pytubefix can no longer
satisfy for every client. yt-dlp tracks those changes much faster.

Two things yt-dlp needs to work against YouTube today, both provided by
``requirements.txt``:

- the ``yt-dlp-ejs`` package (the JavaScript that solves YouTube's player
  challenges), and
- a JavaScript runtime to run it. The Node.js binary that already ships with
  the pinned ``nodejs-wheel-binaries`` package (the same one pytubefix uses)
  is used when available, otherwise a ``node`` found on ``PATH``.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from src.logging_utils import get_file_logger

logger = get_file_logger(__name__, "ytdlp.log")


class VideoUnavailableError(Exception):
    """The video itself cannot be downloaded (private, removed, live...).

    Retrying with another client/backend cannot help, so the caller should
    stop instead of trying the fallback and tell the user why.
    """


# Substrings (lower-case) of yt-dlp error messages that mean "this VIDEO can't
# be fetched", as opposed to "YouTube refused THIS client/request".
_UNAVAILABLE_MARKERS = (
    "private video",
    "video unavailable",
    "this video is unavailable",
    "this video is not available",
    "has been removed",
    "no longer available",
    "members-only",
    "members only",
    "join this channel",
    "not available in your country",
    "blocked it in your country",
    "who has blocked it",
    "copyright",
    "terminated",
    "confirm your age",
    "age-restricted",
    "inappropriate",
    "live event",
    "premieres in",
)


def is_unavailable_message(message: str) -> bool:
    message = message.lower()
    return any(marker in message for marker in _UNAVAILABLE_MARKERS)


@dataclass
class YtDlpResult:
    """What a successful yt-dlp download produced."""

    path: Path
    title: str
    artist: str
    duration: int
    thumbnail_url: str | None


class _YtdlpLogger:
    """Route yt-dlp's console output into our own log file."""

    def debug(self, message: str) -> None:
        # yt-dlp sends normal progress/info lines through debug() too.
        logger.debug("%s", message)

    def info(self, message: str) -> None:
        logger.info("%s", message)

    def warning(self, message: str) -> None:
        logger.warning("%s", message)

    def error(self, message: str) -> None:
        logger.error("%s", message)


def node_executable() -> str | None:
    """Path of the Node.js binary yt-dlp should use (``None`` = let it decide)."""
    try:
        import nodejs_wheel.executable as nodejs_wheel

        root = Path(nodejs_wheel.ROOT_DIR)
        candidate = root / "node.exe" if os.name == "nt" else root / "bin" / "node"

        if candidate.is_file():
            return str(candidate)
    except Exception as error:  # the wheel is optional here
        logger.debug("nodejs_wheel not usable: %s", error)

    return shutil.which("node")


class YtDlpSource:
    """Fetch the best audio stream of one video, plus its metadata."""

    # Prefer the highest-bitrate audio; yt-dlp falls back to a combined
    # audio+video format only if a video has no audio-only one.
    FORMAT = "bestaudio/best"

    def __init__(
        self,
        url: str,
        video_id: str,
        temp_dir: Path,
        on_progress: Callable[[float], None] | None = None,
        cookies_file: str | None = None,
    ) -> None:
        self.url = url
        self.video_id = video_id
        self.temp_dir = Path(temp_dir)
        self.on_progress = on_progress
        self.cookies_file = cookies_file
        self._last_reported = -1

    # -------------------------------------------------------------------------
    # Options
    # -------------------------------------------------------------------------

    def _on_hook(self, data: dict) -> None:
        """yt-dlp progress hook: forward whole-percent steps."""
        if self.on_progress is None or data.get("status") != "downloading":
            return

        total = data.get("total_bytes") or data.get("total_bytes_estimate")
        done = data.get("downloaded_bytes")

        if not total or done is None:
            return

        percentage = max(0.0, min(100.0, done / total * 100))

        if int(percentage) == self._last_reported:
            return

        self._last_reported = int(percentage)

        try:
            self.on_progress(percentage)
        except Exception as error:  # never let the UI break a download
            logger.debug("Progress callback failed: %s", error)

    def build_options(self, rejected: dict) -> dict:
        """The ``YoutubeDL`` params for one download."""

        def reject_live(info: dict, *, incomplete: bool = False):
            # A live stream never ends: downloading it would hang the worker
            # until the job timeout. Returning a string makes yt-dlp skip it.
            status = info.get("live_status")

            if info.get("is_live") or status in ("is_live", "is_upcoming"):
                rejected["live"] = True
                return "live streams and premieres cannot be downloaded"

            return None

        options: dict = {
            "format": self.FORMAT,
            "outtmpl": str(self.temp_dir / f"{self.video_id}.%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "noprogress": True,
            "logger": _YtdlpLogger(),
            "progress_hooks": [self._on_hook],
            "match_filter": reject_live,
            "overwrites": True,
            "retries": 3,
            "fragment_retries": 3,
            "extractor_retries": 2,
            "socket_timeout": 30,
        }

        node = node_executable()

        if node:
            options["js_runtimes"] = {"node": {"path": node}}

        if self.cookies_file:
            options["cookiefile"] = self.cookies_file

        return options

    # -------------------------------------------------------------------------
    # Download
    # -------------------------------------------------------------------------

    @staticmethod
    def _best_thumbnail(info: dict) -> str | None:
        """A JPEG thumbnail URL (cv2/Telegram handle JPEG best)."""
        candidates = [
            t for t in (info.get("thumbnails") or [])
            if isinstance(t, dict)
            and str(t.get("url", "")).split("?", 1)[0].lower().endswith(".jpg")
        ]

        if candidates:
            best = max(
                candidates,
                key=lambda t: (t.get("preference") or 0, t.get("height") or 0),
            )
            return best["url"]

        return info.get("thumbnail")

    def _find_downloaded_file(self, info: dict) -> Path | None:
        for item in info.get("requested_downloads") or []:
            candidate = Path(item.get("filepath") or "")

            if candidate.is_file():
                return candidate

        # Fallback: whatever audio file yt-dlp left for this video.
        leftovers = [
            p for p in self.temp_dir.glob(f"{self.video_id}.*")
            if p.is_file() and p.suffix.lower() not in (".part", ".ytdl", ".temp")
        ]

        return max(leftovers, key=lambda p: p.stat().st_mtime) if leftovers else None

    def fetch(self) -> YtDlpResult:
        """Download the audio into ``temp_dir`` (blocking)."""
        import yt_dlp
        from yt_dlp.utils import DownloadError

        self.temp_dir.mkdir(parents=True, exist_ok=True)
        self._last_reported = -1

        rejected: dict = {}

        try:
            with yt_dlp.YoutubeDL(self.build_options(rejected)) as ydl:
                info = ydl.extract_info(self.url, download=True)
        except DownloadError as error:
            message = str(error)

            if is_unavailable_message(message):
                raise VideoUnavailableError(message) from error

            raise

        if rejected.get("live"):
            raise VideoUnavailableError("This is a live stream or an upcoming premiere.")

        if not info:
            raise RuntimeError("yt-dlp returned no information for this video.")

        path = self._find_downloaded_file(info)

        if path is None:
            raise FileNotFoundError("yt-dlp finished but no audio file was found.")

        logger.info(
            "yt-dlp downloaded %s (format %s, %s)",
            path.name, info.get("format_id"), info.get("acodec"),
        )

        return YtDlpResult(
            path=path,
            title=str(info.get("title") or ""),
            artist=str(
                info.get("artist")
                or info.get("channel")
                or info.get("uploader")
                or ""
            ),
            duration=int(info.get("duration") or 0),
            thumbnail_url=self._best_thumbnail(info),
        )
