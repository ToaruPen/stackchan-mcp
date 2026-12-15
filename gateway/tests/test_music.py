"""Tests for the Pear Desktop (YouTube Music) client and its MCP tools."""

from __future__ import annotations

import json
from typing import Any

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer

from stackchan_mcp import music
from stackchan_mcp.music import (
    SONGS_SEARCH_PARAMS,
    MusicError,
    PearMusicClient,
    parse_search_results,
)


def _song_item(video_id: str, title: str, subtitle: str) -> dict[str, Any]:
    return {
        "musicResponsiveListItemRenderer": {
            "playlistItemData": {"videoId": video_id},
            "flexColumns": [
                {
                    "musicResponsiveListItemFlexColumnRenderer": {
                        "text": {"runs": [{"text": title}]}
                    }
                },
                {
                    "musicResponsiveListItemFlexColumnRenderer": {
                        "text": {
                            "runs": [
                                {"text": part} for part in subtitle.split("|")
                            ]
                        }
                    }
                },
            ],
        }
    }


def _search_response(*items: dict[str, Any]) -> dict[str, Any]:
    return {
        "contents": {
            "tabbedSearchResultsRenderer": {
                "tabs": [
                    {
                        "tabRenderer": {
                            "content": {
                                "sectionListRenderer": {
                                    "contents": [
                                        {"musicShelfRenderer": {"contents": list(items)}}
                                    ]
                                }
                            }
                        }
                    }
                ]
            }
        }
    }


def _queue_item(video_id: str, selected: bool = False, wrapped: bool = False) -> dict:
    renderer = {"playlistPanelVideoRenderer": {"videoId": video_id, "selected": selected}}
    if wrapped:
        return {"playlistPanelVideoWrapperRenderer": {"primaryRenderer": renderer}}
    return renderer


class FakePear:
    """Minimal stand-in for Pear Desktop's API Server."""

    def __init__(self, *, require_auth: bool = True, deny: bool = False) -> None:
        self.require_auth = require_auth
        self.deny = deny
        self.calls: list[tuple[str, str, Any]] = []
        self.queue: list[dict[str, Any]] = [_queue_item("current", selected=True)]
        self.queue_reads_before_insert = 1
        self.pending_insert: str | None = None
        self.search_by_params: dict[str | None, dict[str, Any]] = {}
        self.song: dict[str, Any] | None = None
        self.auth_requests = 0
        self.base_url = ""

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/auth/{id}", self.auth)
        app.router.add_route("*", "/api/v1/{tail:.*}", self.api)
        return app

    async def auth(self, request: web.Request) -> web.Response:
        self.auth_requests += 1
        if self.deny:
            return web.Response(status=403)
        return web.json_response({"accessToken": f"token-{request.match_info['id']}"})

    async def api(self, request: web.Request) -> web.StreamResponse:
        if self.require_auth and request.headers.get("Authorization") != (
            "Bearer token-stackchan-mcp"
        ):
            return web.Response(status=401, text="Unauthorized")
        path = "/" + request.match_info["tail"]
        body = await request.json() if request.can_read_body else None
        self.calls.append((request.method, path, body))

        if (request.method, path) == ("POST", "/search"):
            response = self.search_by_params.get((body or {}).get("params"), {})
            return web.json_response(response)
        if (request.method, path) == ("POST", "/queue"):
            self.pending_insert = body["videoId"]
            return web.Response(status=204)
        if (request.method, path) == ("GET", "/queue"):
            if self.pending_insert is not None:
                if self.queue_reads_before_insert > 0:
                    self.queue_reads_before_insert -= 1
                else:
                    self.queue.append(_queue_item(self.pending_insert, wrapped=True))
                    self.pending_insert = None
            return web.json_response({"items": self.queue})
        if (request.method, path) == ("GET", "/song"):
            if self.song is None:
                return web.Response(status=204)
            return web.json_response(self.song)
        if (request.method, path) == ("GET", "/volume"):
            return web.json_response({"state": 40, "isMuted": False})
        return web.Response(status=204)


@pytest.fixture(autouse=True)
def _isolated_token_file(tmp_path, monkeypatch):
    """Never write the developer's real Pear Desktop token."""
    monkeypatch.setenv(music.TOKEN_FILE_ENV, str(tmp_path / "pear-token.json"))
    music.reset_music_client()
    yield
    music.reset_music_client()


@pytest_asyncio.fixture
async def pear():
    fake = FakePear()
    async with TestServer(fake.app()) as server:
        fake.base_url = str(server.make_url("")).rstrip("/")
        yield fake


def _client(fake: FakePear) -> PearMusicClient:
    return PearMusicClient(fake.base_url, poll_interval_s=0.01, queue_wait_s=1.0)


def test_parse_search_results_skips_items_without_video_and_dedupes() -> None:
    response = _search_response(
        {"musicResponsiveListItemRenderer": {"flexColumns": []}},  # artist row
        _song_item("a1", "Idol", "YOASOBI| • |THE BOOK 3| • |3:33"),
        _song_item("a1", "Idol", "duplicate"),
        _song_item("b2", "Yoru ni Kakeru", "YOASOBI"),
    )
    assert parse_search_results(response) == [
        {"video_id": "a1", "title": "Idol", "subtitle": "YOASOBI • THE BOOK 3 • 3:33"},
        {"video_id": "b2", "title": "Yoru ni Kakeru", "subtitle": "YOASOBI"},
    ]
    assert parse_search_results(response, limit=1)[0]["video_id"] == "a1"


def test_parse_search_results_reads_watch_endpoint_when_no_playlist_data() -> None:
    item = _song_item("x", "T", "S")
    renderer = item["musicResponsiveListItemRenderer"]
    del renderer["playlistItemData"]
    renderer["overlay"] = {"play": {"navigationEndpoint": {"watchEndpoint": {"videoId": "w9"}}}}
    assert parse_search_results(_search_response(item))[0]["video_id"] == "w9"


@pytest.mark.asyncio
async def test_play_query_authorizes_queues_and_jumps_to_song(pear: FakePear) -> None:
    pear.search_by_params[SONGS_SEARCH_PARAMS] = _search_response(
        _song_item("song1", "Idol", "YOASOBI")
    )
    client = _client(pear)

    result = await client.play(query="yoasobi idol")

    assert result == {
        "action": "play",
        "video_id": "song1",
        "title": "Idol",
        "subtitle": "YOASOBI",
    }
    assert pear.auth_requests == 1
    assert ("POST", "/queue", {"videoId": "song1", "insertPosition": "INSERT_AFTER_CURRENT_VIDEO"}) in pear.calls
    assert ("PATCH", "/queue", {"index": 1}) in pear.calls
    assert pear.calls[-1][:2] == ("POST", "/play")

    # The token is reused: no second authorization.
    await client.control("pause")
    assert pear.auth_requests == 1


@pytest.mark.asyncio
async def test_play_falls_back_to_unfiltered_search(pear: FakePear) -> None:
    pear.search_by_params[None] = _search_response(_song_item("v", "Video", "Someone"))
    result = await _client(pear).play(query="something")
    assert result["video_id"] == "v"
    searches = [body for method, path, body in pear.calls if path == "/search"]
    assert searches == [
        {"query": "something", "params": SONGS_SEARCH_PARAMS},
        {"query": "something"},
    ]


@pytest.mark.asyncio
async def test_play_no_hit_raises(pear: FakePear) -> None:
    with pytest.raises(MusicError, match="No song found"):
        await _client(pear).play(query="nothing")


@pytest.mark.asyncio
async def test_play_without_arguments_resumes(pear: FakePear) -> None:
    assert await _client(pear).play() == {"action": "resume"}
    assert pear.calls[-1][:2] == ("POST", "/play")


@pytest.mark.asyncio
async def test_play_times_out_when_song_never_queues(pear: FakePear) -> None:
    pear.queue_reads_before_insert = 10_000
    client = PearMusicClient(pear.base_url, poll_interval_s=0.01, queue_wait_s=0.05)
    with pytest.raises(MusicError, match="did not show up"):
        await client.play(video_id="never")


@pytest.mark.asyncio
async def test_control_volume_is_clamped_and_unknown_action_rejected(pear: FakePear) -> None:
    client = _client(pear)
    assert await client.control("volume", 150) == {"action": "volume", "volume": 100}
    assert ("POST", "/volume", {"volume": 100}) in pear.calls
    with pytest.raises(MusicError, match="needs volume"):
        await client.control("volume")
    with pytest.raises(MusicError, match="unknown action"):
        await client.control("rewind")


@pytest.mark.asyncio
async def test_unauthorized_call_without_prompting_raises(pear: FakePear) -> None:
    client = _client(pear)
    with pytest.raises(music.MusicNotAuthorized):
        await client.now_playing(authorize=False)
    assert pear.auth_requests == 0  # no allow dialog in Pear Desktop
    await client.now_playing()  # an ordinary command authorizes
    assert pear.auth_requests == 1
    await client.set_volume(20, authorize=False)  # the token now works
    assert ("POST", "/volume", {"volume": 20}) in pear.calls


@pytest.mark.asyncio
async def test_token_is_kept_across_clients(pear: FakePear, tmp_path) -> None:
    token_file = str(tmp_path / "token.json")
    first = PearMusicClient(pear.base_url, token_file=token_file)
    await first.now_playing()
    assert pear.auth_requests == 1
    second = PearMusicClient(pear.base_url, token_file=token_file)
    await second.now_playing(authorize=False)  # a restarted gateway
    assert pear.auth_requests == 1
    other = PearMusicClient(pear.base_url, "someone-else", token_file=token_file)
    with pytest.raises(music.MusicNotAuthorized):
        await other.now_playing(authorize=False)


@pytest.mark.asyncio
async def test_shared_client_keeps_its_token_where_the_env_says(pear: FakePear, monkeypatch, tmp_path) -> None:
    token_file = tmp_path / "elsewhere.json"
    monkeypatch.setenv(music.URL_ENV, pear.base_url)
    monkeypatch.setenv(music.TOKEN_FILE_ENV, str(token_file))
    await music.get_music_client().now_playing()
    assert token_file.exists()


@pytest.mark.asyncio
async def test_now_playing_includes_the_duck_state(pear: FakePear) -> None:
    client = _client(pear)
    pear.song = {"title": "now", "isPaused": False}
    music.set_duck_state_provider(lambda: {"ducked": True, "restore_slider": 70})
    try:
        result = await client.now_playing()
    finally:
        music.set_duck_state_provider(None)
    assert result["ducked"] is True
    assert result["restore_slider"] == 70
    assert "ducked" not in await client.now_playing()


@pytest.mark.asyncio
async def test_previous_presses_twice_once_the_song_has_played(pear: FakePear, monkeypatch) -> None:
    monkeypatch.setattr(music, "PREVIOUS_SECOND_PRESS_DELAY_S", 0)
    client = _client(pear)
    pear.song = {"title": "now", "elapsedSeconds": 42}
    assert await client.control("previous") == {"action": "previous"}
    assert [c for c in pear.calls if c[1] == "/previous"] == [("POST", "/previous", None)] * 2


@pytest.mark.asyncio
async def test_previous_presses_once_at_the_start_of_a_song(pear: FakePear) -> None:
    client = _client(pear)
    pear.song = {"title": "now", "elapsedSeconds": 1}
    await client.control("previous")
    assert [c for c in pear.calls if c[1] == "/previous"] == [("POST", "/previous", None)]
    pear.calls.clear()
    pear.song = None  # nothing playing: one press
    await client.control("previous")
    assert [c for c in pear.calls if c[1] == "/previous"] == [("POST", "/previous", None)]


@pytest.mark.asyncio
async def test_now_playing(pear: FakePear) -> None:
    client = _client(pear)
    assert await client.now_playing() == {
        "playing": False,
        "player_volume": 40,
        "muted": False,
    }

    pear.song = {
        "title": "Idol",
        "artist": "YOASOBI",
        "videoId": "song1",
        "isPaused": True,
        "songDuration": 213,
        "views": 1,
        "mediaType": "AUDIO",
    }
    result = await client.now_playing()
    assert result["title"] == "Idol"
    assert result["playing"] is False
    assert "views" not in result


@pytest.mark.asyncio
async def test_denied_authorization_reports_dialog() -> None:
    fake = FakePear(deny=True)
    async with TestServer(fake.app()) as server:
        client = PearMusicClient(str(server.make_url("")).rstrip("/"))
        with pytest.raises(MusicError, match="denied"):
            await client.control("pause")


@pytest.mark.asyncio
async def test_unreachable_server_explains_setup() -> None:
    client = PearMusicClient("http://127.0.0.1:9", timeout_s=1.0)
    with pytest.raises(MusicError, match="API Server"):
        await client.now_playing()


@pytest.mark.asyncio
async def test_mcp_tools_route_to_pear(pear: FakePear, monkeypatch) -> None:
    from stackchan_mcp.stdio_server import _dispatch_mcp_tool

    monkeypatch.setenv(music.URL_ENV, pear.base_url)
    music.reset_music_client()
    try:
        out = await _dispatch_mcp_tool(
            "music_control", {"action": "volume", "volume": 30}, gateway=None
        )
        assert json.loads(out[0].text) == {"ok": True, "action": "volume", "volume": 30}

        out = await _dispatch_mcp_tool("music_control", {"action": 3}, gateway=None)
        assert json.loads(out[0].text)["ok"] is False

        out = await _dispatch_mcp_tool("music_play", {"query": "zzz"}, gateway=None)
        payload = json.loads(out[0].text)
        assert payload["ok"] is False and "No song found" in payload["error"]

        out = await _dispatch_mcp_tool("music_now_playing", {}, gateway=None)
        assert json.loads(out[0].text)["ok"] is True
    finally:
        music.reset_music_client()
