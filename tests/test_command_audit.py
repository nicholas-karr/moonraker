from __future__ import annotations
import logging
import os
import socket
import pytest
from moonraker.utils import command_audit


class TestIsCommand:
    @pytest.mark.parametrize("path", [
        "/printer/gcode/script", "/printer/restart", "/printer/firmware_restart",
        "/printer/emergency_stop", "/printer/print/start", "/machine/reboot",
        "/machine/services/restart", "/server/restart",
    ])
    def test_commands(self, path):
        assert command_audit.is_command(path)

    @pytest.mark.parametrize("path", [
        "/printer/objects/query", "/server/info", "/printer/info",
        "/server/files/list", "/printer/query_endstops/status",
    ])
    def test_reads(self, path):
        assert not command_audit.is_command(path)


class TestLocalPeer:
    def test_owner_of_a_loopback_client_is_found(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        server_port = server.getsockname()[1]
        client = socket.create_connection(("127.0.0.1", server_port))
        accepted, _ = server.accept()
        try:
            peer_port = client.getsockname()[1]
            text = command_audit.describe_local_peer(peer_port, server_port)
            assert f"uid={os.getuid()}" in text
            assert f"pid={os.getpid()}" in text
            assert f"({os.getpid()})" in text            # the chain starts with this process
        finally:
            accepted.close()
            client.close()
            server.close()

    def test_unknown_connection(self):
        assert command_audit.describe_local_peer(1, 2) == "socket not found"


class _Sock:
    def getpeername(self):
        return ("127.0.0.1", 54321)

    def getsockname(self):
        return ("127.0.0.1", 7125)


class _Request:
    remote_ip = "127.0.0.1"
    headers = {"User-Agent": "curl/8.0", "X-Forwarded-For": "192.168.1.9"}

    class connection:
        class stream:
            socket = _Sock()


class TestDescribe:
    def test_request_names_the_client(self):
        text = command_audit.describe_request(_Request())
        assert "peer=127.0.0.1:54321" in text
        assert "X-Forwarded-For=192.168.1.9" in text
        assert "agent='curl/8.0'" in text

    def test_transport_without_a_connection_is_a_component(self):
        class Internal:
            pass
        assert "no connection" in command_audit.describe_transport(Internal())

    def test_websocket_shows_id_and_identity(self):
        class Socket:
            uid = 140
            client_data = {"name": "mainsail", "version": "2.9", "type": "web"}
            request = _Request()
        text = command_audit.describe_transport(Socket())
        assert "id=140" in text and "client=mainsail/2.9/web" in text and "X-Forwarded-For=192.168.1.9" in text


class TestAudit:
    def test_gcode_script_is_logged_with_its_sender(self, caplog):
        with caplog.at_level(logging.INFO, logger="command_audit"):
            command_audit.audit("/printer/gcode/script", {"script": "G90\nG0 X30 Y120 F6000\nM400"}, "http peer=127.0.0.1:1")
        assert "COMMAND /printer/gcode/script G90 | G0 X30 Y120 F6000 | M400 FROM http peer=127.0.0.1:1" in caplog.text

    def test_long_scripts_are_cut(self, caplog):
        with caplog.at_level(logging.INFO, logger="command_audit"):
            command_audit.audit("/printer/gcode/script", {"script": "G1 X1\n" * 400}, "x")
        assert "..." in caplog.text and len(caplog.text) < 1000

    def test_other_commands_show_their_arguments(self, caplog):
        with caplog.at_level(logging.INFO, logger="command_audit"):
            command_audit.audit("/printer/firmware_restart", {}, "http peer=127.0.0.1:2")
        assert "COMMAND /printer/firmware_restart {} FROM http peer=127.0.0.1:2" in caplog.text

    def test_a_failure_to_describe_never_stops_the_request(self, caplog):
        class Bad:
            def get(self, *a):
                raise RuntimeError("no")
        command_audit.audit("/printer/gcode/script", Bad(), "x")        # must not raise
