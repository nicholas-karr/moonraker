# Audit log for the requests that change what the printer does
#
# Every client of the API on this machine reaches Moonraker from 127.0.0.1
# (scripts, the other tools on the host, and the web interface through nginx), so
# the address alone does not say who sent a command. For the requests that move,
# restart or stop the printer this logs one line to moonraker.log with what the
# connection says about itself: the address and port, the User-Agent and the
# address nginx forwarded, a websocket's id and the name it identified with, and
# for a client on this host the user and the process (and its parents) that owns
# the socket, found through /proc. The script of a gcode request is included.
from __future__ import annotations
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

audit_log = logging.getLogger("command_audit")

# http paths of the requests that are audited
COMMAND_PATHS = (
    "/printer/gcode/script",
    "/printer/restart",
    "/printer/firmware_restart",
    "/printer/emergency_stop",
    "/printer/print/start",
    "/printer/print/pause",
    "/printer/print/resume",
    "/printer/print/cancel",
    "/machine/reboot",
    "/machine/shutdown",
    "/server/restart",
)
COMMAND_PREFIXES = ("/machine/services/",)
MAX_ARGS_CHARS = 600


def is_command(http_path: str) -> bool:
    return http_path in COMMAND_PATHS or http_path.startswith(COMMAND_PREFIXES)


def _tcp_socket(local_port: int, remote_port: int) -> Optional[Tuple[int, int]]:
    """(uid, inode) of the TCP socket on this host bound to local_port and
    connected to remote_port, or None"""
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(path) as f:
                rows = f.read().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            fields = row.split()
            if len(fields) < 10:
                continue
            try:
                lport = int(fields[1].rsplit(":", 1)[1], 16)
                rport = int(fields[2].rsplit(":", 1)[1], 16)
                if lport == local_port and rport == remote_port:
                    return int(fields[7]), int(fields[9])
            except ValueError:
                continue
    return None


def _owner_pid(inode: int) -> Optional[int]:
    """the process that holds the socket with this inode, if it can be seen (the
    same user's, or all of them when running as root)"""
    target = f"socket:[{inode}]"
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        fd_dir = f"/proc/{entry}/fd"
        try:
            for fd in os.listdir(fd_dir):
                try:
                    if os.readlink(f"{fd_dir}/{fd}") == target:
                        return int(entry)
                except OSError:
                    continue
        except OSError:
            continue
    return None


def _proc_chain(pid: int, depth: int = 5) -> str:
    """'curl(123) < bash(120) < claude(77)': the process and its parents"""
    names: List[str] = []
    while pid > 1 and len(names) < depth:
        try:
            with open(f"/proc/{pid}/stat") as f:
                stat = f.read()
        except OSError:
            break
        match = re.match(r"\d+ \((.*)\) \S+ (\d+)", stat)
        if match is None:
            break
        names.append(f"{match.group(1)}({pid})")
        pid = int(match.group(2))
    return " < ".join(names)


def _cmdline(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            raw = f.read().replace(b"\0", b" ")
        return raw.decode(errors="replace").strip()[:160]
    except OSError:
        return ""


def describe_local_peer(peer_port: int, server_port: int) -> str:
    """who owns the client end of a connection from this host: its user and,
    where visible, process"""
    found = _tcp_socket(peer_port, server_port)
    if found is None:
        return "socket not found"
    uid, inode = found
    pid = _owner_pid(inode)
    if pid is None:
        return (
            f"uid={uid} (process not visible to Moonraker: another user's, "
            "e.g. a sudo'ed tool)"
        )
    return f"uid={uid} pid={pid} {_proc_chain(pid)} cmd={_cmdline(pid)!r}"


def describe_request(request: Any) -> str:
    """what a tornado HTTPServerRequest says about its client"""
    parts: List[str] = []
    headers = request.headers
    ip = request.remote_ip or "?"
    peer_port: Optional[int] = None
    server_port: Optional[int] = None
    try:
        sock = request.connection.stream.socket
        peer_port = sock.getpeername()[1]
        server_port = sock.getsockname()[1]
    except (AttributeError, OSError, IndexError):
        pass
    parts.append(f"peer={ip}" + (f":{peer_port}" if peer_port else ""))
    for name in ("X-Forwarded-For", "X-Real-Ip"):
        if name in headers:
            parts.append(f"{name}={headers[name]}")
    agent = headers.get("User-Agent")
    if agent:
        parts.append(f"agent={agent[:100]!r}")
    for name in ("Origin", "Referer"):
        if name in headers:
            parts.append(f"{name}={headers[name][:80]}")
    if ip in ("127.0.0.1", "::1") and peer_port and server_port:
        parts.append(describe_local_peer(peer_port, server_port))
    return " ".join(parts)


def describe_transport(transport: Any) -> str:
    """what a JSON-RPC transport says about its client: a websocket's id and
    identity, and its connection"""
    parts: List[str] = [type(transport).__name__]
    uid = getattr(transport, "uid", None)
    if uid is not None:
        parts.append(f"id={uid}")
    data: Dict[str, str] = getattr(transport, "client_data", None) or {}
    if data:
        ident = "/".join(str(data.get(k, "")) for k in ("name", "version", "type"))
        parts.append(f"client={ident}")
    request = getattr(transport, "request", None)
    if request is not None:
        parts.append(describe_request(request))
    else:
        parts.append("(no connection: a component of Moonraker itself)")
    return " ".join(parts)


def audit(http_path: str, args: Dict[str, Any], who: str) -> None:
    """log one audited request (the caller has checked is_command); never raises"""
    try:
        if http_path == "/printer/gcode/script":
            body = str(args.get("script", "")).replace("\n", " | ")
        else:
            body = str(args)
        if len(body) > MAX_ARGS_CHARS:
            body = body[:MAX_ARGS_CHARS] + "..."
        audit_log.info(f"COMMAND {http_path} {body} FROM {who}")
    except Exception:
        logging.exception("command audit failed")
