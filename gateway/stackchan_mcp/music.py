"""YouTube Music playback through Pear Desktop's API Server plugin.

Pear Desktop (formerly th-ch/youtube-music) wraps the official YouTube Music
web player, so playback runs in the user's own signed-in session (Premium
included) and the sound comes out of the PC's output device. The gateway
only sends commands: search, queue a song and jump to it, pause, skip, set
the volume, and read what is playing.

Setup on the PC that runs Pear Desktop: Plugins > API Server, turn it on.
The plugin listens on port 26538 by default. With the default
"authorize at first" strategy, the first request from the gateway opens an
allow/deny dialog in Pear Desktop; once allowed, the client id is remembered.
The token Pear Desktop hands out is kept in ``~/.stackchan/pear-desktop-token.json``
so a restarted gateway does not need to authorize again.

Settings:

* ``STACKCHAN_MUSIC_URL`` — API Server base URL
  (default ``http://127.0.0.1:26538``).
* ``STACKCHAN_MUSIC_CLIENT_ID`` — id the gateway authorizes as
  (default ``stackchan-mcp``).
* ``STACKCHAN_MUSIC_TOKEN_FILE`` — where the token is kept
  (default ``~/.stackchan/pear-desktop-token.json``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Callable, Iterator
from typing import Any, Literal

import aiohttp

logger = logging.getLogger(__name__)

URL_ENV = "STACKCHAN_MUSIC_URL"
CLIENT_ID_ENV = "STACKCHAN_MUSIC_CLIENT_ID"
TOKEN_FILE_ENV = "STACKCHAN_MUSIC_TOKEN_FILE"
DEFAULT_URL = "http://127.0.0.1:26538"
DEFAULT_CLIENT_ID = "stackchan-mcp"
API_PREFIX = "/api/v1"
DEFAULT_TOKEN_FILE = os.path.join("~", ".stackchan", "pear-desktop-token.json")

#: YouTube Music search ``params`` for the "Songs" filter (same value as
#: ytmusicapi's ``get_search_params("songs", None, False)``).
SONGS_SEARCH_PARAMS = "EgWKAQIIAWoMEA4QChADEAQQCRAF"

ControlAction = Literal[
    "pause", "resume", "toggle", "next", "previous", "mute", "volume"
]
CONTROL_ACTIONS: tuple[str, ...] = (
    "pause",
    "resume",
    "toggle",
    "next",
    "previous",
    "mute",
    "volume",
)
#: YouTube Music's "previous" restarts the song once it has played this long;
#: only a second press goes back to the song before.
PREVIOUS_RESTARTS_AFTER_S = 3.0
#: Pause between the two presses, so the player sees the restart first.
PREVIOUS_SECOND_PRESS_DELAY_S = 0.3

_CONTROL_PATHS = {
    "pause": "/pause",
    "resume": "/play",
    "toggle": "/toggle-play",
    "next": "/next",
    "previous": "/previous",
    "mute": "/toggle-mute",
}
_NOW_PLAYING_FIELDS = (
    "title",
    "artist",
    "album",
    "videoId",
    "isPaused",
    "elapsedSeconds",
    "songDuration",
    "url",
)


#: Volume slider value -> the player's own level, measured on Pear Desktop
#: 3.12.1 (2026-12). YouTube Music maps its slider onto the player on a curve.
_SLIDER_TO_PLAYER: tuple[tuple[int, int], ...] = (
    (0, 0),
    (5, 1),
    (10, 2),
    (15, 3),
    (20, 5),
    (25, 6),
    (30, 8),
    (40, 13),
    (50, 20),
    (60, 29),
    (70, 40),
    (80, 55),
    (90, 74),
    (95, 86),
    (100, 100),
)


def slider_for_player_volume(level: float) -> int:
    """The slider value that gives the player level ``level`` (0-100)."""
    level = max(0.0, min(100.0, float(level)))
    for (s0, p0), (s1, p1) in zip(_SLIDER_TO_PLAYER, _SLIDER_TO_PLAYER[1:]):
        if level <= p1:
            if p1 == p0:
                return s0
            return round(s0 + (s1 - s0) * (level - p0) / (p1 - p0))
    return 100


#: Called whenever a caller sets the volume through ``control("volume")``,
#: so a duck in progress does not undo the new level when it ends.
_volume_listeners: list[Callable[[], None]] = []


def add_volume_listener(listener: Callable[[], None]) -> None:
    _volume_listeners.append(listener)


def remove_volume_listener(listener: Callable[[], None]) -> None:
    if listener in _volume_listeners:
        _volume_listeners.remove(listener)


#: Reports the music duck while voice mode has the music turned down, so
#: ``now_playing`` can say which slider value the music returns to.
_duck_state: Callable[[], dict[str, Any] | None] | None = None


def set_duck_state_provider(provider: Callable[[], dict[str, Any] | None] | None) -> None:
    global _duck_state
    _duck_state = provider


class MusicError(RuntimeError):
    """A music command failed; the message is meant for the MCP caller."""


class MusicNotAuthorized(MusicError):
    """Pear Desktop wants authorization and the caller asked not to prompt."""


def _walk_renderers(node: Any, key: str) -> Iterator[dict[str, Any]]:
    """Yield every ``node[...][key]`` dict in document order."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key and isinstance(v, dict):
                yield v
            else:
                yield from _walk_renderers(v, key)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_renderers(item, key)


def _runs_text(column: Any) -> str:
    renderer = (column or {}).get("musicResponsiveListItemFlexColumnRenderer") or {}
    runs = ((renderer.get("text") or {}).get("runs")) or []
    return "".join(str(run.get("text", "")) for run in runs if isinstance(run, dict))


def parse_search_results(response: Any, limit: int = 5) -> list[dict[str, str]]:
    """Pull playable tracks out of a raw YouTube Music ``/search`` response.

    The response is the web client's internal JSON, so this walks it for
    list items rather than following one fixed path: items without a video
    id (artists, albums, playlists) are skipped.
    """
    tracks: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in _walk_renderers(response, "musicResponsiveListItemRenderer"):
        video_id = (item.get("playlistItemData") or {}).get("videoId")
        if not video_id:
            endpoint = next(_walk_renderers(item, "watchEndpoint"), None)
            video_id = (endpoint or {}).get("videoId")
        if not isinstance(video_id, str) or not video_id or video_id in seen:
            continue
        columns = item.get("flexColumns") or []
        title = _runs_text(columns[0]) if columns else ""
        subtitle = _runs_text(columns[1]) if len(columns) > 1 else ""
        seen.add(video_id)
        tracks.append({"video_id": video_id, "title": title, "subtitle": subtitle})
        if len(tracks) >= limit:
            break
    return tracks


def _queue_entries(queue: Any) -> list[tuple[str | None, bool]]:
    """Return ``(videoId, selected)`` per queue item."""
    entries: list[tuple[str | None, bool]] = []
    items = (queue or {}).get("items") if isinstance(queue, dict) else None
    for item in items or []:
        renderer = (item or {}).get("playlistPanelVideoRenderer")
        if renderer is None:
            wrapper = (item or {}).get("playlistPanelVideoWrapperRenderer") or {}
            renderer = (wrapper.get("primaryRenderer") or {}).get(
                "playlistPanelVideoRenderer"
            )
        renderer = renderer or {}
        entries.append((renderer.get("videoId"), bool(renderer.get("selected"))))
    return entries


def _pick_queue_index(entries: list[tuple[str | None, bool]], video_id: str) -> int | None:
    """Index of ``video_id`` right after the current song, else any copy of it."""
    current = next((i for i, (_, selected) in enumerate(entries) if selected), -1)
    after = [i for i, (vid, _) in enumerate(entries) if vid == video_id and i > current]
    if after:
        return after[0]
    return next((i for i, (vid, _) in enumerate(entries) if vid == video_id), None)


class PearMusicClient:
    """Small async client for Pear Desktop's API Server."""

    def __init__(
        self,
        base_url: str = DEFAULT_URL,
        client_id: str = DEFAULT_CLIENT_ID,
        *,
        timeout_s: float = 10.0,
        auth_timeout_s: float = 120.0,
        queue_wait_s: float = 4.0,
        poll_interval_s: float = 0.25,
        token_file: str | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.client_id = client_id
        self.token_file = os.path.expanduser(token_file) if token_file else None
        self._timeout = aiohttp.ClientTimeout(total=timeout_s)
        # The first authorization waits for a click in Pear Desktop's dialog.
        self._auth_timeout = aiohttp.ClientTimeout(total=auth_timeout_s)
        self._queue_wait_s = queue_wait_s
        self._poll_interval_s = poll_interval_s
        self._token: str | None = self._load_token()
        self._auth_lock = asyncio.Lock()

    # -- token ------------------------------------------------------------

    def _load_token(self) -> str | None:
        if not self.token_file:
            return None
        try:
            with open(self.token_file, encoding="utf-8") as f:
                saved = json.load(f)
        except (OSError, ValueError):
            return None
        if (
            isinstance(saved, dict)
            and saved.get("base_url") == self.base_url
            and saved.get("client_id") == self.client_id
            and isinstance(saved.get("token"), str)
        ):
            return saved["token"]
        return None

    def _save_token(self, token: str) -> None:
        if not self.token_file:
            return
        try:
            os.makedirs(os.path.dirname(self.token_file), exist_ok=True)
            with open(self.token_file, "w", encoding="utf-8") as f:
                json.dump(
                    {"base_url": self.base_url, "client_id": self.client_id, "token": token}, f
                )
        except OSError as exc:  # the token still works for this run
            logger.debug("could not save the Pear Desktop token: %s", exc)

    # -- HTTP -------------------------------------------------------------

    def _unreachable(self, exc: Exception) -> MusicError:
        return MusicError(
            f"Pear Desktop API Server is not reachable at {self.base_url} "
            f"({type(exc).__name__}). Start Pear Desktop and turn on "
            "Plugins > API Server."
        )

    async def _authorize(self, stale_token: str | None) -> None:
        async with self._auth_lock:
            if self._token is not None and self._token != stale_token:
                return  # another call already re-authorized
            url = f"{self.base_url}/auth/{self.client_id}"
            try:
                async with aiohttp.ClientSession(timeout=self._auth_timeout) as session:
                    async with session.post(url) as resp:
                        if resp.status == 403:
                            raise MusicError(
                                "Pear Desktop denied access. Allow "
                                f"'{self.client_id}' in its dialog, or set the "
                                "API Server's authorization to none."
                            )
                        if resp.status != 200:
                            raise MusicError(f"POST /auth -> HTTP {resp.status}")
                        body = await resp.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                raise self._unreachable(exc) from exc
            token = (body or {}).get("accessToken") if isinstance(body, dict) else None
            if not isinstance(token, str) or not token:
                raise MusicError("POST /auth returned no accessToken")
            self._token = token
            self._save_token(token)

    async def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        authorize: bool = True,
    ) -> Any:
        """Call the API; ``authorize=False`` never opens Pear's allow dialog."""
        url = f"{self.base_url}{API_PREFIX}{path}"
        for attempt in range(2):
            token = self._token
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            try:
                async with aiohttp.ClientSession(timeout=self._timeout) as session:
                    async with session.request(
                        method, url, json=payload, headers=headers
                    ) as resp:
                        if resp.status == 401 and attempt == 0:
                            unauthorized = True
                        else:
                            unauthorized = False
                            if resp.status == 204:
                                return None
                            if resp.status >= 400:
                                raise MusicError(
                                    f"{method} {path} -> HTTP {resp.status}"
                                )
                            text = await resp.text()
                            if not text.strip():
                                return None
                            try:
                                return await resp.json(content_type=None)
                            except ValueError:
                                return None
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                raise self._unreachable(exc) from exc
            if unauthorized:
                if not authorize:
                    raise MusicNotAuthorized(
                        f"{method} {path}: Pear Desktop has not authorized "
                        f"'{self.client_id}' yet"
                    )
                await self._authorize(token)
        raise MusicError(f"{method} {path} -> HTTP 401 after authorizing")

    # -- commands ---------------------------------------------------------

    async def search(self, query: str, limit: int = 5) -> list[dict[str, str]]:
        """Search songs; fall back to an unfiltered search when none match."""
        response = await self._request(
            "POST", "/search", {"query": query, "params": SONGS_SEARCH_PARAMS}
        )
        tracks = parse_search_results(response, limit)
        if not tracks:
            response = await self._request("POST", "/search", {"query": query})
            tracks = parse_search_results(response, limit)
        return tracks

    async def _wait_for_queue_index(self, video_id: str) -> int:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._queue_wait_s
        while True:
            index = _pick_queue_index(
                _queue_entries(await self._request("GET", "/queue")), video_id
            )
            if index is not None:
                return index
            if loop.time() >= deadline:
                raise MusicError(
                    "The song did not show up in Pear Desktop's queue within "
                    f"{self._queue_wait_s:g} s. Check that YouTube Music has "
                    "finished loading in Pear Desktop, then try again."
                )
            await asyncio.sleep(self._poll_interval_s)

    async def play(
        self, query: str | None = None, video_id: str | None = None
    ) -> dict[str, Any]:
        """Play a song now: by video id, by search query, or resume."""
        track: dict[str, str] = {}
        if not video_id and query:
            results = await self.search(query, limit=1)
            if not results:
                raise MusicError(f"No song found for {query!r}")
            track = results[0]
            video_id = track["video_id"]
        if not video_id:
            await self._request("POST", "/play")
            return {"action": "resume"}

        await self._request(
            "POST",
            "/queue",
            {"videoId": video_id, "insertPosition": "INSERT_AFTER_CURRENT_VIDEO"},
        )
        index = await self._wait_for_queue_index(video_id)
        await self._request("PATCH", "/queue", {"index": index})
        await self._request("POST", "/play")
        return {"action": "play", "video_id": video_id, **track}

    async def set_volume(self, volume: int, *, authorize: bool = True) -> int:
        """Move the volume slider (0-100) without notifying volume listeners."""
        level = max(0, min(100, int(volume)))
        await self._request("POST", "/volume", {"volume": level}, authorize=authorize)
        return level

    async def control(self, action: str, volume: int | None = None) -> dict[str, Any]:
        if action == "volume":
            if volume is None:
                raise MusicError("action 'volume' needs volume (0-100)")
            level = await self.set_volume(volume)
            for listener in list(_volume_listeners):
                listener()
            return {"action": action, "volume": level}
        path = _CONTROL_PATHS.get(action)
        if path is None:
            raise MusicError(
                f"unknown action {action!r}; use one of {', '.join(CONTROL_ACTIONS)}"
            )
        if action == "previous" and await self._elapsed_seconds() >= PREVIOUS_RESTARTS_AFTER_S:
            # One press would only restart the current song.
            await self._request("POST", path)
            await asyncio.sleep(PREVIOUS_SECOND_PRESS_DELAY_S)
        await self._request("POST", path)
        return {"action": action}

    async def _elapsed_seconds(self) -> float:
        try:
            song = await self._request("GET", "/song")
        except MusicError as exc:
            logger.debug("music position read failed: %s", exc)
            return 0.0
        elapsed = song.get("elapsedSeconds") if isinstance(song, dict) else None
        return float(elapsed) if isinstance(elapsed, (int, float)) else 0.0

    async def now_playing(self, *, authorize: bool = True) -> dict[str, Any]:
        song = await self._request("GET", "/song", authorize=authorize)
        if not isinstance(song, dict):
            result: dict[str, Any] = {"playing": False}
        else:
            result = {k: song[k] for k in _NOW_PLAYING_FIELDS if k in song}
            result["playing"] = not song.get("isPaused", False)
        try:
            volume = await self._request("GET", "/volume", authorize=authorize)
        except MusicError as exc:
            logger.debug("music volume read failed: %s", exc)
            volume = None
        if isinstance(volume, dict):
            # The player's own level, not the volume slider that
            # control("volume") sets: YouTube Music maps the slider onto the
            # player on a curve, so slider 60 reads back as about 29.
            result["player_volume"] = volume.get("state")
            result["muted"] = volume.get("isMuted")
        duck = _duck_state() if _duck_state is not None else None
        if duck:
            # The player reads low while voice mode has the music down; this
            # is the slider value it goes back to, the level the user hears.
            result.update(duck)
        return result


_client: PearMusicClient | None = None


def get_music_client() -> PearMusicClient:
    """Return the shared client, rebuilt when the environment changes."""
    global _client
    base_url = os.getenv(URL_ENV, "").strip() or DEFAULT_URL
    client_id = os.getenv(CLIENT_ID_ENV, "").strip() or DEFAULT_CLIENT_ID
    token_file = os.getenv(TOKEN_FILE_ENV, "").strip() or DEFAULT_TOKEN_FILE
    if (
        _client is None
        or _client.base_url != base_url.rstrip("/")
        or _client.client_id != client_id
        or _client.token_file != os.path.expanduser(token_file)
    ):
        _client = PearMusicClient(base_url, client_id, token_file=token_file)
    return _client


def reset_music_client() -> None:
    """Drop the shared client (tests)."""
    global _client
    _client = None
