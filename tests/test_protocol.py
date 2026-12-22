import struct
import pytest

import courier_protocol as protocol


def test_parse_start_header_reads_name_and_size(tmp_path):
    src = tmp_path / "notes.bin"
    src.write_bytes(b"abc")
    with open(src, "rb") as sf:
        sender = protocol.Sender(sf, chunk_size=2)
        start = sender.get_next_packet()
    info = protocol.parse_start_header(start)
    assert info == ("notes.bin", 3)


def test_sender_waits_for_ack_between_data_blocks(tmp_path):
    src = tmp_path / "blocks.bin"
    src.write_bytes(b"0123456789")
    with open(src, "rb") as sf:
        sender = protocol.Sender(sf, chunk_size=4)
        sender.get_next_packet()
        assert sender.state == "waiting_ack"
        assert sender.get_next_packet() == b""

        sender.receive(protocol._frame(protocol._ACK + struct.pack("!Q", 0)))
        first = sender.get_next_packet()
        assert first
        assert sender.state == "waiting_ack"
        assert sender.offset == 4
        assert sender.get_next_packet() == b""
        assert sender.peek_retransmit() == first

        sender.receive(protocol._frame(protocol._ACK + struct.pack("!Q", 4)))
        second = sender.get_next_packet()
        assert second
        assert sender.offset == 8


def test_receiver_exposes_filename_from_start(tmp_path):
    src = tmp_path / "cafe.bin"
    src.write_bytes(b"payload")
    dst = tmp_path / "out.bin"
    with open(src, "rb") as sf:
        sender = protocol.Sender(sf, chunk_size=8)
        receiver = protocol.Receiver(str(dst))
        start = sender.get_next_packet()
        receiver.receive(start)
    assert receiver.filename == "cafe.bin"
    assert receiver.expected_size == 7
    assert receiver.state == "receiving"
    receiver._close_fobj()


def test_duplicate_ack_does_not_skip_unacknowledged_block(tmp_path):
    src = tmp_path / 'source'
    src.write_bytes(b'0123456789')
    with src.open('rb') as f:
        sender = protocol.Sender(f, 4)
        sender.get_next_packet()
        ack = protocol._frame(protocol._ACK + struct.pack('!Q', 0))
        sender.receive(ack)
        packet = sender.get_next_packet()
        sender.receive(ack)
        assert sender.get_next_packet() == b''
        assert sender.peek_retransmit() == packet
        sender.receive(protocol._frame(protocol._ACK + struct.pack('!Q', 999)))
        assert sender.acked_offset == 0


def test_sender_ignores_premature_end(tmp_path):
    src = tmp_path / 'source'
    src.write_bytes(b'0123')
    with src.open('rb') as f:
        sender = protocol.Sender(f)
        sender.get_next_packet()
        sender.receive(protocol._frame(protocol._END))
        assert not sender.is_finished()


def test_duplicate_start_and_end_preserve_completed_file(tmp_path):
    src = tmp_path / 'source'
    src.write_bytes(b'0123')
    dst = tmp_path / 'target'
    receiver = protocol.Receiver(dst)
    with src.open('rb') as f:
        sender = protocol.Sender(f)
        start = sender.get_next_packet()
        sender.receive(receiver.receive(start))
        sender.receive(receiver.receive(sender.get_next_packet()))
        receiver.receive(start)
        assert receiver.offset == 4
        end = sender.get_next_packet()
        receiver.receive(end)  # Simulate losing the first END response.
        sender.receive(receiver.receive(end))
        assert sender.is_finished()
        receiver.receive(start)
        assert receiver.is_finished()
    assert dst.read_bytes() == b'0123'


def test_receiver_enforces_sizes_before_writing(tmp_path):
    dst = tmp_path / 'target'
    start = protocol._frame(b'S' + struct.pack('!H', 1) + b'x' + struct.pack('!Q', 4))
    receiver = protocol.Receiver(dst, max_file_size=3)
    with pytest.raises(ValueError):
        receiver.receive(start)
    assert not dst.exists()
    receiver = protocol.Receiver(dst)
    receiver.receive(start)
    receiver.receive(protocol._frame(b'D' + struct.pack('!Q', 0) + b'oversized'))
    assert receiver.offset == 0
    assert dst.read_bytes() == b''
    receiver._close_fobj()


@pytest.mark.parametrize('damage', ['missing', 'duplicate', 'corrupt'])
def test_deframe_recovers_retransmitted_fragmented_packet(damage):
    packet = protocol._frame(b'D' + struct.pack('!Q', 0) + bytes(range(256)))
    pieces = [packet[i:i + 64] for i in range(0, len(packet), 64)]
    if damage == 'missing':
        del pieces[1]
    elif damage == 'duplicate':
        pieces.insert(1, pieces[1])
    else:
        pieces[1] = b'X' * len(pieces[1])
    buffer = bytearray()
    decoded = []
    for piece in pieces + [packet[i:i + 64] for i in range(0, len(packet), 64)]:
        buffer.extend(piece)
        decoded.extend(protocol._deframe(buffer))
    assert decoded == [packet[4:-4]]


def test_deframe_does_not_parse_frames_embedded_in_file_content():
    embedded = protocol._frame(b'E')
    packet = protocol._frame(b'D' + struct.pack('!Q', 0) + embedded + b'x' * 200)
    buffer = bytearray(packet[:64])
    assert list(protocol._deframe(buffer)) == []
    buffer.extend(packet[64:])
    assert list(protocol._deframe(buffer)) == [packet[4:-4]]


def test_resume_cannot_skip_unsent_blocks_after_handshake(tmp_path):
    src = tmp_path / "source"
    src.write_bytes(b"0123456789")
    with src.open("rb") as f:
        sender = protocol.Sender(f, 4)
        sender.get_next_packet()
        sender.receive(protocol._frame(b"A" + bytes(8)))
        first = sender.get_next_packet()
        sender.receive(protocol._frame(b"R" + struct.pack("!Q", 9)))
        assert sender.peek_retransmit() == first
        assert sender.acked_offset == 0


@pytest.mark.parametrize("new_data", [b"", b"longer"])
def test_sender_rejects_size_change(tmp_path, new_data):
    src = tmp_path / "source"
    src.write_bytes(b"abc")
    with src.open("rb") as f:
        sender = protocol.Sender(f, 4)
        sender.get_next_packet()
        sender.receive(protocol._frame(b"A" + bytes(8)))
        src.write_bytes(new_data)
        with pytest.raises(OSError, match="size changed"):
            sender.get_next_packet()


def test_receiver_recovers_from_false_length_in_damaged_binary_data(tmp_path):
    src = tmp_path / "source"
    dst = tmp_path / "target"
    src.write_bytes(bytes(256) + b"\x00\x00\xff\xffD" + b"o" * 256)
    with src.open("rb") as f:
        sender = protocol.Sender(f, 1024)
        receiver = protocol.Receiver(dst)
        sender.receive(receiver.receive(sender.get_next_packet()))
        frame = sender.get_next_packet()
        pieces = [frame[i:i + 64] for i in range(0, len(frame), 64)]
        # A lost fragment leaves an apparent 65535-byte DATA header.
        for piece in pieces[:1] + pieces[2:] + pieces:
            sender.receive(receiver.receive(piece))
        assert sender.acked_offset == src.stat().st_size
        sender.receive(receiver.receive(sender.get_next_packet()))
        assert sender.is_finished()
    assert dst.read_bytes() == src.read_bytes()


def test_sender_can_process_ack_after_incomplete_data_header(tmp_path):
    src = tmp_path / "source"
    src.write_bytes(b"data")
    with src.open("rb") as f:
        sender = protocol.Sender(f)
        sender.get_next_packet()
        sender.receive(struct.pack("!I", 500) + b"D" + bytes(8))
        sender.receive(protocol._frame(b"A" + bytes(8)))
        assert sender.state == "sending"
        packet = sender.get_next_packet()
        sender.receive(protocol._frame(b"R" + bytes(8)))
        assert sender.peek_retransmit() == packet
