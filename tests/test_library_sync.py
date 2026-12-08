import asyncio
import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from core import library_sync
from models.database import Base
from models.tables import DeletionException, MediaItem, PlaybackEvent


def item_data(item_id, path, size=1024):
    item = {"Id": item_id, "Name": "Sample", "Type": "Movie"}
    source = {"Path": path, "Size": size}
    return library_sync._extract_compact(item, source)


def mock_items(monkeypatch, pages):
    client_type = httpx.AsyncClient

    def handler(request):
        assert request.url.params["CollapseBoxSetItems"] == "false"
        return httpx.Response(200, json=pages[int(request.url.params["StartIndex"])])

    monkeypatch.setattr(
        library_sync.httpx, "AsyncClient",
        lambda **options: client_type(transport=httpx.MockTransport(handler), **options),
    )


def test_catalogue_requests_ungrouped_items_and_tracks_ids_without_paths(monkeypatch):
    mock_items(monkeypatch, {
        0: {"Items": [{"Id": "abc", "MediaSources": [{"Path": "/media_2/movie.mkv"}]}],
            "TotalRecordCount": 2},
        1: {"Items": [{"Id": "def"}], "TotalRecordCount": 2},
    })
    monkeypatch.setattr(library_sync, "_JF_PAGE_SIZE", 1)
    paths, seen_ids, ambiguous = asyncio.run(library_sync._fetch_path_map())
    assert set(paths) == {"/media_2/movie.mkv"}
    assert seen_ids == {"abc", "def"}
    assert not ambiguous


def test_catalogue_rejects_an_incomplete_page_sequence(monkeypatch):
    mock_items(monkeypatch, {
        0: {"Items": [{"Id": "abc"}], "TotalRecordCount": 2},
        1: {"Items": [], "TotalRecordCount": 2},
    })
    monkeypatch.setattr(library_sync, "_JF_PAGE_SIZE", 1)
    with pytest.raises(RuntimeError, match="ended before"):
        asyncio.run(library_sync._fetch_path_map())


def test_sync_preserves_history_and_keeps_grouped_files_stable(monkeypatch, tmp_path):
    async def exercise():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(library_sync, "async_session_factory", sessions)
        monkeypatch.setattr(library_sync.settings, "library_sync_prune_missing", False)
        monkeypatch.setattr(library_sync.settings, "nas_root", str(tmp_path))
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        replaced = uuid.uuid4()
        grouped = uuid.uuid4()
        alternate = uuid.uuid4()
        one_path = "/media_2/one.mkv"
        main_path = "/media_2/main.mkv"
        other_path = "/media_2/other.mkv"
        try:
            async with sessions() as db:
                db.add_all([
                    MediaItem(id=replaced, jellyfin_id="old", title="One", item_type="movie",
                              file_path=one_path, file_size_bytes=1024),
                    MediaItem(id=grouped, jellyfin_id="group", title="Main", item_type="movie",
                              file_path=main_path, file_size_bytes=1024),
                    MediaItem(id=alternate, jellyfin_id="alt", title="Other", item_type="movie",
                              file_path=other_path, file_size_bytes=1024),
                    DeletionException(scope="item", jellyfin_id="old"),
                ])
                await db.flush()
                db.add(PlaybackEvent(id=1, media_item_id=replaced, user_id="user", event_type="stop"))
                await db.commit()

            async def catalogue():
                return ({
                    one_path: item_data("new", one_path),
                    main_path: item_data("group", main_path, size=100),
                    other_path: item_data("group", other_path, size=200),
                }, {"new", "group"}, set())

            monkeypatch.setattr(library_sync, "_fetch_path_map", catalogue)
            stats = await library_sync.run_library_sync()
            assert stats["new"] == 0
            assert stats["removed"] == 0

            async with sessions() as db:
                assert (await db.get(MediaItem, replaced)).jellyfin_id == "new"
                assert (await db.get(PlaybackEvent, 1)).media_item_id == replaced
                assert (await db.scalar(select(DeletionException))).jellyfin_id == "new"
                assert (await db.get(MediaItem, grouped)).file_path == main_path
                assert (await db.get(MediaItem, grouped)).file_size_bytes == 100
                assert (await db.get(MediaItem, alternate)).file_path == other_path
        finally:
            await engine.dispose()

    asyncio.run(exercise())
