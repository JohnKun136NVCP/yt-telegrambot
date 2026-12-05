"""Download YouTube audio, convert it and tag it."""

import re
import subprocess
import urllib.error
from pathlib import Path
from typing import Callable

from mutagen import File as MutagenFile

from src.logging_utils import get_file_logger
from src.security import is_allowed_thumbnail_url
from src.yb.meta import songsData, tagsong
from src.yb.ytdlp_source import VideoUnavailableError, YtDlpSource

logger = get_file_logger(__name__, "songs.log")

# Audio quality levels, from the subscription tier of the requester:
#   high   -> FLAC (lossless container; falls back to MP3 only if too big)
#   medium -> MP3 "regular" quality (up to 192 kbps)
#   low    -> lighter MP3 that still sounds fine (up to 128 kbps)
QUALITY_HIGH = "high"
QUALITY_MEDIUM = "medium"
QUALITY_LOW = "low"
QUALITIES = (QUALITY_HIGH, QUALITY_MEDIUM, QUALITY_LOW)


class AudioTooLargeError(Exception):
    """The audio cannot fit under this request's configured size limit."""


__all__ = [
    "AudioTooLargeError",
    "DownloadYB",
    "QUALITIES",
    "QUALITY_HIGH",
    "QUALITY_LOW",
    "QUALITY_MEDIUM",
    "VideoUnavailableError",
]


class DownloadYB:
    """Download YouTube audio and process its metadata.

    Final files are stored as ``<output_dir>/<video_id>.<ext>``. Using the
    video ID as file name makes lookups exact (the old title-based names could
    never be found again) and avoids collisions between different videos with
    the same title.
    """

    YOUTUBE_ID_RE = re.compile(
        r"(?:v=|youtu\.be/|/shorts/|/live/|/embed/)([A-Za-z0-9_-]{11})"
    )
    INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*]')
    SPACES_RE = re.compile(r"\s+")
    TOPIC_RE = re.compile(r"^(.*) - Topic$")

    # ASCII control characters (incl. newline/tab -- a stray one in a video
    # title breaks a single-line filename) plus the Unicode invisible
    # characters YouTube titles sometimes carry (zero-width space/joiner,
    # variation selectors used to force emoji rendering, BOM). None of these
    # show up as visibly "wrong" but can still break a filename or an upload.
    CONTROL_CHARS_RE = re.compile(
        r"[\x00-\x1f\x7f​-‏︎️﻿]"
    )

    # Common YouTube title clutter that describes the VIDEO, not the song,
    # stripped only when it is the entire contents of one bracket/paren
    # group so something like "(Taylor's Version)" or "(Remix)" -- which
    # really does distinguish one track from another -- is never touched.
    JUNK_TAG_RE = re.compile(
        r"""[\(\[]\s*(?:
            official\s*(?:music\s*)?video
            |official\s*(?:music\s*)?audio
            |official\s*lyrics?\s*video
            |lyrics?\s*video
            |lyrics?
            |audio
            |visualizer
            |m\s*/\s*v
            |hd|hq|4k|8k
        )\s*[\)\]]""",
        re.IGNORECASE | re.VERBOSE,
    )

    # Default size cap, used when the caller doesn't ask for a different one.
    # Telegram's cloud Bot API caps uploads at 50 MB for every bot, free or
    # premium user alike; src/bot.py passes a larger value here for
    # unlimited-tier users ONLY when a local Bot API server is configured
    # (see src/config.py's ``effective_premium_max_mb``), since that is the
    # only way a bot can physically deliver more than 50 MB.
    MAX_SIZE_MB = 49.9

    # Quality used when the caller doesn't ask for one (see QUALITIES above).
    DEFAULT_QUALITY = QUALITY_HIGH

    # NOTE on FLAC ("high"): YouTube's own audio is itself lossy (m4a/opus),
    # so re-encoding it to FLAC does not recover any quality -- the result
    # sounds identical to the original, just in a lossless *container* and
    # several times larger. It is the top tier on purpose (consistent
    # format, some players/taggers handle FLAC better than M4A).

    # Valid MP3 bitrates (kbps), best quality first. When the audio is too big,
    # the highest one that is predicted to fit under the limit is used. The
    # ladder is intentionally cut off at MIN_BITRATE_KBPS rather than going
    # all the way down to something like 16 kbps: a song that still doesn't
    # fit at the floor is rejected with a clear error instead of being
    # delivered at a quality bad enough to not be worth listening to.
    #
    # 80/64 were added as a last resort for very long audio (multi-hour
    # compilations) that doesn't fit even at 96 kbps under the standard-tier
    # size cap -- better to deliver something listenable than to fail
    # outright. Paired with LOW_BITRATE_KBPS below, 64 kbps switches to mono.
    MP3_BITRATE_LADDER = (320, 256, 192, 160, 128, 96, 80, 64)

    # Where each quality starts on the ladder. "high" uses the whole ladder
    # (only reached when the FLAC doesn't fit); "medium" tops out at a
    # regular 192 kbps and "low" at 128 kbps, which still sounds good for
    # music but is roughly 30% lighter. Every level falls down the ladder
    # when the file would not fit under the size cap.
    QUALITY_MAX_KBPS = {
        QUALITY_HIGH: 320,
        QUALITY_MEDIUM: 192,
        QUALITY_LOW: 128,
    }

    # Encoders overshoot the target a bit (headers, tags, cover art).
    SIZE_SAFETY = 0.97

    # The lowest bitrate this bot will ever encode to. Kept in sync with
    # MP3_BITRATE_LADDER's last entry; see the comment above.
    MIN_BITRATE_KBPS = 64

    # At or below this bitrate the audio is encoded as mono at 22.05 kHz,
    # which sounds much better than stereo 44.1 kHz at such low bitrates.
    LOW_BITRATE_KBPS = 64

    def __init__(
        self,
        url: str,
        output_dir: str | Path = "Songs",
        temp_dir: str | Path = "tmp_downloads",
        thumb_dir: str | Path = "thumbimg",
        max_size_mb: float | None = None,
        quality: str | None = None,
        cookies_file: str | None = None,
    ):
        self.url = url
        self.output_dir = Path(output_dir)
        self.temp_dir = Path(temp_dir)
        self.thumb_dir = Path(thumb_dir)

        self.max_size_mb = self.MAX_SIZE_MB
        self.quality = self.DEFAULT_QUALITY
        self.set_size_limit(
            max_size_mb if max_size_mb else self.MAX_SIZE_MB,
            quality=quality,
        )

        # Optional Netscape cookies file for yt-dlp (age-restricted videos,
        # or YouTube's "confirm you're not a bot" check on some networks).
        self.cookies_file = cookies_file

        # Receives the download percentage (0-100). It is called from the
        # worker thread that runs ``download()``.
        self.progress_callback: Callable[[float], None] | None = None
        self._last_reported = -1

        self.video_id: str | None = None
        self.completeUrl: str | None = None

        # pytubefix state (only used if yt-dlp fails and the fallback runs).
        self.yt = None
        self.client: str | None = None
        self.audio_stream = None

        # Which backend produced the download ("yt-dlp" or "pytubefix").
        self.backend: str | None = None

        # Video length in seconds as reported by the source (0 = unknown).
        self.source_duration = 0

        self.songs_data = songsData()

        # Set when the audio was re-encoded as MP3 (the bitrate used).
        self.mp3_bitrate_kbps: int | None = None

    @property
    def quality_note(self) -> str | None:
        """Human readable note about the delivered quality (else ``None``)."""
        if self.mp3_bitrate_kbps is None:
            return None

        top = min(self.QUALITY_MAX_KBPS[self.quality], self.MP3_BITRATE_LADDER[0])

        if self.mp3_bitrate_kbps >= top:
            # The planned quality for this tier, nothing was sacrificed.
            return f"🎧 MP3 {self.mp3_bitrate_kbps} kbps"

        return (
            f"🔉 Converted to MP3 {self.mp3_bitrate_kbps} kbps "
            f"to fit the {self.max_size_mb:.0f} MB limit for this request"
        )

    # =========================================================================
    # Size tier
    # =========================================================================

    def set_size_limit(self, max_size_mb: float, quality: str | None = None) -> None:
        """(Re)configure the upload-size cap and the audio quality.

        Exists so a caller can validate the URL first (cheap, no tier lookup
        needed) and only look up the requesting user's tier afterwards,
        without constructing a second ``DownloadYB``.
        """
        self.max_size_mb = float(max_size_mb)

        if quality is None:
            quality = self.DEFAULT_QUALITY

        if quality not in QUALITIES:
            raise ValueError(
                f"Unknown quality {quality!r}; expected one of {', '.join(QUALITIES)}."
            )

        self.quality = quality

    # =========================================================================
    # URL
    # =========================================================================

    def regexUrl(self) -> str:
        match = self.YOUTUBE_ID_RE.search(self.url)

        if not match:
            raise ValueError(f"Invalid YouTube URL: {self.url}")

        self.video_id = match.group(1)
        return self.video_id

    def generateYbUrl(self) -> str:
        if not self.video_id:
            self.regexUrl()

        self.completeUrl = f"https://www.youtube.com/watch?v={self.video_id}"
        return self.completeUrl

    # =========================================================================
    # Download progress
    # =========================================================================

    def _emit_progress(self, percentage: float) -> None:
        """Forward a download percentage (0-100) to the caller's callback."""
        if self.progress_callback is None:
            return

        try:
            self.progress_callback(percentage)
        except Exception as error:
            logger.debug("Progress callback failed: %s", error)

    def _on_progress(self, stream, chunk, bytes_remaining) -> None:
        """pytubefix callback: forward the percentage when it changes."""
        total = stream.filesize

        if not total or self.progress_callback is None:
            return

        percentage = (total - bytes_remaining) / total * 100
        percentage = max(0.0, min(100.0, percentage))

        # pytubefix calls this for every chunk; only report whole-percent steps.
        if int(percentage) == self._last_reported:
            return

        self._last_reported = int(percentage)
        self._emit_progress(percentage)

    # =========================================================================
    # YouTube client (pytubefix -- fallback backend only)
    # =========================================================================

    def initialize_youtube(self) -> None:
        # Imported here, not at module level: pytubefix is only the last
        # resort now, and a problem importing it must not stop the bot (or
        # yt-dlp downloads) from starting.
        from src.yb.authClients import AuthClient

        if not self.completeUrl:
            self.generateYbUrl()

        logger.info("Searching for compatible client...")

        # BUG FIX: the progress callback used to be defined but never
        # registered, so no progress was ever reported. It has to be passed to
        # YouTube(...) through AuthClient.
        # Keep the generator: if this client's stream answers 403 when the
        # audio is actually downloaded, download_with_fallback() moves on to
        # the next client instead of failing the whole request.
        self._clients = AuthClient(
            self.completeUrl,
            on_progress=self._on_progress,
        ).iter_clients()
        result = next(self._clients, None)

        if not result:
            raise RuntimeError("No compatible YouTube client found.")

        self.yt, self.audio_stream, self.client = result

        logger.info(
            "Using client %s, stream %s (%s)",
            self.client,
            self.audio_stream,
            self.audio_stream.abr,
        )

    # =========================================================================
    # Metadata
    # =========================================================================

    @classmethod
    def clean_filename(cls, filename: str | None, max_bytes: int = 150) -> str:
        """Make ``filename`` safe (and short enough) to use as a file name.

        Three things a raw YouTube "Artist - Title" string can do that break
        an actual on-disk file name, each handled here:
          - Characters no filesystem/Telegram client accepts (``<>:"/\\|?*``,
            control characters, a few invisible Unicode ones) are stripped.
          - Common clutter that describes the VIDEO rather than the song
            (``(Official Video)``, ``[Lyrics]``, ``(HD)``...) is removed so
            the result reads like the actual song name.
          - The result is capped at ``max_bytes`` UTF-8 BYTES, not
            characters: a title heavy with emoji/CJK/accented characters can
            be well under 100 *characters* and still blow past a
            filesystem's ~255-byte filename limit once encoded, which used
            to make the upload fail outright for exactly those titles
            instead of merely truncating the display name.
        """
        if not filename:
            return "Unknown"

        filename = cls.JUNK_TAG_RE.sub("", filename)
        filename = cls.CONTROL_CHARS_RE.sub("", filename)
        filename = cls.INVALID_FILENAME_RE.sub("", filename)
        filename = cls.SPACES_RE.sub(" ", filename).strip()

        encoded = filename.encode("utf-8")[:max_bytes]

        # Don't leave a truncated multi-byte UTF-8 sequence dangling.
        while encoded and (encoded[-1] & 0xC0) == 0x80:
            encoded = encoded[:-1]

        return encoded.decode("utf-8", errors="ignore").strip() or "Unknown"

    def clean_artist(self, artist: str) -> str:
        """Remove the ' - Topic' suffix of auto-generated YouTube channels."""
        return self.TOPIC_RE.sub(r"\1", artist)

    def set_metadata(
        self, title: str | None, artist: str | None, thumbnail_url: str | None
    ) -> None:
        """Store the song's tags (from whichever backend found them)."""
        # Tags may contain any character; only file names need sanitizing.
        title = self.SPACES_RE.sub(" ", title or "").strip() or "Unknown"
        artist = self.clean_artist(
            self.SPACES_RE.sub(" ", artist or "").strip()
        ) or "Unknown"

        self.songs_data.updateTitle(title)
        self.songs_data.updateArtist(artist)
        self.songs_data.updateThumbalImg(thumbnail_url)

        logger.info(
            "Title: %s | Artist: %s | Thumbnail: %s",
            title,
            artist,
            self.songs_data.thumbalImg,
        )

    def save_youtube_metadata(self) -> None:
        """Read the tags from the pytubefix object (fallback backend)."""
        if self.yt is None:
            raise RuntimeError("YouTube has not been initialized.")

        self.set_metadata(
            self.yt.title,
            self.yt.author,
            getattr(self.yt, "thumbnail_url", None),
        )
        self.source_duration = int(getattr(self.yt, "length", 0) or 0)

    # =========================================================================
    # Download
    # =========================================================================

    def download_audio(self) -> Path:
        """Download the selected stream into the temporary directory."""
        if self.audio_stream is None:
            raise RuntimeError("Audio stream has not been selected.")

        self.temp_dir.mkdir(parents=True, exist_ok=True)
        self._last_reported = -1

        extension = (
            "m4a" if self.audio_stream.subtype == "mp4" else self.audio_stream.subtype
        )

        downloaded = Path(
            self.audio_stream.download(
                output_path=str(self.temp_dir),
                filename=f"{self.video_id}.{extension}",
            )
        )

        if not downloaded.exists():
            raise FileNotFoundError(f"Downloaded file does not exist: {downloaded}")

        logger.info("Downloaded: %s", downloaded)
        return downloaded

    @staticmethod
    def _is_retryable(error: Exception) -> bool:
        """Errors that depend on the client/stream URL, not on the video or the disk."""
        if isinstance(error, urllib.error.HTTPError):
            return error.code in (403, 404, 410, 429) or error.code >= 500
        if isinstance(error, (urllib.error.URLError, TimeoutError, ConnectionError)):
            return True
        # pytubefix raises its own errors for broken/expired stream URLs too.
        return type(error).__module__.startswith("pytubefix") and not any(
            word in type(error).__name__ for word in ("Unavailable", "Private", "AgeRestricted", "Members", "Live")
        )

    def download_with_fallback(self) -> Path:
        """``download_audio()``, trying the next compatible client on 403 & co."""
        tried: list[str] = []

        while True:
            try:
                return self.download_audio()
            except Exception as error:
                if not self._is_retryable(error):
                    raise

                tried.append(str(self.client))
                logger.warning(
                    "Client %s could not download the audio (%s: %s); trying the next client",
                    self.client, type(error).__name__, error,
                )
                # pytubefix skips files that already exist: a partial file
                # would be "downloaded" instantly and break ffmpeg later.
                self._cleanup_temp()

                nxt = next(getattr(self, "_clients", iter(())), None)
                if nxt is None:
                    raise RuntimeError(
                        f"YouTube refused the download with every client (tried: {', '.join(tried)})"
                    ) from error

                self.yt, self.audio_stream, self.client = nxt
                logger.info(
                    "Retrying with client %s, stream %s (%s)",
                    self.client, self.audio_stream, self.audio_stream.abr,
                )

    # =========================================================================
    # Backend selection: yt-dlp first, pytubefix as the last resort
    # =========================================================================

    def _fetch_with_ytdlp(self) -> Path:
        source = YtDlpSource(
            self.completeUrl,
            self.video_id,
            self.temp_dir,
            on_progress=self._emit_progress,
            cookies_file=self.cookies_file,
        )
        result = source.fetch()

        self.set_metadata(result.title, result.artist, result.thumbnail_url)
        self.source_duration = result.duration
        self.backend = "yt-dlp"

        logger.info("Downloaded with yt-dlp: %s", result.path)
        return result.path

    def _fetch_with_pytubefix(self) -> Path:
        self.initialize_youtube()
        self.save_youtube_metadata()
        path = self.download_with_fallback()
        self.backend = "pytubefix"
        return path

    def fetch_audio(self) -> Path:
        """Download the original audio of the video (blocking).

        yt-dlp is tried first. pytubefix only runs if yt-dlp fails for a
        reason that another backend could plausibly get around -- not when
        the video itself is unavailable (private, removed, live...).
        """
        try:
            return self._fetch_with_ytdlp()

        except VideoUnavailableError:
            raise

        except Exception as ytdlp_error:
            logger.warning(
                "yt-dlp could not download %s (%s: %s); falling back to pytubefix",
                self.video_id, type(ytdlp_error).__name__, ytdlp_error,
            )
            self._cleanup_temp()
            self._last_reported = -1

            try:
                return self._fetch_with_pytubefix()
            except Exception as fallback_error:
                raise RuntimeError(
                    "Could not download this video with any backend "
                    f"(yt-dlp: {type(ytdlp_error).__name__}: {ytdlp_error}; "
                    f"pytubefix: {type(fallback_error).__name__}: {fallback_error})"
                ) from fallback_error

    # =========================================================================
    # FFmpeg
    # =========================================================================

    # Hard ceiling on a single ffmpeg run. Protects a queue worker (and the
    # thread it runs in) from hanging forever on a corrupt download or a
    # runaway encode -- part of the "don't oversaturate resources" design,
    # same spirit as the queue's own job timeout.
    FFMPEG_TIMEOUT_SECONDS = 1800

    @classmethod
    def run_ffmpeg(cls, input_file: Path, output_file: Path, *args: str) -> None:
        command = [
            "ffmpeg", "-y", "-nostdin", "-loglevel", "error",
            "-i", str(input_file),
            "-vn",  # audio only
            *args,
            str(output_file),
        ]

        logger.debug("FFmpeg command: %s", " ".join(command))

        try:
            subprocess.run(
                command,
                check=True,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=cls.FFMPEG_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            logger.error(
                "FFmpeg timed out after %ss: %s", cls.FFMPEG_TIMEOUT_SECONDS, input_file
            )
            output_file.unlink(missing_ok=True)
            raise
        except subprocess.CalledProcessError as error:
            # The real reason used to be thrown away with DEVNULL.
            logger.error("FFmpeg failed: %s", (error.stderr or "").strip()[-500:])
            output_file.unlink(missing_ok=True)
            raise

        if not output_file.exists():
            raise FileNotFoundError(f"FFmpeg did not create: {output_file}")

    def convert_to_mp3(
        self,
        input_file: Path,
        output_file: Path,
        bitrate_kbps: int = 320,
    ) -> Path:
        if bitrate_kbps <= self.LOW_BITRATE_KBPS:
            audio_args = ("-ac", "1", "-ar", "22050")
        else:
            audio_args = ("-ar", "44100")

        self.run_ffmpeg(
            input_file, output_file,
            *audio_args,
            "-c:a", "libmp3lame",
            "-b:a", f"{bitrate_kbps}k",
        )
        return output_file

    @classmethod
    def mp3_ladder(cls, quality: str) -> tuple[int, ...]:
        """MP3 bitrates (best first) a given quality level may use."""
        top = cls.QUALITY_MAX_KBPS[quality]
        return tuple(b for b in cls.MP3_BITRATE_LADDER if b <= top)

    @classmethod
    def plan_mp3_bitrates(
        cls, quality: str, duration: int, max_size_mb: float
    ) -> list[int]:
        """Bitrates worth trying, best first, for audio of ``duration`` seconds.

        Size of a constant-bitrate file = bitrate * duration, so every bitrate
        that cannot fit is skipped without wasting an encode. If the duration
        is unknown, the whole ladder is tried in order.
        """
        ladder = cls.mp3_ladder(quality)

        if duration <= 0:
            return list(ladder)

        limit_bits = max_size_mb * 1024 * 1024 * 8 * cls.SIZE_SAFETY
        max_kbps = limit_bits / duration / 1000

        plan = [b for b in ladder if b <= max_kbps]

        if not plan:
            raise AudioTooLargeError(
                f"{duration // 60} minutes of audio cannot fit in "
                f"{max_size_mb:.0f} MB even at {ladder[-1]} kbps."
            )

        return plan

    def _plan_mp3_bitrates(self, duration: int) -> list[int]:
        return self.plan_mp3_bitrates(self.quality, duration, self.max_size_mb)

    def convert_to_flac(self, input_file: Path, output_file: Path) -> Path:
        self.run_ffmpeg(input_file, output_file, "-c:a", "flac")
        return output_file

    # =========================================================================
    # File processing
    # =========================================================================

    @staticmethod
    def size_mb(file_path: Path) -> float:
        return file_path.stat().st_size / (1024 * 1024)

    # Final files live in ``output_dir`` as ``<video_id><suffix>``. Each quality
    # level has its own cache file, so a free user's MP3 is never served to a
    # premium user (and the other way round). ``.m4a`` is only ever found as a
    # leftover of older versions of the bot.
    CACHE_SUFFIXES = {
        QUALITY_HIGH: (".flac", ".m4a"),
        QUALITY_MEDIUM: (".mp3",),
        QUALITY_LOW: (".low.mp3",),
    }

    @classmethod
    def cache_suffixes(cls, quality: str) -> tuple[str, ...]:
        """File suffixes (best first) under which ``quality`` is cached."""
        return cls.CACHE_SUFFIXES[quality]

    @classmethod
    def quality_of_file(cls, path: Path) -> str:
        """The quality level a file in ``output_dir`` belongs to."""
        name = path.name.lower()

        if name.endswith(".low.mp3"):
            return QUALITY_LOW

        if name.endswith(".mp3"):
            return QUALITY_MEDIUM

        return QUALITY_HIGH

    @classmethod
    def cached_mp3_is_good_enough(
        cls, audio_path: Path, quality: str, max_size_mb: float
    ) -> bool:
        """Whether a cached MP3 is as good as a fresh encode would be.

        An MP3 may have been squeezed to a low bitrate by an earlier request
        with a smaller size cap; a requester with a larger cap is entitled to
        better, so that file is not reused for them. When the bitrate cannot
        be read the cached file is kept (re-downloading is the costly option).
        """
        try:
            info = MutagenFile(str(audio_path)).info
            kbps = int(info.bitrate // 1000)
            length = int(info.length)
        except Exception as error:
            logger.debug("Could not inspect cached MP3 %s: %s", audio_path, error)
            return True

        try:
            best = cls.plan_mp3_bitrates(quality, length, max_size_mb)[0]
        except AudioTooLargeError:
            return True

        # Small tolerance: the reported bitrate can be off by a few kbps.
        return kbps >= best - 4

    def _target_path(self, suffix: str) -> Path:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        return self.output_dir / f"{self.video_id}{suffix}"

    def process_audio(self, audio_file: Path) -> Path:
        """Convert the downloaded file into its final format inside ``output_dir``.

        ``high`` becomes FLAC when that fits under the size cap; every other
        case (``medium``/``low``, or a FLAC that is too big) becomes an MP3
        with the best bitrate of the level's ladder that fits.
        """
        size = self.size_mb(audio_file)
        logger.info(
            "Initial file size: %.2f MB (limit %.0f MB, quality=%s)",
            size, self.max_size_mb, self.quality,
        )

        if self.quality == QUALITY_HIGH and size < self.max_size_mb:
            flac = self.convert_to_flac(audio_file, self._target_path(".flac"))
            logger.info("FLAC size: %.2f MB", self.size_mb(flac))

            if self.size_mb(flac) < self.max_size_mb:
                audio_file.unlink(missing_ok=True)
                return flac

            flac.unlink(missing_ok=True)

        # MP3 with the best bitrate that fits under the limit.
        duration = self.source_duration or self.audio_duration(audio_file)
        mp3_suffix = ".low.mp3" if self.quality == QUALITY_LOW else ".mp3"

        for bitrate in self._plan_mp3_bitrates(duration):
            mp3 = self.convert_to_mp3(
                audio_file, self._target_path(mp3_suffix), bitrate_kbps=bitrate
            )

            if self.size_mb(mp3) < self.max_size_mb:
                audio_file.unlink(missing_ok=True)
                self.mp3_bitrate_kbps = bitrate
                logger.info("MP3 %s kbps: %.2f MB", bitrate, self.size_mb(mp3))
                return mp3

            mp3.unlink(missing_ok=True)

        audio_file.unlink(missing_ok=True)
        raise AudioTooLargeError(
            f"Audio is larger than {self.max_size_mb:.0f} MB even at the lowest bitrate."
        )

    def process_metadata(self, final_file: Path) -> None:
        """Tag the file. A tagging failure must not lose the download."""
        logger.info("Processing metadata: %s", final_file)

        try:
            if not self.songs_data.write_tags(final_file):
                logger.warning("No metadata processor for: %s", final_file.suffix)
        except Exception as error:
            logger.warning("Could not write metadata: %s", error)

    @staticmethod
    def audio_duration(audio_path: Path) -> int:
        """Real duration of an audio file in seconds (0 if unknown)."""
        try:
            audio = MutagenFile(str(audio_path))

            if audio and audio.info:
                return int(audio.info.length)

        except Exception as error:
            logger.warning("Could not determine audio duration: %s", error)

        return 0

    def get_final_duration(self, audio_path: Path) -> int:
        """Read the real duration from the final file and store it."""
        self.songs_data.duration = self.audio_duration(audio_path)
        logger.info("Final duration: %s seconds", self.songs_data.duration)
        return self.songs_data.duration

    # =========================================================================
    # Thumbnail for Telegram
    # =========================================================================

    def download_thumbnail(
        self,
        url_thumbnail: str | None,
        video_id: str,
    ) -> Path | None:
        """Return a cached JPEG thumbnail that Telegram will accept."""
        # Defense in depth: only ever fetch from YouTube's own CDN, even
        # though ``url_thumbnail`` normally comes straight from pytubefix.
        if not is_allowed_thumbnail_url(url_thumbnail):
            return None

        # "_tg" avoids reusing old, oversized files that Telegram ignored.
        image_path = self.thumb_dir / f"{video_id}_tg.jpg"

        if image_path.exists():
            return image_path

        try:
            self.thumb_dir.mkdir(parents=True, exist_ok=True)
            return tagsong(url_thumbnail).save_telegram_thumbnail(image_path)

        except Exception as error:
            logger.warning("Could not create Telegram thumbnail: %s", error)
            return None

    # =========================================================================
    # Main
    # =========================================================================

    def _cleanup_temp(self) -> None:
        """Remove leftovers of a failed download."""
        if self.video_id and self.temp_dir.exists():
            for leftover in self.temp_dir.glob(f"{self.video_id}.*"):
                leftover.unlink(missing_ok=True)

    def download(self) -> Path:
        """Run the whole pipeline. Blocking: run it in a worker thread."""
        try:
            self.regexUrl()
            self.generateYbUrl()

            downloaded_file = self.fetch_audio()
            final_file = self.process_audio(downloaded_file)

            self.process_metadata(final_file)
            self.get_final_duration(final_file)

            logger.info("Download completed: %s", final_file)
            return final_file

        except Exception:
            logger.exception("Error downloading %s", self.url)
            self._cleanup_temp()
            raise