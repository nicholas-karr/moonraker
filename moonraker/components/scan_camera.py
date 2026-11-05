# Moonraker side of the AD246S scan camera.
#
# Scans are initiated from Klipper (the [scan_camera] extra's SCAN_* G-codes,
# wrapped as Mainsail macro buttons), and live monitoring is crowsnest's
# [cam 3]. This component adds the host-side pieces that need Moonraker:
#   * registers the scans output directory as a file-manager root so the scan
#     folders (frames.csv, focus.csv, best.jpg, tiles) are listable and
#     downloadable through the standard /server/files API (and the Mainsail
#     fork's scan panel),
#   * a /server/scan_camera/status endpoint returning the worker log tail.
#
# It deliberately does NOT launch scans itself - that lives in Klipper so the
# worker can drive G1 moves back through the API socket without racing a second
# initiator.
#
# Copyright (C) 2026 Nicholas Karr
#
# This file may be distributed under the terms of the GNU GPLv3 license
from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any, Dict

from ..common import RequestType

if TYPE_CHECKING:
    from ..confighelper import ConfigHelper
    from ..common import WebRequest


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
            logging.exception("scan_camera: could not register scans directory")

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


def load_component(config: ConfigHelper) -> ScanCamera:
    return ScanCamera(config)
