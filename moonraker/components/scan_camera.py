# Moonraker side of the AD246S scan camera.
#
# Scans are initiated from Klipper (the [scan_camera] extra's SCAN_* G-codes,
# wrapped as Mainsail macro buttons), and live monitoring is crowsnest's
# [cam 3]. This component adds the host-side pieces that need Moonraker:
#   * registers the scans output directory as a file-manager root so the scan
#     folders (frames.csv, focus.csv, best.jpg, tiles) are listable and
#     downloadable through the standard /server/files API (and the Mainsail
#     fork's scan panel),
#   * a /server/scan_camera/status endpoint returning the worker log tail,
#   * /server/scan_camera/scans and /server/scan_camera/scan, which list the
#     scan folders (from the scan.json each scan writes, or guessed from the
#     files of older ones) for the Mainsail scan viewer.
#
# It deliberately does NOT launch scans itself - that lives in Klipper so the
# worker can drive G1 moves back through the API socket without racing a second
# initiator.
#
# Copyright (C) 2026 Nicholas Karr
#
# This file may be distributed under the terms of the GNU GPLv3 license
from __future__ import annotations

import json
import logging
import math
import os
import re
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from ..common import RequestType
from ..utils import ServerError

if TYPE_CHECKING:
    from ..confighelper import ConfigHelper
    from ..common import WebRequest


THUMBNAILS = ("mosaic_preview.jpg", "best.jpg")
IMAGE_EXTS = (".jpg", ".jpeg", ".png")
PYRAMID = os.path.join("pyramid", "mosaic.dzi")
PYRAMID_TILE = 512


def _read_json(path: str) -> Dict[str, Any]:
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _count_rows(path: str) -> Optional[int]:
    try:
        with open(path) as f:
            return max(0, sum(1 for _ in f) - 1)
    except OSError:
        return None


def _thumbnail(folder: str, names: List[str]) -> Optional[str]:
    for name in THUMBNAILS:
        if name in names:
            return name
    images = sorted(n for n in names if n.lower().endswith(IMAGE_EXTS))
    return images[0] if images else None


def _dzi_size(path: str) -> Dict[str, Any]:
    """Width and height written in a Deep Zoom file, for a pyramid that no
    scan.json describes."""
    try:
        with open(path) as f:
            found = re.search(r'Width="(\d+)"\s+Height="(\d+)"', f.read())
    except OSError:
        return {}
    if not found:
        return {}
    return {"w": int(found.group(1)), "h": int(found.group(2))}


def _pyramid_thumbnail(mosaic: Dict[str, Any]) -> Optional[str]:
    """The coarsest tile of the viewer pyramid that is one whole tile: a
    thumbnail that is already on disk (see scan/pyramid.py for the layout)."""
    width, height = mosaic.get("w"), mosaic.get("h")
    if not width or not height:
        return None
    longest = max(width, height)
    top = max(0, math.ceil(math.log2(longest)))
    halvings = max(0, math.ceil(math.log2(longest / PYRAMID_TILE)))
    return os.path.join(
        "pyramid", "mosaic_files", str(top - halvings), "0_0.jpg"
    )


def describe_scan(folder: str) -> Dict[str, Any]:
    """One scan folder as the viewer lists it. Folders that the capture
    described with a scan.json are reported from it; older ones are guessed
    from the files they hold."""
    names = os.listdir(folder)
    meta = _read_json(os.path.join(folder, "scan.json"))
    kind = meta.get("kind")
    if kind is None:
        if "tiles.csv" in names:
            kind = "area" if "mosaic.png" in names else "tiles"
        elif "frames.csv" in names:
            kind = "record"
        elif "focus.csv" in names:
            kind = "focus"
        else:
            kind = "images"
    capture = meta.get("capture", {})
    mosaic = meta.get("mosaic") or {}
    tiles = capture.get("tiles", mosaic.get("tiles"))
    if tiles is None and "tiles.csv" in names:
        tiles = _count_rows(os.path.join(folder, "tiles.csv"))
    has_pyramid = os.path.isfile(os.path.join(folder, PYRAMID))
    if has_pyramid and not mosaic.get("w"):
        mosaic = _dzi_size(os.path.join(folder, PYRAMID))
    thumbnail = _pyramid_thumbnail(mosaic) if has_pyramid else None
    if thumbnail is None or not os.path.isfile(
        os.path.join(folder, thumbnail)
    ):
        thumbnail = _thumbnail(folder, names)
    complete = capture.get("done") if "done" in capture else None
    return {
        "name": os.path.basename(folder),
        "modified": os.path.getmtime(folder),
        "created": meta.get("created"),
        "kind": kind,
        "complete": complete,
        "tiles": tiles,
        "mosaic": {"width": mosaic.get("w"), "height": mosaic.get("h")}
        if mosaic.get("w") else None,
        "pyramid": PYRAMID if has_pyramid else None,
        "can_prepare": "mosaic.png" in names and not has_pyramid,
        "thumbnail": thumbnail,
        "has_metadata": bool(meta),
    }


def list_scans(scan_dir: str) -> List[Dict[str, Any]]:
    """Every scan folder in scan_dir, newest first. Folders starting with _
    or . (the calibration folder) are not scans."""
    scans: List[Dict[str, Any]] = []
    try:
        entries = sorted(os.scandir(scan_dir), key=lambda e: e.name)
    except OSError:
        return scans
    for entry in entries:
        if entry.name[0] in "_." or not entry.is_dir():
            continue
        try:
            scans.append(describe_scan(entry.path))
        except OSError:
            logging.exception("scan_camera: cannot read %s", entry.path)
    scans.sort(key=lambda s: s["modified"], reverse=True)
    return scans


class ScanCamera:
    def __init__(self, config: ConfigHelper) -> None:
        self.server = config.get_server()
        data_path = os.path.expanduser(
            config.get("data_path", "~/printer_data")
        )
        self.scan_dir = os.path.expanduser(
            config.get("scan_dir", os.path.join(data_path, "scans"))
        )
        self.log_path = os.path.expanduser(
            config.get("log_path", os.path.join(data_path, "logs",
                                                "scan_camera.log"))
        )
        os.makedirs(self.scan_dir, exist_ok=True)

        self.server.register_endpoint(
            "/server/scan_camera/status", RequestType.GET,
            self._handle_status,
        )
        self.server.register_endpoint(
            "/server/scan_camera/scans", RequestType.GET,
            self._handle_scans,
        )
        self.server.register_endpoint(
            "/server/scan_camera/scan", RequestType.GET,
            self._handle_scan,
        )
        # Register the scans folder after components are up, so file_manager
        # exists. Failing to register must not take Moonraker down.
        self.server.register_event_handler(
            "server:klippy_identified", self._register_dir
        )

    def _register_dir(self) -> None:
        try:
            fm = self.server.lookup_component("file_manager")
            fm.register_directory("scans", self.scan_dir, full_access=True)
            logging.info("scan_camera: registered scans root at %s",
                         self.scan_dir)
        except Exception:
            logging.exception(
                "scan_camera: could not register scans directory"
            )

    def _tail(self, n: int = 40) -> str:
        try:
            with open(self.log_path, "r", errors="replace") as f:
                return "".join(f.readlines()[-n:])
        except OSError:
            return ""

    async def _handle_status(self, web_request: WebRequest) -> Dict[str, Any]:
        eventloop = self.server.get_event_loop()
        tail = await eventloop.run_in_thread(self._tail)
        return {"scan_dir": self.scan_dir, "log_path": self.log_path,
                "log_tail": tail}

    async def _handle_scans(self, web_request: WebRequest) -> Dict[str, Any]:
        eventloop = self.server.get_event_loop()
        scans = await eventloop.run_in_thread(list_scans, self.scan_dir)
        return {"scan_dir": self.scan_dir, "scans": scans}

    async def _handle_scan(self, web_request: WebRequest) -> Dict[str, Any]:
        name = web_request.get_str("name")
        folder = os.path.join(self.scan_dir, name)
        if (
            not name
            or name != os.path.basename(name)
            or name[0] in "_."
            or not os.path.isdir(folder)
        ):
            raise ServerError("Unknown scan '%s'" % (name,), 404)
        eventloop = self.server.get_event_loop()
        summary = await eventloop.run_in_thread(describe_scan, folder)
        meta = _read_json(os.path.join(folder, "scan.json"))
        return {"summary": summary, "metadata": meta}


def load_component(config: ConfigHelper) -> ScanCamera:
    return ScanCamera(config)
