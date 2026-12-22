#!/usr/bin/env python3
"""Akita Courier for MeshCore sends and receives files through companion radios."""

import tempfile
import atexit
import asyncio
import logging
import os
import zipfile
import argparse
import json
import time
import struct
import signal
import sys
import hashlib
import inspect
import math
from contextlib import contextmanager

import courier_protocol
from mesh_transport import (
    MESHCORE_MAX_BINARY_CHUNK,
    encode_mesh_message,
    is_command_error,
    parse_inbound_event,
    peer_matches,
    resolve_destination,
    sanitize_filename,
    sender_is_allowed,
)

__version__ = "1.0.0"
PRODUCT_NAME = "Akita Courier for MeshCore"

# -----------------------------------------------------------------------------
# Dependency Validation
# -----------------------------------------------------------------------------


def check_dependency(module_name, pip_name):
    try:
        __import__(module_name)
    except ImportError:
        print(f"CRITICAL ERROR: '{module_name}' library not found.")
        print(f"Please install it: pip install {pip_name}")
        sys.exit(1)


# Attempt to import MeshCore; allow module import even if the dependency
# is not installed so tests and documentation can be generated.  If missing
# the concrete `_connect_mesh` call will fail at runtime with a clear error.
try:
    from meshcore import MeshCore, EventType
except Exception:
    MeshCore = None

    class EventType:
        CONTACT_MSG_RECV = "contact_msg_recv"
        ERROR = "error"


# global list for any temp zips created by any instance; cleaned at exit
_temp_zip_files = []


def _cleanup_temp_zips():
    for fp in list(_temp_zip_files):
        try:
            if os.path.exists(fp):
                os.remove(fp)
        except Exception:
            pass


atexit.register(_cleanup_temp_zips)


@contextmanager
def _temporary_zip(cleanup):
    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as temp:
        path = temp.name
    if cleanup:
        _temp_zip_files.append(path)
    try:
        yield path
    finally:
        if cleanup:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except OSError as e:
                logging.warning("Cannot remove temporary ZIP %s: %s", path, e)
            if not os.path.lexists(path):
                _temp_zip_files.remove(path)


class UnsafeZipError(Exception):
    """Raised when a zip archive contains unsafe member paths (ZipSlip)."""


# Optional: TQDM for progress bars
try:
    from tqdm.asyncio import tqdm
    TQDM_AVAILABLE = True
except Exception:
    TQDM_AVAILABLE = False
    try:
        print(
            "Suggestion: Install 'tqdm' for progress bars (pip install tqdm)",
            file=sys.stderr)
    except Exception:
        pass

# -----------------------------------------------------------------------------
# Configuration & Constants
# -----------------------------------------------------------------------------
CONFIG_FILE = "akita_courier_meshcore_config.json"
LEGACY_CONFIG_FILE = "akita_zmodem_meshcore_config.json"
MAX_PROTOCOL_CHUNK_SIZE = 4096
APP_PORT_HEADER_FORMAT = "!H"
APP_PORT_HEADER_SIZE = struct.calcsize(APP_PORT_HEADER_FORMAT)
MIN_MESH_PACKET_CHUNK_SIZE = APP_PORT_HEADER_SIZE + 16
DEFAULT_INCOMING_DIR = "incoming"
DEFAULT_MAX_FILE_SIZE_BYTES = 1048576
CONTROL_TIMEOUT_S = 5
DEFAULT_CONFIG = {
    "courier_app_port": 2001,
    # Internal protocol data block size. Mesh packets are still fragmented
    # further according to "mesh_packet_chunk_size".
    "chunk_size": 256,
    # Binary size per mesh text message, including the 2-byte app-port
    # header, before AZM1/base64 encoding. Must fit a MeshCore TXT_MSG.
    "mesh_packet_chunk_size": MESHCORE_MAX_BINARY_CHUNK,
    "timeout": 120,                # Extended timeout for slow links
    "retransmit_timeout_s": 8,
    "mesh_connection_type": "serial",
    "mesh_serial_port": "/dev/ttyUSB0",
    "mesh_serial_baud": 115200,
    "mesh_tcp_host": "127.0.0.1",
    "mesh_tcp_port": 4403,
    "tx_delay_ms": 150,            # Throttle to prevent radio saturation
    "min_tx_delay_ms": 50,
    "allow_unsafe_tx_delay": False,
    "max_consecutive_send_failures": 5,
    "max_inbound_queue": 128,
    "max_file_size_bytes": DEFAULT_MAX_FILE_SIZE_BYTES,
    "auto_receive": True,
    "incoming_dir": DEFAULT_INCOMING_DIR,
    "allowed_senders": [],
    "control_host": "127.0.0.1",
    "control_port": 8765
}

# -----------------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------------


def load_config(config_file: str = None, *, strict=False):
    """Return configuration dictionary from the given JSON file.

    A missing file is created with defaults. The application uses strict
    mode so invalid JSON cannot silently disable a sender allowlist.
    """
    if config_file is None:
        config_file = CONFIG_FILE
        # Keep existing radio settings and sender restrictions on upgrade.
        legacy = os.path.join(os.path.dirname(CONFIG_FILE), LEGACY_CONFIG_FILE)
        if not os.path.lexists(config_file) and os.path.lexists(legacy):
            config_file = legacy
            logging.info("Using existing configuration %s", legacy)

    try:
        with open(config_file, "r", encoding="utf-8") as f:
            loaded = json.load(f)
            if not isinstance(loaded, dict):
                raise ValueError("Configuration must be a JSON object")
            if "zmodem_app_port" in loaded:
                loaded.setdefault("courier_app_port", loaded.pop("zmodem_app_port"))
            cfg = DEFAULT_CONFIG.copy()
            cfg.update(loaded)
            return cfg
    except FileNotFoundError:
        try:
            with open(config_file, "x", encoding="utf-8") as f:
                json.dump(DEFAULT_CONFIG, f, indent=4)
        except OSError as e:
            if strict:
                raise ValueError(f"Cannot create configuration file {config_file}: {e}") from e
        return DEFAULT_CONFIG.copy()
    except json.JSONDecodeError as e:
        if strict:
            raise ValueError(f"Invalid JSON in {config_file}: {e}") from e
        logging.error(
            "Invalid JSON in %s: %s; using defaults (file not overwritten)",
            config_file,
            e)
        return DEFAULT_CONFIG.copy()


# The constants below are populated lazily from the first instance so that
# CLI overrides (and alternate config file paths) work correctly.  They remain
# here primarily for backward compatibility with external code or tests that
# import them directly.
config_data = None
COURIER_APP_PORT = None
MESH_PACKET_CHUNK_SIZE = None
TIMEOUT = None
TX_DELAY_S = None


def calculate_md5(filepath):
    """Calculates MD5 checksum of a file for integrity verification.

    This is a blocking operation and should generally be executed in a
    background thread (e.g. via ``asyncio.to_thread``) when called from an
    async context.
    """
    hash_md5 = hashlib.md5()
    with open(filepath, "rb") as f:
        for chunk in iter(lambda: f.read(4096), b""):
            hash_md5.update(chunk)
    return hash_md5.hexdigest()


def _zip_directory(path, zip_name, max_total_bytes):
    def walk_error(error):
        # os.walk silently skips unreadable subdirectories by default.
        raise error

    with zipfile.ZipFile(zip_name, "w", zipfile.ZIP_DEFLATED) as archive:
        total_bytes = 0
        for root, dirs, files in os.walk(path, onerror=walk_error):
            dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
            for directory in dirs:
                entry = os.path.join(root, directory)
                archive.write(entry, os.path.relpath(entry, path))
            for file in files:
                entry = os.path.join(root, file)
                if os.path.islink(entry) or os.path.samefile(entry, zip_name):
                    continue
                if not os.path.isfile(entry):
                    raise ValueError(f"Cannot archive non-regular file: {entry}")
                total_bytes += os.path.getsize(entry)
                if max_total_bytes and total_bytes > max_total_bytes:
                    raise ValueError("Directory exceeds max_file_size_bytes uncompressed")
                archive.write(entry, os.path.relpath(entry, path))


def _safe_extract_zip(
        zip_path, extract_to, overwrite=True, max_total_bytes=None):
    """Safely extract a zip file into `extract_to` preventing ZipSlip.

    Check paths, sizes, collisions and CRCs before opening any output file.
    """
    with zipfile.ZipFile(zip_path, 'r') as z:
        members = []
        destinations = set()
        advertised = 0
        abs_base = os.path.realpath(extract_to)
        for info in z.infolist():
            member = info.filename
            normalized = os.path.normpath(member)
            if normalized == '..' or normalized.startswith('..' + os.sep) or os.path.isabs(normalized):
                raise UnsafeZipError(f"Unsafe path in zip archive: {member}")
            dest_path = os.path.join(extract_to, normalized)
            abs_dest = os.path.realpath(dest_path)
            if os.path.commonpath((abs_base, abs_dest)) != abs_base:
                raise UnsafeZipError(
                    f"Zip would extract outside target: {member}")
            if os.path.normcase(abs_dest) in destinations:
                raise UnsafeZipError(f"Duplicate path in zip archive: {member}")
            destinations.add(os.path.normcase(abs_dest))
            if not overwrite and not (member.endswith('/') or info.is_dir()):
                if os.path.lexists(abs_dest):
                    raise FileExistsError(
                        f"Zip member would overwrite existing file: {member}")
            advertised += max(info.file_size, 0)
            if max_total_bytes and advertised > max_total_bytes:
                raise UnsafeZipError(
                    "Zip uncompressed size exceeds max_file_size_bytes")
            members.append((info, member, abs_dest))

        damaged = z.testzip()
        if damaged is not None:
            raise zipfile.BadZipFile(f"Damaged file in zip archive: {damaged}")

        written = 0
        for info, member, abs_dest in members:
            # Ensure directory exists
            parent = os.path.dirname(abs_dest)
            if parent and not os.path.exists(parent):
                os.makedirs(parent, exist_ok=True)
            # If this is a directory entry, skip file write
            if member.endswith('/') or info.is_dir():
                os.makedirs(abs_dest, exist_ok=True)
                continue
            # Stream extract member content to avoid large memory use
            with z.open(info, 'r') as src, open(abs_dest, 'wb' if overwrite else 'xb') as dst:
                for chunk in iter(lambda: src.read(8192), b''):
                    written += len(chunk)
                    if max_total_bytes and written > max_total_bytes:
                        raise UnsafeZipError(
                            "Zip uncompressed size exceeds "
                            "max_file_size_bytes")
                    dst.write(chunk)

# -----------------------------------------------------------------------------
# Core Class
# -----------------------------------------------------------------------------


class AkitaCourierMeshCore:
    def __init__(self, cli_config_overrides=None, config_file: str = None):
        self.mesh = None
        self.transfers = {}
        self.transfer_id_counter = 0
        self.running = True
        self._mesh_receive_queue = None
        self._control_server = None
        self._start_buffers = {}
        self._completed_receivers = {}
        self._transfer_results = {}
        self._send_lock = asyncio.Lock()
        self._supports_attempt = False
        self._message_second = None
        self._message_attempts = {}
        base = load_config(config_file, strict=True)
        self.app_config = base.copy()
        if cli_config_overrides:
            self.app_config.update(cli_config_overrides)
        self._validate_config()
        self._mesh_receive_queue = asyncio.Queue(
            maxsize=self.app_config.get(
                "max_inbound_queue",
                DEFAULT_CONFIG["max_inbound_queue"]))

        # compute frequently-used values once per instance
        self.courier_app_port = self.app_config.get(
            "courier_app_port", DEFAULT_CONFIG["courier_app_port"])
        self.mesh_packet_chunk_size = self.app_config.get(
            "mesh_packet_chunk_size", DEFAULT_CONFIG["mesh_packet_chunk_size"])
        self.timeout = self.app_config.get(
            "timeout", DEFAULT_CONFIG["timeout"])
        self.tx_delay_s = self.app_config.get(
            "tx_delay_ms", DEFAULT_CONFIG["tx_delay_ms"]) / 1000.0
        self.max_consecutive_send_failures = self.app_config.get(
            "max_consecutive_send_failures",
            DEFAULT_CONFIG["max_consecutive_send_failures"])
        self.max_file_size_bytes = self.app_config.get(
            "max_file_size_bytes", DEFAULT_CONFIG["max_file_size_bytes"])
        self.retransmit_timeout_s = self.app_config.get(
            "retransmit_timeout_s", DEFAULT_CONFIG["retransmit_timeout_s"])
        self.auto_receive = self.app_config.get(
            "auto_receive", DEFAULT_CONFIG["auto_receive"])
        self.incoming_dir = self.app_config.get(
            "incoming_dir", DEFAULT_CONFIG["incoming_dir"])
        self.allowed_senders = list(
            self.app_config.get(
                "allowed_senders", DEFAULT_CONFIG["allowed_senders"]) or [])

        # update module globals so tests relying on them remain valid
        global config_data, COURIER_APP_PORT, MESH_PACKET_CHUNK_SIZE, TIMEOUT, TX_DELAY_S
        config_data = base
        COURIER_APP_PORT = self.courier_app_port
        MESH_PACKET_CHUNK_SIZE = self.mesh_packet_chunk_size
        TIMEOUT = self.timeout
        TX_DELAY_S = self.tx_delay_s

    def generate_transfer_id(self):
        self.transfer_id_counter += 1
        return self.transfer_id_counter

    def _require_type(self, key, typ):
        val = self.app_config.get(key)
        if val is None or isinstance(val, bool) or not isinstance(val, typ):
            raise ValueError(
                f"Configuration key '{key}' must be {typ}, got {type(val)}")
        return val

    def _validate_config(self):
        positives = (
            "chunk_size",
            "mesh_packet_chunk_size",
            "timeout",
            "retransmit_timeout_s",
            "max_consecutive_send_failures",
            "max_inbound_queue",
        )
        non_negatives = (
            "tx_delay_ms",
            "min_tx_delay_ms",
            "max_file_size_bytes",
        )
        fields = [
            ("courier_app_port", int),
            ("chunk_size", int),
            ("mesh_packet_chunk_size", int),
            ("timeout", (int, float)),
            ("retransmit_timeout_s", (int, float)),
            ("mesh_serial_baud", int),
            ("mesh_tcp_port", int),
            ("tx_delay_ms", (int, float)),
            ("min_tx_delay_ms", (int, float)),
            ("max_consecutive_send_failures", int),
            ("max_inbound_queue", int),
            ("max_file_size_bytes", int),
            ("control_port", int),
        ]
        for key, typ in fields:
            val = self._require_type(key, typ)
            if isinstance(val, float) and not math.isfinite(val):
                raise ValueError(f"{key} must be finite")
            if key in positives and val <= 0:
                raise ValueError(f"{key} must be positive")
            if key in non_negatives and val < 0:
                raise ValueError(f"{key} must be zero or positive")

        app_port = self.app_config.get("courier_app_port")
        if app_port is not None and not 0 <= app_port <= 65535:
            raise ValueError("courier_app_port must be between 0 and 65535")

        tcp_port = self.app_config.get("mesh_tcp_port")
        if tcp_port is not None and not 1 <= tcp_port <= 65535:
            raise ValueError("mesh_tcp_port must be between 1 and 65535")

        control_port = self.app_config.get("control_port")
        if control_port is not None and not 0 <= control_port <= 65535:
            raise ValueError("control_port must be between 0 and 65535")

        for key in ("control_host", "mesh_tcp_host", "mesh_serial_port", "incoming_dir"):
            value = self._require_type(key, str)
            if not value.strip() or "\x00" in value:
                raise ValueError(f"{key} must be a non-empty string without NUL characters")

        conn_type = self.app_config.get("mesh_connection_type")
        if conn_type not in ("serial", "tcp"):
            raise ValueError("mesh_connection_type must be 'serial' or 'tcp'")

        if self.app_config.get("mesh_serial_baud", 1) <= 0:
            raise ValueError("mesh_serial_baud must be positive")

        protocol_chunk_size = self.app_config.get("chunk_size")
        if protocol_chunk_size is not None:
            if protocol_chunk_size > MAX_PROTOCOL_CHUNK_SIZE:
                raise ValueError(
                    f"chunk_size must be <= {MAX_PROTOCOL_CHUNK_SIZE}")

        mesh_chunk_size = self.app_config.get("mesh_packet_chunk_size")
        if mesh_chunk_size is not None:
            if mesh_chunk_size < MIN_MESH_PACKET_CHUNK_SIZE:
                raise ValueError(
                    f"mesh_packet_chunk_size must be >= "
                    f"{MIN_MESH_PACKET_CHUNK_SIZE}")
            if mesh_chunk_size > MESHCORE_MAX_BINARY_CHUNK:
                logging.warning(
                    "mesh_packet_chunk_size %s exceeds the encoded MeshCore "
                    "limit %s; clamping",
                    mesh_chunk_size,
                    MESHCORE_MAX_BINARY_CHUNK)
                self.app_config["mesh_packet_chunk_size"] = (
                    MESHCORE_MAX_BINARY_CHUNK)

        allow_unsafe_tx_delay = self.app_config.get(
            "allow_unsafe_tx_delay", False)
        if not isinstance(allow_unsafe_tx_delay, bool):
            raise ValueError("allow_unsafe_tx_delay must be a boolean")
        auto_receive = self.app_config.get("auto_receive", True)
        if not isinstance(auto_receive, bool):
            raise ValueError("auto_receive must be a boolean")

        allowed = self.app_config.get("allowed_senders", [])
        if not isinstance(allowed, list) or not all(
                isinstance(item, str) and item.strip().lstrip("!") for item in allowed):
            raise ValueError("allowed_senders must be a list of non-empty strings")

        tx_delay_ms = self.app_config.get(
            "tx_delay_ms", DEFAULT_CONFIG["tx_delay_ms"])
        min_tx_delay_ms = self.app_config.get(
            "min_tx_delay_ms", DEFAULT_CONFIG["min_tx_delay_ms"])
        if tx_delay_ms < min_tx_delay_ms and not allow_unsafe_tx_delay:
            raise ValueError(
                "tx_delay_ms must be >= min_tx_delay_ms unless "
                "allow_unsafe_tx_delay is true")

    def _transfer_summary(self, tid, transfer):
        now = time.time()
        total = transfer.get("total")
        byte_count = transfer.get("bytes", 0)
        progress = None
        if total:
            progress = min(1.0, byte_count / total)
        return {
            "id": tid,
            "state": transfer.get("state"),
            "file": transfer.get("file"),
            "dest": transfer.get("dest"),
            "bytes": byte_count,
            "total": total,
            "progress": progress,
            "started_at": transfer.get("start"),
            "last_activity": transfer.get("last_act"),
            "elapsed_seconds": now - transfer.get("start", now),
            "idle_seconds": now - transfer.get("last_act", now),
        }

    def get_status(self, tid=None):
        if tid is not None:
            transfer = self.transfers.get(tid)
            if not transfer:
                return {"ok": False, "error": f"transfer {tid} not found"}
            return {"ok": True, "transfer": self._transfer_summary(tid, transfer)}
        transfers = [
            self._transfer_summary(tid, transfer)
            for tid, transfer in sorted(self.transfers.items())
        ]
        return {"ok": True, "transfers": transfers}

    def _looks_like_start_frame(self, data):
        if len(data) < 7:
            return False
        frame_len = struct.unpack("!I", data[:4])[0]
        if frame_len > courier_protocol.MAX_FRAME_PAYLOAD:
            return False
        if data[4:5] != b"S":
            return False
        name_len = struct.unpack("!H", data[5:7])[0]
        return frame_len == 1 + 2 + name_len + 8

    async def start_control_server(self):
        host = self.app_config.get("control_host", DEFAULT_CONFIG["control_host"])
        port = self.app_config.get("control_port", DEFAULT_CONFIG["control_port"])
        try:
            self._control_server = await asyncio.start_server(
                self._handle_control_client,
                host,
                port,
            )
        except OSError as e:
            logging.warning(f"Control server unavailable on {host}:{port}: {e}")
            return False
        sockets = self._control_server.sockets or []
        bound = ", ".join(
            f"{sock.getsockname()[0]}:{sock.getsockname()[1]}"
            for sock in sockets)
        logging.info(f"Control server listening on {bound}")
        return True

    async def _handle_control_client(self, reader, writer):
        try:
            raw = await asyncio.wait_for(reader.readline(), CONTROL_TIMEOUT_S)
            request = json.loads(raw.decode("utf-8"))
            command = request.get("command")
            tid = request.get("id")
            if tid is not None:
                if not str(tid).isdecimal():
                    raise ValueError("Invalid transfer id")
                tid = int(tid)

            if command == "status":
                response = self.get_status(tid)
            elif command == "cancel":
                if tid is None:
                    response = {
                        "ok": False,
                        "error": "cancel requires a transfer id"}
                else:
                    response = {"ok": self.cancel_transfer(tid)}
                    if not response["ok"]:
                        response["error"] = f"transfer {tid} not found"
            else:
                response = {"ok": False, "error": f"unknown command: {command}"}
        except asyncio.TimeoutError:
            response = {"ok": False, "error": "control request timed out"}
        except Exception as e:
            response = {"ok": False, "error": str(e)}
        try:
            writer.write(
                (json.dumps(response, default=str) + "\n").encode("utf-8"))
            await asyncio.wait_for(writer.drain(), CONTROL_TIMEOUT_S)
        except (OSError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def _connect_mesh(self):
        conn_type = self.app_config.get("mesh_connection_type", "serial")
        # Fail fast with a clear exception when the meshcore Python client
        # is not available. The module import is optional for documentation
        # and testing, but actual operation requires the client.
        if MeshCore is None:
            raise RuntimeError(
                "MeshCore Python client is not installed; install via 'pip install meshcore' "
                "or provide a compatible library.")
        try:
            if conn_type == "serial":
                port = self.app_config.get("mesh_serial_port")
                baud = self.app_config.get("mesh_serial_baud")
                logging.info("Connecting to %s at %s baud", port, baud)
                self.mesh = await MeshCore.create_serial(
                    port, baudrate=baud, auto_reconnect=True)
            elif conn_type == "tcp":
                host = self.app_config.get("mesh_tcp_host")
                port = self.app_config.get("mesh_tcp_port")
                logging.info("Connecting to %s:%s over TCP", host, port)
                self.mesh = await MeshCore.create_tcp(
                    host, port, auto_reconnect=True)

            if self.mesh:
                logging.info("Connected to the MeshCore companion.")
                send_msg = getattr(getattr(self.mesh, "commands", None), "send_msg", None)
                self._supports_attempt = bool(
                    send_msg and {"timestamp", "attempt"} <= inspect.signature(send_msg).parameters.keys())
                self.mesh.subscribe(
                    EventType.CONTACT_MSG_RECV,
                    self._on_mesh_message)
                self.mesh.subscribe(EventType.ERROR, self._on_mesh_error)
                # MeshCore 2.3.7 connects with an empty contact cache.
                # Populate it before resolving destinations or accepting files.
                ensure_contacts = getattr(self.mesh, "ensure_contacts", None)
                if callable(ensure_contacts):
                    await ensure_contacts()
                start_fetch = getattr(
                    self.mesh, "start_auto_message_fetching", None)
                if callable(start_fetch):
                    await start_fetch()
                return True
        except Exception as e:
            logging.error(f"Connection Failed: {e}")
            await self.stop()
        return False

    async def _on_mesh_message(self, event):
        try:
            parsed = parse_inbound_event(event)
            if not parsed:
                return
            try:
                self._mesh_receive_queue.put_nowait(parsed)
            except asyncio.QueueFull:
                logging.warning(
                    "Inbound mesh queue full; dropping packet from %s",
                    parsed["source"])
        except Exception as e:
            logging.error(f"Msg Parse Error: {e}")

    async def _on_mesh_error(self, event):
        msg = event.payload if hasattr(event, 'payload') else event
        logging.warning(f"Mesh Error: {msg}")

    # -------------------------------------------------------------------------
    # Send Logic
    # -------------------------------------------------------------------------
    async def _mesh_send(self, dest, chunk: bytes):
        message = encode_mesh_message(chunk)
        options = {}
        if self._supports_attempt:
            # Equal binary fragments within one second produce identical
            # packets. Give each occurrence a distinct companion attempt byte.
            if self._message_attempts.get(message, 0) > 255 and self._message_second == int(time.time()):
                await asyncio.sleep(1)
            second = int(time.time())
            if second != self._message_second:
                self._message_attempts.clear()
                self._message_second = second
            attempt = self._message_attempts.get(message, 0)
            self._message_attempts[message] = attempt + 1
            options = {"timestamp": second, "attempt": attempt}
        result = await self.mesh.commands.send_msg(dest, message, **options)
        if is_command_error(result, EventType.ERROR):
            reason = getattr(result, "payload", result)
            raise RuntimeError(f"send_msg failed: {reason}")

    async def _send_packet_chunks(self, dest, packet: bytes):
        # Keep fragments from concurrent transfers and replies together.
        async with self._send_lock:
            await self._send_packet_chunks_locked(dest, packet)

    async def _send_packet_chunks_locked(self, dest, packet):
        header = struct.pack(APP_PORT_HEADER_FORMAT, self.courier_app_port)
        remaining = packet
        max_payload = self.mesh_packet_chunk_size - len(header)
        if max_payload <= 0:
            raise ValueError("mesh_packet_chunk_size is too small")
        while remaining:
            piece = remaining[:max_payload]
            remaining = remaining[len(piece):]
            await self._mesh_send(dest, header + piece)
            await asyncio.sleep(self.tx_delay_s)

    async def send_file(self, dest_node, filepath, cli_event=None):
        sync_f = None
        try:
            if not self.mesh or not self.running:
                raise RuntimeError("Mesh is not connected")
            if not isinstance(dest_node, str) or not dest_node.strip().lstrip("!"):
                raise ValueError(f"Invalid destination node: {dest_node}")
            if not os.path.isfile(filepath):
                raise ValueError(f"Not a regular file: {filepath}")
            dest_node = dest_node.strip()
            dest = resolve_destination(self.mesh, dest_node)
            if isinstance(dest, str) and callable(getattr(self.mesh, "ensure_contacts", None)):
                # The companion command takes a six-byte hex prefix or a contact.
                if len(dest) < 12 or len(dest) % 2 or not all(c in "0123456789abcdefABCDEF" for c in dest):
                    raise ValueError(f"Unknown MeshCore contact: {dest_node}")
            sync_f = await asyncio.to_thread(open, filepath, "rb")
            fsize = os.fstat(sync_f.fileno()).st_size
            if self.max_file_size_bytes and fsize > self.max_file_size_bytes:
                raise ValueError(f"File too large: {fsize:,} bytes exceeds max_file_size_bytes")
            checksum = await asyncio.to_thread(calculate_md5, filepath)
            sender = await asyncio.to_thread(courier_protocol.Sender, sync_f, self.app_config["chunk_size"])
            if getattr(sender, "filesize", fsize) != fsize:
                raise ValueError("File size changed while preparing transfer")
            peer = dest.get("public_key", dest_node) if isinstance(dest, dict) else dest
            if self._active_transfer(peer) is not None or any(
                    t["state"] == "receiving" and peer_matches(dest, t.get("dest"))
                    for t in self.transfers.values()):
                raise ValueError(f"Transfer already active for {dest_node}")
            if not self.running:
                raise RuntimeError("Mesh stopped while preparing transfer")
        except asyncio.CancelledError:
            if sync_f:
                sync_f.close()
            raise
        except Exception as e:
            logging.error(f"Cannot send '{filepath}': {e}")
            if sync_f:
                sync_f.close()
            if cli_event:
                cli_event.set()
            return None

        tid = self.generate_transfer_id()
        logging.info(f"[Tx-{tid}] Sending {os.path.basename(filepath)} ({fsize:,} bytes) to {dest_node}")
        logging.info(f"[Tx-{tid}] MD5: {checksum}")
        self.transfers[tid] = {
            "state": "sending", "sender": sender, "sync_f": sync_f,
            "file": filepath, "dest": dest_node,
            "dest_resolved": dest, "ack_event": asyncio.Event(),
            "sender_lock": asyncio.Lock(), "start": time.time(),
            "last_act": time.time(), "bytes": 0, "total": fsize,
            "cli_event": cli_event
        }

        self.transfers[tid]["task"] = asyncio.create_task(self._send_loop(tid))
        return tid

    async def _send_loop(self, tid):
        t = self.transfers[tid]
        sender = t["sender"]
        dest = t["dest_resolved"]

        ack_event = t["ack_event"]
        pbar = None
        try:
            if TQDM_AVAILABLE:
                pbar = tqdm(total=t["total"], desc=f"Tx-{tid}", unit="B", unit_scale=True)
            failures = 0
            retry_packet = b""
            while self.running and tid in self.transfers:
                if pbar and t["bytes"] > pbar.n:
                    pbar.update(t["bytes"] - pbar.n)
                if sender.is_finished():
                    if pbar is not None:
                        pbar.close()
                        pbar = None
                    logging.info("[Tx-%s] Transfer complete.", tid)
                    t["state"] = "completed"
                    break

                async with t["sender_lock"]:
                    ack_event.clear()
                    packet = retry_packet or await asyncio.to_thread(sender.get_next_packet)
                if not packet:
                    # A reply can arrive while we are still pacing the final
                    # fragment. An accepted reply wakes this loop immediately.
                    try:
                        await asyncio.wait_for(ack_event.wait(), self.retransmit_timeout_s)
                        continue
                    except asyncio.TimeoutError:
                        packet = sender.peek_retransmit()
                        if not packet:
                            continue
                        logging.info("[Tx-%s] Retransmitting unacknowledged packet", tid)
                try:
                    await self._send_packet_chunks(dest, packet)
                    failures = 0
                    retry_packet = b""
                except Exception as e:
                    failures += 1
                    logging.warning("[Tx-%s] Send failed: %s", tid, e)
                    if failures >= self.max_consecutive_send_failures:
                        logging.error("[Tx-%s] Too many consecutive send failures", tid)
                        return
                    await asyncio.sleep(1.0)
                    retry_packet = b"" if ack_event.is_set() else packet
        except Exception as e:
            logging.error("[Tx-%s] Error: %s", tid, e)
        finally:
            if pbar:
                pbar.close()
            self.cancel_transfer(tid)

    # -------------------------------------------------------------------------
    # Receive Logic
    # -------------------------------------------------------------------------
    async def receive_file(self, filepath, overwrite=False, cli_event=None, *, resume=False):
        if not self.running or os.path.isdir(filepath):
            logging.error(f"Cannot receive to destination: {filepath}")
            if cli_event:
                cli_event.set()
            return None
        if resume and (overwrite or not os.path.isfile(filepath) or os.path.islink(filepath)):
            logging.error("Resume requires an existing regular partial file and no --overwrite")
            if cli_event:
                cli_event.set()
            return None
        if os.path.lexists(filepath) and not (overwrite or resume):
            logging.error(f"File exists: {filepath} (Use --overwrite or --resume)")
            if cli_event:
                cli_event.set()
            return None
        parent = os.path.dirname(os.path.abspath(filepath))
        try:
            os.makedirs(parent, exist_ok=True)
            partial = os.stat(filepath, follow_symlinks=False) if resume else None
        except OSError as e:
            logging.error("Cannot prepare destination: %s", e)
            if cli_event:
                cli_event.set()
            return None

        tid = self.generate_transfer_id()
        self.transfers[tid] = {
            "state": "waiting", "receiver": None, "sync_f": None,
            "file": filepath, "dest": None, "start": time.time(),
            "file_mode": "r+b" if resume else "wb" if overwrite else "xb",
            "partial": partial,
            "last_act": time.time(), "bytes": 0,
            "cli_event": cli_event
        }
        logging.info(f"[Rx-{tid}] Waiting to receive {filepath}")
        return tid

    async def _receive_loop_processor(self):
        logging.info("Courier is listening for MeshCore messages.")
        while self.running:
            try:
                item = await asyncio.wait_for(self._mesh_receive_queue.get(), timeout=1.0)
                src = item["source"]
                data = item["data"]

                if len(data) <= APP_PORT_HEADER_SIZE:
                    continue

                port = struct.unpack(APP_PORT_HEADER_FORMAT,
                                     data[:APP_PORT_HEADER_SIZE])[0]
                if port == self.courier_app_port:
                    # strip header and deliver to protocol handler
                    await self._handle_protocol_data(src, data[APP_PORT_HEADER_SIZE:])

            except asyncio.TimeoutError:
                pass
            except Exception as e:
                logging.error(f"Listener Error: {e}")

    def _unique_incoming_path(self, filename):
        base = os.path.join(self.incoming_dir, filename)
        if not os.path.lexists(base):
            return base
        stem, ext = os.path.splitext(filename)
        n = 1
        while True:
            candidate = os.path.join(self.incoming_dir, f"{stem}-{n}{ext}")
            if not os.path.lexists(candidate):
                return candidate
            n += 1

    def _active_transfer(self, src):
        for tid, t in self.transfers.items():
            if t["state"] == "receiving" and t.get("dest") == src:
                return tid
            if t["state"] == "sending" and peer_matches(t.get("dest_resolved", t.get("dest")), src):
                return tid
        return None

    def _bind_receiver(self, t, src, incoming_size):
        path = t["file"]
        if t["file_mode"] == "wb":
            # Keep the original untouched until the transfer is complete.
            handle = tempfile.NamedTemporaryFile(
                dir=os.path.dirname(os.path.abspath(path)), prefix=".akita-", delete=False)
            t["staged_path"] = handle.name
        else:
            handle = open(path, t["file_mode"])
        t["sync_f"] = handle
        if t["partial"] is not None:
            current = os.fstat(handle.fileno())
            if not os.path.samestat(t["partial"], current) or t["partial"].st_mtime_ns != current.st_mtime_ns:
                raise ValueError("Partial file changed while waiting for the transfer")
            if current.st_size >= incoming_size:
                raise ValueError("Partial file must be smaller than the incoming file")
        receiver = courier_protocol.Receiver(handle)
        receiver.max_file_size = self.max_file_size_bytes
        t.update(dest=src, state="receiving", receiver=receiver, last_act=time.time())

    async def _match_transfer(self, src, data):
        # Active peer sessions take priority over unbound receive requests.
        active = self._active_transfer(src)
        if active is not None:
            return active
        if not self._looks_like_start_frame(data) or not sender_is_allowed(src, self.allowed_senders, self.mesh):
            return None
        parser = getattr(courier_protocol, "parse_start_header", None)
        info = parser(data, verify_crc=True) if parser else (None, 0)
        if info is None:
            return None
        raw_name, size = info
        tid = next((i for i, t in self.transfers.items() if t["state"] == "waiting"), None)
        if self.max_file_size_bytes and size > self.max_file_size_bytes:
            logging.error("Incoming file from %s exceeds max_file_size_bytes", src)
            if tid is not None:
                self.cancel_transfer(tid)
            return None
        if tid is None:
            if not self.auto_receive:
                return None
            filename = sanitize_filename(raw_name) or f"transfer-{self.transfer_id_counter + 1}"
            dest = self._unique_incoming_path(filename)
            logging.info("Auto-receive from %s -> %s", src, dest)
            tid = await self.receive_file(dest)
            if tid is None:
                return None

        self._completed_receivers.pop(src, None)
        try:
            self._bind_receiver(self.transfers[tid], src, size)
        except Exception as e:
            logging.error("[Rx-%s] Cannot initialize receiver: %s", tid, e)
            self.cancel_transfer(tid)
            return None
        logging.info("[Rx-%s] Incoming stream from %s accepted", tid, src)
        return tid

    async def _handle_receiving(self, tid, t, data):
        receiver = t["receiver"]
        logging.debug(f"[Rx-{tid}] delivering {len(data)} bytes to receiver")
        if t.get("end_pending") and data != courier_protocol._frame(b'E'):
            return
        resp = await asyncio.to_thread(receiver.receive, data)
        if tid not in self.transfers:
            return
        offset = getattr(receiver, "offset", t["bytes"])
        if offset != t["bytes"]:
            t["last_act"] = time.time()
            t["bytes"] = offset
        expected = getattr(receiver, "expected_size", None)
        t["total"] = expected
        if (self.max_file_size_bytes and expected
                and expected > self.max_file_size_bytes):
            logging.error(
                f"[Rx-{tid}] Advertised size {expected} exceeds "
                "max_file_size_bytes")
            self.cancel_transfer(tid)
            return
        finished = receiver.is_finished()
        if finished and "staged_path" in t:
            os.replace(t["staged_path"], t["file"])
            del t["staged_path"]
        if resp:
            logging.debug(f"[Rx-{tid}] sending {len(resp)} bytes back")
            try:
                await self._send_packet_chunks(t["dest"], resp)
                t["reply_failures"] = 0
            except Exception as e:
                # The sender will repeat its unacknowledged frame. Preserve
                # the writer and offset so we can acknowledge that duplicate.
                t["end_pending"] = finished
                t["reply_failures"] = t.get("reply_failures", 0) + 1
                logging.warning("[Rx-%s] Reply failed: %s", tid, e)
                if t["reply_failures"] >= self.max_consecutive_send_failures:
                    self.cancel_transfer(tid)
                return
        if finished:
            if len(self._completed_receivers) >= self.app_config["max_inbound_queue"]:
                self._completed_receivers.pop(next(iter(self._completed_receivers)))
            self._completed_receivers[t["dest"]] = (time.time(), receiver)
            checksum = await asyncio.to_thread(calculate_md5, t["file"])
            logging.info(f"[Rx-{tid}] Saved {t['file']} ({t['bytes']:,} bytes)")
            logging.info(f"[Rx-{tid}] MD5: {checksum}")
            t["state"] = "completed"
            self.cancel_transfer(tid)

    async def _handle_sending_ack(self, tid, t, data):
        logging.debug(f"[Tx-{tid}] delivering {len(data)} bytes to sender")
        sender = t["sender"]
        async with t["sender_lock"]:
            previous = sender.state
            resp = sender.receive(data)
            if sender.state != previous:
                t["last_act"] = time.time()
                t["bytes"] = sender.acked_offset
                t["ack_event"].set()
        logging.debug(
            f"[Tx-{tid}] sender returned {len(resp) if resp else 0} bytes")
        if resp:
            await self._send_packet_chunks(t["dest_resolved"], resp)

    async def _handle_protocol_data(self, src, data):
        now = time.time()
        for cache in (self._start_buffers, self._completed_receivers):
            for peer, (created, _) in list(cache.items()):
                if now - created > self.timeout:
                    del cache[peer]
        active_tid = self._active_transfer(src)
        if active_tid is None:
            if src in self._completed_receivers and data == courier_protocol._frame(b'E'):
                await self._send_packet_chunks(src, data)
                return
            if not sender_is_allowed(src, self.allowed_senders, self.mesh):
                return
        if active_tid is None and hasattr(courier_protocol, 'parse_start_header'):
            if self._looks_like_start_frame(data):
                if len(self._start_buffers) >= self.app_config["max_inbound_queue"]:
                    self._start_buffers.pop(next(iter(self._start_buffers)))
                self._start_buffers[src] = (now, bytearray())
            pending = self._start_buffers.get(src)
            if pending is None:
                return
            pending[1].extend(data)
            frame_size = struct.unpack('!I', pending[1][:4])[0] + 8
            if len(pending[1]) < frame_size:
                return
            data = bytes(pending[1])
            del self._start_buffers[src]
        if active_tid is None:
            active_tid = await self._match_transfer(src, data)
            if active_tid is None:
                return
        t = self.transfers[active_tid]
        try:
            if t["state"] == "receiving":
                await self._handle_receiving(active_tid, t, data)
            elif t["state"] == "sending" and t.get("sender"):
                await self._handle_sending_ack(active_tid, t, data)
        except Exception as e:
            logging.error(f"[Tx/Rx-{active_tid}] Protocol error: {e}")
            if t.get("state") in ("receiving", "completed"):
                self.cancel_transfer(active_tid)
    # -------------------------------------------------------------------------
    # Directory Handling & Management
    # -------------------------------------------------------------------------

    async def send_directory(self, dest, path, cli_event, cleanup=True):
        tid = None
        try:
            if not self.mesh or not self.running:
                raise RuntimeError("Mesh is not connected")
            if not isinstance(dest, str) or not dest.strip():
                raise ValueError(f"Invalid destination node: {dest}")
            if not os.path.isdir(path):
                raise ValueError(f"Directory not found: {path}")
            with _temporary_zip(cleanup) as zip_name:
                logging.info("Compressing directory '%s'...", path)
                await asyncio.to_thread(_zip_directory, path, zip_name, self.max_file_size_bytes)
                done = asyncio.Event()
                tid = await self.send_file(dest, zip_name, done)
                if tid is not None:
                    try:
                        await done.wait()
                    finally:
                        self.cancel_transfer(tid)
        except Exception as e:
            logging.error("Cannot send directory '%s': %s", path, e)
        finally:
            if cli_event:
                cli_event.set()
        return tid

    async def receive_directory(self, path, overwrite, cli_event, cleanup=True):
        tid = None
        try:
            os.makedirs(path, exist_ok=True)
            with _temporary_zip(cleanup) as zip_name:
                done = asyncio.Event()
                tid = await self.receive_file(zip_name, True, done)
                if tid is None:
                    return None
                try:
                    await done.wait()
                finally:
                    self.cancel_transfer(tid)
                if self._transfer_results.get(tid):
                    logging.info("Extracting to '%s'...", path)
                    await asyncio.to_thread(
                        _safe_extract_zip, zip_name, path, overwrite, self.max_file_size_bytes)
        except Exception as e:
            if tid is not None:
                self._transfer_results[tid] = False
            logging.error("Cannot receive directory '%s': %s", path, e)
        finally:
            if cli_event:
                cli_event.set()
        return tid

    def cancel_transfer(self, tid):
        if tid in self.transfers:
            t = self.transfers.pop(tid)
            self._transfer_results[tid] = t.get("state") == "completed"
            if len(self._transfer_results) > self.app_config["max_inbound_queue"]:
                self._transfer_results.pop(next(iter(self._transfer_results)))
            task = t.get("task")
            if task and not task.done() and task is not asyncio.current_task():
                task.cancel()
            # Writes are flushed per block. Close before signaling callers
            # so temporary files can also be removed on Windows.
            handle = t.get("sync_f") or getattr(t.get("receiver"), "fobj", None)
            if handle:
                try:
                    handle.close()
                except OSError as e:
                    logging.warning("Failed to close transfer %s: %s", tid, e)
            if "staged_path" in t:
                try:
                    os.remove(t["staged_path"])
                except FileNotFoundError:
                    pass
                except OSError as e:
                    logging.warning("Failed to remove staged file: %s", e)
            if t.get("cli_event"):
                t["cli_event"].set()
            return True
        return False

    async def _timeout_check(self):
        while self.running:
            now = time.time()
            for tid in list(self.transfers.keys()):
                if now - self.transfers[tid]["last_act"] > self.timeout:
                    logging.warning(f"[Tx/Rx-{tid}] Timeout. Cancelling.")
                    self.cancel_transfer(tid)
            await asyncio.sleep(min(5, self.timeout))

    async def stop(self):
        self.running = False
        tasks = [t["task"] for t in self.transfers.values() if t.get("task")]
        if self._control_server:
            self._control_server.close()
            try:
                await self._control_server.wait_closed()
            except Exception:
                pass
            self._control_server = None
        for tid in list(self.transfers.keys()):
            self.cancel_transfer(tid)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.mesh:
            try:
                if hasattr(self.mesh, "disconnect"):
                    await self.mesh.disconnect()
                elif hasattr(self.mesh, "close"):
                    await self.mesh.close()
            except Exception:
                pass

# -----------------------------------------------------------------------------
# CLI Entry Point
# -----------------------------------------------------------------------------


async def send_control_command(config, command, transfer_id=None):
    host = config.get("control_host", DEFAULT_CONFIG["control_host"])
    port = config.get("control_port", DEFAULT_CONFIG["control_port"])
    request = {"command": command}
    if transfer_id is not None:
        request["id"] = transfer_id
    writer = None
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), CONTROL_TIMEOUT_S)
        writer.write((json.dumps(request) + "\n").encode("utf-8"))
        await asyncio.wait_for(writer.drain(), CONTROL_TIMEOUT_S)
        raw = await asyncio.wait_for(reader.readline(), CONTROL_TIMEOUT_S)
        if not raw:
            return {"ok": False, "error": "control server closed without a response"}
        response = json.loads(raw.decode("utf-8"))
        if not isinstance(response, dict) or not isinstance(response.get("ok"), bool):
            raise ValueError("expected a JSON object with a boolean 'ok' field")
        return response
    except asyncio.TimeoutError:
        return {"ok": False, "error": f"control server at {host}:{port} timed out"}
    except ValueError as e:
        return {"ok": False, "error": f"invalid control server response: {e}"}
    except OSError as e:
        return {"ok": False, "error": f"could not reach control server at {host}:{port}: {e}"}
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass


def _parse_args():
    parser = argparse.ArgumentParser(
        description=f"{PRODUCT_NAME} transfers files and directories over MeshCore radios.",
        epilog="Run without a command to listen for incoming transfers.")
    parser.add_argument(
        "--version",
        action="version",
        version=f"{PRODUCT_NAME} {__version__}")
    parser.add_argument(
        "--config",
        help=f"JSON configuration file (default: {CONFIG_FILE})")
    parser.add_argument("--mesh-type", choices=["serial", "tcp"],
                        help="Override the connection type from config")
    parser.add_argument(
        "--serial-port",
        help="Serial device path (for serial)")
    parser.add_argument("--serial-baud", type=int, help="Serial baud rate")
    parser.add_argument("--tcp-host", dest="tcp_host",
                        help="MeshCore companion TCP host")
    parser.add_argument("--tcp-port", dest="tcp_port", type=int,
                        help="MeshCore companion TCP port")
    parser.add_argument("--control-host", dest="control_host",
                        help="Local control host for status/cancel commands")
    parser.add_argument("--control-port", dest="control_port", type=int,
                        help="Local control port for status/cancel commands")

    sub = parser.add_subparsers(dest="command", title="commands")

    p_send = sub.add_parser("send", help="Send a file or directory to a contact")
    p_send.add_argument("dest", help="MeshCore contact name or unique public key prefix")
    p_send.add_argument("path", help="Local file or directory")

    p_recv = sub.add_parser("receive", help="Wait for a transfer and save it to a path")
    p_recv.add_argument("path", help="Save path (directory or filename)")
    existing = p_recv.add_mutually_exclusive_group()
    existing.add_argument("--overwrite", action="store_true", help="Replace existing files after receipt")
    existing.add_argument("--resume", action="store_true",
                          help="Continue a known partial file, trusting its existing bytes")
    p_recv.add_argument("--directory", action="store_true",
                        help="Extract a transferred ZIP into a directory")

    sub.add_parser("status", help="Show active transfers").add_argument("id", type=int, nargs="?")
    sub.add_parser("cancel", help="Cancel a transfer by ID").add_argument("id", type=int)

    args = parser.parse_args()
    if args.command == "receive" and args.resume and (args.directory or os.path.isdir(args.path)):
        parser.error("--resume requires a file destination")

    overrides = {}
    if args.mesh_type:
        overrides["mesh_connection_type"] = args.mesh_type
    if args.serial_port:
        overrides["mesh_serial_port"] = args.serial_port
    if args.serial_baud is not None:
        overrides["mesh_serial_baud"] = args.serial_baud
    if args.tcp_host:
        overrides["mesh_tcp_host"] = args.tcp_host
    if args.tcp_port is not None:
        overrides["mesh_tcp_port"] = args.tcp_port
    if args.control_host:
        overrides["control_host"] = args.control_host
    if args.control_port is not None:
        overrides["control_port"] = args.control_port
    return args, overrides


async def main():
    args, overrides = _parse_args()
    app = AkitaCourierMeshCore(overrides, config_file=args.config)
    if args.command in ("send", "receive"):
        app.auto_receive = False

    if args.command in ("status", "cancel"):
        response = await send_control_command(
            app.app_config,
            args.command,
            getattr(args, "id", None),
        )
        print(json.dumps(response, default=str, indent=2))
        return 0 if response.get("ok") else 1

    # Clean Exit
    def sig_handler():
        logging.info("Interrupted. Stopping...")
        asyncio.create_task(app.stop())
    try:
        asyncio.get_running_loop().add_signal_handler(signal.SIGINT, sig_handler)
    except (NotImplementedError, RuntimeError):
        pass

    try:
        if not await app._connect_mesh():
            return 1
    except Exception as e:
        logging.error(f"Failed to connect to mesh: {e}")
        return 1

    # start background processors in all modes; send-only operations will
    # simply sit idle, but receive commands and the daemon depend on them.
    await app.start_control_server()
    background = [asyncio.create_task(app._receive_loop_processor()),
                  asyncio.create_task(app._timeout_check())]

    cli_event = asyncio.Event()

    try:
        if args.command == "send":
            if os.path.isdir(args.path):
                tid = await app.send_directory(args.dest, args.path, cli_event)
            else:
                tid = await app.send_file(args.dest, args.path, cli_event)
            await cli_event.wait()
            return 0 if app._transfer_results.get(tid) else 1

        elif args.command == "receive":
            is_dir = getattr(
                args,
                "directory",
                False) or os.path.isdir(
                args.path)
            if is_dir:
                tid = await app.receive_directory(args.path, args.overwrite, cli_event)
            else:
                tid = await app.receive_file(args.path, args.overwrite, cli_event, resume=args.resume)
            await cli_event.wait()
            return 0 if app._transfer_results.get(tid) else 1

        else:
            if app.auto_receive:
                try:
                    os.makedirs(app.incoming_dir, exist_ok=True)
                except OSError as e:
                    logging.error(
                        "Cannot create incoming_dir '%s': %s",
                        app.incoming_dir,
                        e)
                    return 1
                logging.info(
                    "Daemon listening. Auto-receive directory: %s "
                    "(Ctrl+C to stop)",
                    os.path.abspath(app.incoming_dir))
            else:
                logging.info(
                    "Daemon listening without auto-receive. "
                    "Pre-declare a path with the receive command. "
                    "(Ctrl+C to stop)")
            while app.running:
                await asyncio.sleep(1)

    except asyncio.CancelledError:
        return 1
    finally:
        for task in background:
            task.cancel()
        await asyncio.gather(*background, return_exceptions=True)
        await app.stop()


def main_entry():
    # The companion library may have configured the root logger on import.
    # Apply Courier's formatting only when running the command-line tool.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)-5s  %(message)s",
                        datefmt="%H:%M:%S", force=True)
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit(130)
    except ValueError as e:
        logging.error("%s", e)
        sys.exit(2)
    except OSError as e:
        logging.error("%s", e)
        sys.exit(1)


if __name__ == "__main__":
    main_entry()
