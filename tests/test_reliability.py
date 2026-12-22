"""Exercise real protocol and application failure paths without radio hardware."""
import asyncio
import json
import struct
import zipfile
from types import SimpleNamespace

import pytest

import akita_courier_meshcore as courier
import courier_protocol as protocol
from mesh_transport import decode_mesh_message


def start_frame(name='x', size=4):
    name = name.encode('utf-8')
    return protocol._frame(b'S' + struct.pack('!H', len(name)) + name + struct.pack('!Q', size))


def make_app(tmp_path, **overrides):
    config = {'tx_delay_ms': 0, 'allow_unsafe_tx_delay': True,
              'retransmit_timeout_s': 0.02, 'incoming_dir': str(tmp_path / 'inbox')}
    config.update(overrides)
    app = courier.AkitaCourierMeshCore(config)

    class Mesh:
        commands = None

        async def send_msg(self, dest, message):
            pass

    app.mesh = Mesh()
    app.mesh.commands = app.mesh
    return app


@pytest.mark.asyncio
async def test_fragmented_start_preserves_name_and_checks_size(tmp_path):
    app = make_app(tmp_path)
    name = 'long-' + 'x' * 180 + '.bin'
    frame = start_frame(name)
    for pos in range(0, len(frame), 16):
        await app._handle_protocol_data('peer', frame[pos:pos + 16])
    assert (tmp_path / 'inbox' / name).exists()
    await app.stop()

    app = make_app(tmp_path, max_file_size_bytes=3)
    dest = tmp_path / 'explicit.bin'
    tid = await app.receive_file(str(dest))
    for pos in range(0, len(frame), 16):
        await app._handle_protocol_data('peer', frame[pos:pos + 16])
    assert tid not in app.transfers
    assert not dest.exists()
    await app.stop()


@pytest.mark.asyncio
async def test_bad_start_crc_does_not_create_file(tmp_path):
    app = make_app(tmp_path)
    frame = start_frame()
    await app._handle_protocol_data('peer', frame[:-1] + bytes([frame[-1] ^ 1]))
    assert not app.transfers
    assert not (tmp_path / 'inbox').exists()


@pytest.mark.asyncio
async def test_waiting_receiver_does_not_intercept_active_peer(tmp_path):
    app = make_app(tmp_path)
    waiting = await app.receive_file(str(tmp_path / 'waiting'))
    active = 99
    app.transfers[active] = {'state': 'sending', 'dest': 'peer'}
    assert await app._match_transfer('peer', protocol._frame(b'A' + struct.pack('!Q', 0))) == active
    assert app.transfers[waiting]['state'] == 'waiting'
    await app.stop()


@pytest.mark.asyncio
async def test_retransmission_does_not_reset_idle_timeout(tmp_path):
    app = make_app(tmp_path)
    src = tmp_path / 'source'
    src.write_bytes(b'data')
    tid = await app.send_file('peer', str(src))
    original = app.transfers[tid]['last_act']
    await asyncio.sleep(0.25)
    assert app.transfers[tid]['last_act'] == original
    await app.stop()
    await asyncio.sleep(0.15)


@pytest.mark.asyncio
async def test_transfer_recovers_send_failure_loss_and_duplicates(tmp_path, monkeypatch):
    monkeypatch.setattr(courier, 'TQDM_AVAILABLE', False)
    sender_app = make_app(tmp_path / 'sender')
    receiver_app = make_app(tmp_path / 'receiver')
    faults = set()
    data_fragments = 0

    class Link:
        def __init__(self, other, source):
            self.other = other
            self.source = source
            self.commands = self

        async def send_msg(self, dest, message):
            nonlocal data_fragments
            raw = decode_mesh_message(message)[2:]
            if self.source == 'sender':
                if 'send_error' not in faults:
                    faults.add('send_error')
                    raise OSError('simulated first-send failure')
                if raw[4:5] == b'D':
                    data_fragments = 1
                elif data_fragments:
                    data_fragments += 1
                if data_fragments == 2 and 'lost_fragment' not in faults:
                    faults.add('lost_fragment')
                    return
            elif raw == protocol._frame(b'E') and 'lost_end' not in faults:
                faults.add('lost_end')
                return
            event = SimpleNamespace(payload={'pubkey_prefix': self.source, 'text': message})
            await self.other._on_mesh_message(event)
            if self.source == 'receiver' and raw[4:5] == b'A' and 'duplicate_ack' not in faults:
                faults.add('duplicate_ack')
                await self.other._on_mesh_message(event)

    sender_app.mesh = Link(receiver_app, 'sender')
    receiver_app.mesh = Link(sender_app, 'receiver')
    source = tmp_path / 'source.bin'
    source.write_bytes(bytes(range(256)) * 5)
    target = tmp_path / 'received.bin'
    sent, received = asyncio.Event(), asyncio.Event()
    listeners = [asyncio.create_task(app._receive_loop_processor())
                 for app in (sender_app, receiver_app)]
    try:
        await receiver_app.receive_file(str(target), cli_event=received)
        await sender_app.send_file('receiver', str(source), sent)
        await asyncio.wait_for(asyncio.gather(sent.wait(), received.wait()), 6)
        assert target.read_bytes() == source.read_bytes()
        assert faults == {'send_error', 'lost_fragment', 'duplicate_ack', 'lost_end'}
        assert not sender_app.transfers
        assert not receiver_app.transfers
    finally:
        await sender_app.stop()
        await receiver_app.stop()
        for task in listeners:
            task.cancel()
        await asyncio.gather(*listeners, return_exceptions=True)


@pytest.mark.parametrize('value', [None, True, float('nan'), float('inf')])
def test_invalid_numeric_configuration(value, tmp_path):
    config = tmp_path / 'config.json'
    config.write_text(json.dumps({'timeout': value}))
    with pytest.raises(ValueError):
        courier.AkitaCourierMeshCore(config_file=str(config))


@pytest.mark.parametrize('value', [[], None, 'text'])
def test_configuration_requires_object(value, tmp_path):
    config = tmp_path / 'config.json'
    config.write_text(json.dumps(value))
    with pytest.raises(ValueError, match='JSON object'):
        courier.load_config(str(config))


@pytest.mark.parametrize('directory_link', [False, True])
def test_zip_rejects_existing_symlink_escape(tmp_path, directory_link):
    outside = tmp_path / 'outside'
    outside.mkdir()
    target = outside / 'file'
    target.write_text('original')
    output = tmp_path / 'output'
    output.mkdir()
    (output / 'link').symlink_to(outside if directory_link else target)
    archive = tmp_path / 'test.zip'
    with zipfile.ZipFile(archive, 'w') as z:
        z.writestr('link/file' if directory_link else 'link', 'replacement')
    with pytest.raises(courier.UnsafeZipError):
        courier._safe_extract_zip(archive, output)
    assert target.read_text() == 'original'


def test_zip_preserves_empty_directories(tmp_path):
    archive = tmp_path / 'test.zip'
    with zipfile.ZipFile(archive, 'w') as z:
        z.writestr('empty/nested/', '')
    courier._safe_extract_zip(archive, tmp_path / 'output')
    assert (tmp_path / 'output/empty/nested').is_dir()


@pytest.mark.asyncio
async def test_cancel_stops_sending_fragments(tmp_path):
    app = make_app(tmp_path)
    source = tmp_path / 'source'
    source.write_bytes(b'content')
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def blocked_send(dest, message):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    app.mesh.send_msg = blocked_send
    tid = await app.send_file('peer', str(source))
    await asyncio.wait_for(entered.wait(), 1)
    app.cancel_transfer(tid)
    await asyncio.wait_for(cancelled.wait(), 1)
    assert app._transfer_results[tid] is False
    await app.stop()


@pytest.mark.asyncio
async def test_cancelled_directory_is_not_extracted(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    archive_paths = []

    async def cancelled_receive(filepath, overwrite, event):
        archive_paths.append(filepath)
        with zipfile.ZipFile(filepath, 'w') as z:
            z.writestr('should-not-exist', 'data')
        app._transfer_results[1] = False
        event.set()
        return 1

    monkeypatch.setattr(app, 'receive_file', cancelled_receive)
    target = tmp_path / 'output'
    event = asyncio.Event()
    await app.receive_directory(str(target), False, event)
    assert event.is_set()
    assert list(target.iterdir()) == []
    from pathlib import Path
    assert not Path(archive_paths[0]).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize('command', ['send', 'status'])
async def test_cli_returns_failure_status(tmp_path, monkeypatch, command):
    import sys
    if command == 'send':
        async def cannot_connect(self):
            return False
        monkeypatch.setattr(courier.AkitaCourierMeshCore, '_connect_mesh', cannot_connect)
        args = ['send', 'peer', str(tmp_path / 'missing')]
    else:
        async def failed_status(*args):
            return {'ok': False, 'error': 'not running'}
        monkeypatch.setattr(courier, 'send_control_command', failed_status)
        args = ['status']
    monkeypatch.setattr(sys, 'argv', ['akita'] + args)
    assert await courier.main() == 1


@pytest.mark.parametrize("option,expected_offset", [("overwrite", 0), ("resume", 3)])
async def test_file_replacement_and_explicit_resume(tmp_path, option, expected_offset):
    app = make_app(tmp_path)
    target = tmp_path / "report.bin"
    original = b"old" if option == "overwrite" else b"fre"
    target.write_bytes(original)
    content = b"fresh-data"
    replies = []

    async def capture(dest, message):
        replies.append(decode_mesh_message(message)[2:])

    app.mesh.send_msg = capture
    tid = await app.receive_file(target, **{option: True})
    await app._handle_protocol_data("peer", start_frame(size=len(content)))
    control = b"R" if expected_offset else b"A"
    assert replies == [protocol._frame(control + struct.pack("!Q", expected_offset))]
    data = protocol._frame(b"D" + struct.pack("!Q", expected_offset) + content[expected_offset:])
    await app._handle_protocol_data("peer", data)
    if option == "overwrite":
        assert target.read_bytes() == original
    await app._handle_protocol_data("peer", protocol._frame(b"E"))
    assert app._transfer_results[tid]
    assert target.read_bytes() == content
    assert not list(tmp_path.glob(".akita-*"))


async def test_cancel_overwrite_keeps_original(tmp_path):
    app = make_app(tmp_path)
    target = tmp_path / "target"
    target.write_bytes(b"original")
    tid = await app.receive_file(target, overwrite=True)
    await app._handle_protocol_data("peer", start_frame())
    await app._handle_protocol_data("peer", protocol._frame(b"D" + bytes(8) + b"ab"))
    assert app.cancel_transfer(tid)
    assert not app._transfer_results[tid]
    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob(".akita-*"))


async def test_receive_does_not_clobber_file_created_while_waiting(tmp_path):
    app = make_app(tmp_path)
    dest = tmp_path / "target"
    tid = await app.receive_file(dest)
    dest.write_bytes(b"other data")
    await app._handle_protocol_data("peer", start_frame())
    assert not app._transfer_results[tid]
    assert dest.read_bytes() == b"other data"


async def test_resume_rejects_non_partial_target(tmp_path):
    app = make_app(tmp_path)
    target = tmp_path / "target"
    assert await app.receive_file(target, resume=True) is None
    target.write_bytes(b"original")
    tid = await app.receive_file(target, resume=True)
    await app._handle_protocol_data("peer", start_frame())
    assert not app._transfer_results[tid]
    assert target.read_bytes() == b"original"


async def test_unlisted_sender_cannot_claim_explicit_slot(tmp_path):
    app = make_app(tmp_path, allowed_senders=["trusted"])
    dest = tmp_path / "target"
    tid = await app.receive_file(dest)
    for src in ("trust", "trusted-extra", "other"):
        await app._handle_protocol_data(src, start_frame())
    assert app.transfers[tid]["state"] == "waiting"
    assert not dest.exists()
    await app._handle_protocol_data("trusted", start_frame())
    assert app.transfers[tid]["dest"] == "trusted"
    await app.stop()


@pytest.mark.parametrize("failed_frame", [0, 1, 2])
async def test_failed_receiver_reply_recovers_on_retransmission(tmp_path, failed_frame):
    app = make_app(tmp_path)
    target = tmp_path / "target"
    tid = await app.receive_file(target)
    replies = []

    async def flaky_reply(dest, message):
        replies.append(decode_mesh_message(message)[2:])
        if len(replies) == failed_frame + 1:
            raise OSError("radio busy")

    app.mesh.send_msg = flaky_reply
    frames = [start_frame(), protocol._frame(b"D" + bytes(8) + b"abcd"), protocol._frame(b"E")]
    for index, frame in enumerate(frames):
        await app._handle_protocol_data("peer", frame)
        if index == failed_frame:
            assert tid in app.transfers
            await app._handle_protocol_data("peer", frame)
    assert replies[-1] == protocol._frame(b"E")
    assert app._transfer_results[tid]
    assert target.read_bytes() == b"abcd"


async def test_failed_end_reply_is_not_reported_as_success(tmp_path):
    app = make_app(tmp_path, max_consecutive_send_failures=1)
    tid = await app.receive_file(tmp_path / "target")
    await app._handle_protocol_data("peer", start_frame(size=0))

    async def send_error(dest, message):
        return SimpleNamespace(type=courier.EventType.ERROR, payload="radio busy")

    app.mesh.send_msg = send_error
    await app._handle_protocol_data("peer", protocol._frame(b"E"))
    assert app._transfer_results[tid] is False


async def test_previous_receive_does_not_echo_end_for_new_sender(tmp_path):
    app = make_app(tmp_path, allowed_senders=["other"])
    src = tmp_path / "empty"
    src.touch()
    app._completed_receivers["peer"] = (courier.time.time(), None)
    start_sent = asyncio.Event()
    end_sent = asyncio.Event()

    async def capture(dest, message):
        start_sent.set()
        if decode_mesh_message(message)[2:] == protocol._frame(b"E"):
            end_sent.set()

    app.mesh.send_msg = capture
    done = asyncio.Event()
    tid = await app.send_file("peer", src, done)
    try:
        await asyncio.wait_for(start_sent.wait(), 1)
        assert await app.send_file("peer", src) is None
        await app._handle_protocol_data("peer", protocol._frame(b"A" + bytes(8)))
        await asyncio.wait_for(end_sent.wait(), 1)
        await app._handle_protocol_data("peer", protocol._frame(b"E"))
        await asyncio.wait_for(done.wait(), 1)
        assert app._transfer_results[tid]
    finally:
        await app.stop()


async def test_invalid_data_does_not_keep_transfer_alive(tmp_path):
    app = make_app(tmp_path, timeout=0.05)
    tid = await app.receive_file(tmp_path / "target")
    await app._handle_protocol_data("peer", start_frame())
    original = app.transfers[tid]["last_act"]
    await app._handle_protocol_data("peer", b"junk")
    assert app.transfers[tid]["last_act"] == original
    timer = asyncio.create_task(app._timeout_check())
    try:
        await asyncio.sleep(0.15)
        assert app._transfer_results[tid] is False
    finally:
        await app.stop()
        await timer


@pytest.mark.parametrize("bad_config", ["{", '{"allowed_senders":null}', '{"allowed_senders":[" "]}',
                                        '{"control_host":""}', '{"mesh_serial_port":null}', '{"mesh_tcp_host":3}'])
def test_invalid_config_cannot_silently_enable_defaults(tmp_path, bad_config):
    config = tmp_path / "config.json"
    config.write_text(bad_config)
    with pytest.raises(ValueError):
        courier.AkitaCourierMeshCore(config_file=config)
    assert config.read_text() == bad_config


async def test_control_socket_status_and_cancel(tmp_path):
    app = make_app(tmp_path, control_port=0)
    tid = await app.receive_file(str(tmp_path / "target"))
    try:
        assert await app.start_control_server()
        config = {"control_port": app._control_server.sockets[0].getsockname()[1]}
        status = await courier.send_control_command(config, "status", tid)
        assert status["transfer"]["state"] == "waiting"
        invalid = await courier.send_control_command(config, "cancel", 1.9)
        assert invalid["ok"] is False
        assert tid in app.transfers
        assert await courier.send_control_command(config, "cancel", tid) == {"ok": True}
        assert app._transfer_results[tid] is False
    finally:
        await app.stop()


@pytest.mark.parametrize("response", [b"bad json\n", b"[]\n", b'{"ok": "false"}\n', None])
async def test_control_socket_handles_bad_or_silent_server(monkeypatch, response):
    disconnected = asyncio.Event()

    async def fake_server(reader, writer):
        await reader.readline()
        if response:
            writer.write(response)
            await writer.drain()
        await reader.read()
        writer.close()
        await writer.wait_closed()
        disconnected.set()

    monkeypatch.setattr(courier, "CONTROL_TIMEOUT_S", 0.1)
    async with await asyncio.start_server(fake_server, "127.0.0.1", 0) as server:
        config = {"control_port": server.sockets[0].getsockname()[1]}
        result = await asyncio.wait_for(courier.send_control_command(config, "status"), 1)
        assert result["ok"] is False
        await asyncio.wait_for(disconnected.wait(), 1)


def test_archiving_temp_directory_skips_its_own_zip(tmp_path):
    source = tmp_path / "logs"
    source.mkdir()
    (source / "report").write_text("report")
    path = source / "archive.zip"
    courier._zip_directory(source, path, 0)
    with zipfile.ZipFile(path) as archive:
        assert archive.namelist() == ["report"]


def test_damaged_archive_preserves_existing_files(tmp_path):
    target = tmp_path / "report"
    target.write_text("original")
    path = tmp_path / "incoming.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("report", "replacement")
        z.writestr("later", "damaged")
    path.write_bytes(path.read_bytes().replace(b"damaged", b"invalid"))
    with pytest.raises(zipfile.BadZipFile):
        courier._safe_extract_zip(path, tmp_path, overwrite=True)
    assert target.read_text() == "original"
    assert not (tmp_path / "later").exists()


async def test_cancelling_directory_task_removes_temp_files(tmp_path):
    app = make_app(tmp_path)
    done = asyncio.Event()
    receive = asyncio.create_task(app.receive_directory(tmp_path / "dest", False, done))
    await asyncio.sleep(0)
    tid = next(iter(app.transfers))
    zip_name = app.transfers[tid]["file"]
    await app._handle_protocol_data("peer", start_frame())
    staged = app.transfers[tid]["staged_path"]
    receive.cancel()
    with pytest.raises(asyncio.CancelledError):
        await receive
    assert done.is_set()
    assert not app.transfers
    assert not courier.os.path.exists(zip_name)
    assert not courier.os.path.exists(staged)
    assert zip_name not in courier._temp_zip_files


async def test_resume_refuses_replaced_partial_file(tmp_path):
    app = make_app(tmp_path)
    partial = tmp_path / "partial"
    partial.write_bytes(b"ab")
    tid = await app.receive_file(partial, resume=True)
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"xx")
    replacement.replace(partial)
    await app._handle_protocol_data("peer", start_frame())
    assert app._transfer_results[tid] is False
    assert partial.read_bytes() == b"xx"


async def test_cannot_start_second_session_with_bound_contact(tmp_path):
    app = make_app(tmp_path)
    key = "0123456789abcdef" * 4
    app.mesh.get_contact_by_name = lambda name: {"public_key": key, "adv_name": name}
    await app.receive_file(tmp_path / "received")
    await app._handle_protocol_data(key[:12], start_frame())
    source = tmp_path / "source"
    source.write_bytes(b"abc")
    assert await app.send_file("Office", source) is None
    await app.stop()
