"""Run both CLI processes through the pinned MeshCore client over loopback TCP."""
import asyncio
import importlib.util
import json
from pathlib import Path
import sys

import pytest


class Companion:
    """Subset of the companion serial/TCP protocol used for direct messages."""

    def __init__(self, name, key):
        self.name = name
        self.key = key
        self.pending = []
        self.messages = []
        self.seen = set()
        self.ready = asyncio.Event()
        self.writer = None

    def reply(self, frame):
        self.writer.write(b">" + len(frame).to_bytes(2, "little") + frame)

    async def serve(self, reader, writer):
        self.writer = writer
        try:
            while True:
                header = await reader.readexactly(3)
                assert header[:1] == b"<"
                command = await reader.readexactly(int.from_bytes(header[1:], "little"))
                self.handle(command)
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()
            await writer.wait_closed()

    def handle(self, command):
        peer = self.peer
        if command[0] == 1:  # App start -> self info
            self.reply(b"\x05\x01\x0a\x14" + self.key + bytes(22) + self.name)
        elif command[0] == 4:  # Contact list
            self.reply(b"\x02\x01\x00\x00\x00")
            self.reply(b"\x03" + peer.key + b"\x01\x00\x00" + bytes(64) + peer.name.ljust(32, b"\0") + bytes(16))
            self.reply(b"\x04" + bytes(4))
        elif command[0] == 10:  # Fetch next queued message
            self.reply(self.pending.pop(0) if self.pending else b"\x0a")
            self.ready.set()
        elif command[0] == 2:  # Send contact text
            text = command[13:]
            if command[7:13] != peer.key[:6] or len(text) > 160:
                self.reply(b"\x01")
                return
            self.reply(b"\x06" + bytes(9))
            # Radios suppress identical packets with the same timestamp.
            if command in self.seen:
                return
            self.seen.add(command)
            self.messages.append(text)
            peer.pending.append(b"\x10" + bytes(3) + self.key[:6] + b"\xff\x00" + command[3:7] + text)
            peer.reply(b"\x83")  # Messages waiting
        else:
            raise AssertionError(f"Unexpected companion command {command[0]}")


@pytest.mark.skipif(importlib.util.find_spec("meshcore") is None, reason="requires runtime dependencies")
@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [False, True], ids=["directory", "repeated-blocks-resume"])
async def test_cli_through_meshcore_tcp(tmp_path, resume):
    tx = Companion(b"Field", bytes(range(32)))
    rx = Companion(b"Office", bytes(range(32, 64)))
    tx.peer, rx.peer = rx, tx
    source = tmp_path / "logs"
    target = tmp_path / "received"
    if resume:
        data = bytes(700) + b"end"
        source.write_bytes(data)
        target.write_bytes(data[:100])
    else:
        source.mkdir()
        (source / "empty").mkdir()
        data = bytes(range(256)) * 3
        (source / "sample.bin").write_bytes(data)
    processes = []

    async def launch(server, *args):
        config = tmp_path / (args[0] + ".json")
        config.write_text(json.dumps({
            "mesh_connection_type": "tcp", "mesh_tcp_port": server.sockets[0].getsockname()[1],
            "control_port": 0, "tx_delay_ms": 0, "allow_unsafe_tx_delay": True,
            "timeout": 3, "allowed_senders": ["Field"], "chunk_size": 1024,
        }))
        script = Path(__file__).resolve().parents[1] / "akita_courier_meshcore.py"
        process = await asyncio.create_subprocess_exec(
            sys.executable, str(script), "--config", str(config), *args,
            cwd=tmp_path, stderr=asyncio.subprocess.PIPE)
        processes.append(process)
        return process

    async with await asyncio.start_server(rx.serve, "127.0.0.1", 0) as rx_server, \
            await asyncio.start_server(tx.serve, "127.0.0.1", 0) as tx_server:
        try:
            receiver = await launch(rx_server, "receive", str(target), "--resume" if resume else "--directory")
            await asyncio.wait_for(rx.ready.wait(), 3)
            sender = await launch(tx_server, "send", "!20212223" if resume else "Office", str(source))
            for process in (sender, receiver):
                _, errors = await asyncio.wait_for(process.communicate(), 6)
                assert process.returncode == 0, errors.decode()
        finally:
            for process in processes:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
    assert max(map(len, tx.messages)) == 157
    assert all(m.startswith(b"AZM1:") for m in tx.messages + rx.messages)
    if resume:
        assert target.read_bytes() == data
    else:
        assert (target / "sample.bin").read_bytes() == data
        assert (target / "empty").is_dir()
