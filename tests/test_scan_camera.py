from __future__ import annotations
import json
import os
import pathlib
import pytest
from moonraker.components import scan_camera
from moonraker.utils import ServerError
from moonraker.common import WebRequest, RequestType


def _touch(folder: pathlib.Path, *names: str) -> None:
    for name in names:
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")


def _scan(root: pathlib.Path, name: str, *names: str,
          meta: dict | None = None, age: float = 0.0) -> pathlib.Path:
    folder = root / name
    folder.mkdir()
    _touch(folder, *names)
    if meta is not None:
        (folder / "scan.json").write_text(json.dumps(meta))
    stamp = 1_700_000_000 + age
    os.utime(folder, (stamp, stamp))
    return folder


class TestDescribeScan:
    def test_scan_json_wins(self, tmp_path):
        folder = _scan(
            tmp_path, "board", "tiles.csv", "mosaic.png",
            "mosaic_preview.jpg", "pyramid/mosaic.dzi",
            meta={
                "kind": "area", "created": "2026-11-05 18:29:01",
                "capture": {"tiles": 966, "done": True},
                "mosaic": {"w": 40000, "h": 38000, "tiles": 966},
            })
        info = scan_camera.describe_scan(str(folder))
        assert info["kind"] == "area"
        assert info["complete"] is True
        assert info["tiles"] == 966
        assert info["mosaic"] == {"width": 40000, "height": 38000}
        assert info["pyramid"] == "pyramid/mosaic.dzi"
        assert info["can_prepare"] is False
        assert info["thumbnail"] == "mosaic_preview.jpg"
        assert info["has_metadata"] is True

    @pytest.mark.parametrize("width,height,level", [
        (40000, 38000, 9),   # 40000 px, level 16 is full size: 313 px at 9
        (8887, 6526, 9),     # 8887 -> 278 px
        (512, 300, 9),       # already one tile: the top level itself
        (100, 50, 7),
        (1, 1, 0),
    ])
    def test_thumbnail_is_the_coarsest_whole_tile(
            self, tmp_path, width, height, level):
        folder = _scan(
            tmp_path, "s", "pyramid/mosaic.dzi",
            f"pyramid/mosaic_files/{level}/0_0.jpg",
            meta={"mosaic": {"w": width, "h": height}})
        info = scan_camera.describe_scan(str(folder))
        assert info["thumbnail"] == f"pyramid/mosaic_files/{level}/0_0.jpg"

    def test_thumbnail_level_never_exceeds_one_tile(self):
        for width, height in ((40000, 38000), (8887, 6526), (513, 7),
                              (1025, 1025), (3, 99999)):
            path = scan_camera._pyramid_thumbnail({"w": width, "h": height})
            level = int(path.split(os.sep)[-2])
            top = max(0, (max(width, height) - 1).bit_length())
            size = -(-max(width, height) // 2 ** (top - level))
            assert size <= 512
            # and one level up would no longer fit in a single tile
            if level < top:
                assert -(-max(width, height) // 2 ** (top - level - 1)) > 512

    def test_pyramid_without_scan_json_reports_its_size(self, tmp_path):
        folder = _scan(tmp_path, "trial", "mosaic.png",
                       "pyramid/mosaic_files/9/0_0.jpg")
        (folder / "pyramid" / "mosaic.dzi").write_text(
            '<?xml version="1.0"?><Image TileSize="512" Overlap="0" '
            'Format="jpg"><Size Width="8887" Height="6526"/></Image>')
        info = scan_camera.describe_scan(str(folder))
        assert info["mosaic"] == {"width": 8887, "height": 6526}
        assert info["pyramid"] == "pyramid/mosaic.dzi"
        assert info["thumbnail"] == "pyramid/mosaic_files/9/0_0.jpg"
        assert info["can_prepare"] is False

    def test_unreadable_dzi_is_no_mosaic(self, tmp_path):
        folder = _scan(tmp_path, "bad", "pyramid/mosaic.dzi")
        assert scan_camera.describe_scan(str(folder))["mosaic"] is None

    def test_missing_thumbnail_tile_falls_back_to_the_preview(self, tmp_path):
        folder = _scan(tmp_path, "s", "pyramid/mosaic.dzi",
                       "mosaic_preview.jpg",
                       meta={"mosaic": {"w": 40000, "h": 38000}})
        info = scan_camera.describe_scan(str(folder))
        assert info["thumbnail"] == "mosaic_preview.jpg"

    def test_unfinished_capture_is_not_complete(self, tmp_path):
        folder = _scan(tmp_path, "cut", "tiles.csv",
                       meta={"kind": "tiles",
                             "capture": {"tiles": 50, "done": False}})
        assert scan_camera.describe_scan(str(folder))["complete"] is False

    def test_old_area_scan_is_guessed_and_can_be_prepared(self, tmp_path):
        folder = _scan(tmp_path, "trial", "mosaic.png", "mosaic_preview.jpg")
        (folder / "tiles.csv").write_text("h\n1\n2\n3\n")
        info = scan_camera.describe_scan(str(folder))
        assert info["kind"] == "area"
        assert info["tiles"] == 3
        assert info["complete"] is None
        assert info["pyramid"] is None
        assert info["can_prepare"] is True
        assert info["has_metadata"] is False

    @pytest.mark.parametrize("names,kind", [
        (["tiles.csv"], "tiles"),
        (["frames.csv", "f1.jpg"], "record"),
        (["focus.csv", "best.jpg"], "focus"),
        (["a.png", "b.png"], "images"),
    ])
    def test_old_folders_are_guessed_from_their_files(
            self, tmp_path, names, kind):
        folder = _scan(tmp_path, "old", *names)
        assert scan_camera.describe_scan(str(folder))["kind"] == kind

    def test_thumbnail_falls_back_to_the_first_image(self, tmp_path):
        folder = _scan(tmp_path, "stills", "b.jpg", "a.png", "notes.txt")
        info = scan_camera.describe_scan(str(folder))
        assert info["thumbnail"] == "a.png"

    def test_damaged_scan_json_is_ignored(self, tmp_path):
        folder = _scan(tmp_path, "bad", "frames.csv")
        (folder / "scan.json").write_text("{broken")
        info = scan_camera.describe_scan(str(folder))
        assert info["kind"] == "record"
        assert info["has_metadata"] is False


class TestListScans:
    def test_newest_first_and_calibration_folder_skipped(self, tmp_path):
        _scan(tmp_path, "old", "frames.csv", age=0)
        _scan(tmp_path, "new", "frames.csv", age=100)
        _scan(tmp_path, "_cal", "stage.json", age=200)
        _scan(tmp_path, ".hidden", "frames.csv", age=300)
        (tmp_path / "loose.txt").write_text("x")
        names = [s["name"] for s in scan_camera.list_scans(str(tmp_path))]
        assert names == ["new", "old"]

    def test_missing_directory_is_empty(self, tmp_path):
        assert scan_camera.list_scans(str(tmp_path / "nothing")) == []

    def test_one_unreadable_folder_does_not_hide_the_rest(
            self, tmp_path, monkeypatch):
        _scan(tmp_path, "good", "frames.csv")
        _scan(tmp_path, "bad", "frames.csv")
        real = scan_camera.describe_scan

        def flaky(folder):
            if folder.endswith("bad"):
                raise OSError("permission denied")
            return real(folder)

        monkeypatch.setattr(scan_camera, "describe_scan", flaky)
        names = [s["name"] for s in scan_camera.list_scans(str(tmp_path))]
        assert names == ["good"]


class FakeServer:
    def __init__(self):
        self.endpoints = {}

    def get_event_loop(self):
        return self

    async def run_in_thread(self, func, *args):
        return func(*args)

    def register_endpoint(self, path, request_type, handler):
        self.endpoints[path] = handler

    def register_event_handler(self, *args):
        pass


class FakeConfig:
    def __init__(self, server, scan_dir):
        self.server = server
        self.scan_dir = scan_dir

    def get_server(self):
        return self.server

    def get(self, option, default=None):
        return {"scan_dir": self.scan_dir}.get(option, default)


def _component(tmp_path):
    server = FakeServer()
    comp = scan_camera.load_component(FakeConfig(server, str(tmp_path)))
    return server, comp


class TestEndpoints:
    def test_endpoints_are_registered(self, tmp_path):
        server, _ = _component(tmp_path)
        assert {"/server/scan_camera/scans",
                "/server/scan_camera/scan"} <= set(server.endpoints)

    @pytest.mark.asyncio
    async def test_scans_lists_the_folders(self, tmp_path):
        _scan(tmp_path, "one", "frames.csv")
        _, comp = _component(tmp_path)
        result = await comp._handle_scans(
            WebRequest("/server/scan_camera/scans", {}, RequestType.GET))
        assert [s["name"] for s in result["scans"]] == ["one"]

    @pytest.mark.asyncio
    async def test_scan_returns_summary_and_metadata(self, tmp_path):
        _scan(tmp_path, "one", "tiles.csv", meta={"kind": "tiles", "x": 1})
        _, comp = _component(tmp_path)
        result = await comp._handle_scan(WebRequest(
            "/server/scan_camera/scan", {"name": "one"}, RequestType.GET))
        assert result["summary"]["kind"] == "tiles"
        assert result["metadata"]["x"] == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", [
        "../etc", "a/b", "", "_cal", ".hidden", "missing"])
    async def test_scan_refuses_anything_but_a_scan_folder(
            self, tmp_path, name):
        (tmp_path / "_cal").mkdir()
        (tmp_path / ".hidden").mkdir()
        _, comp = _component(tmp_path)
        with pytest.raises(ServerError):
            await comp._handle_scan(WebRequest(
                "/server/scan_camera/scan", {"name": name},
                RequestType.GET))
