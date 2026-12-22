"""Zmodem-like protocol implementation baked into the repo.

This module implements enough of the ZMODEM protocol to support
"true" behaviour for file transfers over the MeshCore link: header
exchange, checksum validation, block retransmission, and resumable
downloads.  It is *not* a line-for-line port of the full Zmodem
specification, but it provides a bi‑directional framed protocol that
behaves like Zmodem from the point of view of the surrounding code.

The public API mimics the previous third‑party library: ``Sender``
and ``Receiver`` objects expose ``get_next_packet()``, ``is_finished()``
and ``receive(data)``.  The latter method returns optional bytes which
should be sent back to the peer (control/ack frames).
"""

import os
import struct
import zlib
import logging

MAX_FRAME_PAYLOAD = 1024 * 1024

# packet types
_START = b'S'      # <filename_len:uint16><filename><filesize:uint64>
_DATA = b'D'       # <offset:uint64><payload>
_ACK = b'A'        # <offset:uint64>
_RESUME = b'R'     # <offset:uint64>
_END = b'E'

# framing helpers: length prefix (uint32) + payload + crc32


def _frame(payload: bytes) -> bytes:
    length = struct.pack("!I", len(payload))
    crc = struct.pack("!I", zlib.crc32(payload) & 0xFFFFFFFF)
    return length + payload + crc


def _plausible_header(buffer, pos, length, control_only, data_limit):
    tp = buffer[pos + 4:pos + 5]
    if tp in (_ACK, _RESUME):
        return length == 9
    if tp == _END:
        return length == 1
    if control_only:
        return False
    if tp == _DATA:
        return length >= 9 and (data_limit is None or length - 9 <= data_limit)
    if tp == _START and 11 <= length <= 11 + 65535:
        return pos + 7 > len(buffer) or length == 11 + struct.unpack_from("!H", buffer, pos + 5)[0]
    return False


def _deframe(buffer: bytearray, *, control_only=False, data_limit=None):
    """Yield CRC-checked frames and recover after damaged fragments.

    Preserve a valid incomplete leading frame: binary file content may itself
    contain framed bytes. Only search inside it after its CRC has failed.
    """
    while len(buffer) >= 4:
        pending = None
        found = False
        for pos in range(len(buffer) - 3):
            length = struct.unpack_from("!I", buffer, pos)[0]
            if not 1 <= length <= MAX_FRAME_PAYLOAD:
                continue
            if pos + 4 == len(buffer):
                pending = pos if pending is None else pending
                break
            if not _plausible_header(buffer, pos, length, control_only, data_limit):
                continue
            end = pos + 4 + length
            if end + 4 > len(buffer):
                if pos == 0:
                    return
                pending = pos if pending is None else pending
                continue
            payload = bytes(buffer[pos + 4:end])
            expected = struct.unpack_from("!I", buffer, end)[0]
            if zlib.crc32(payload) & 0xFFFFFFFF != expected:
                continue
            del buffer[:end + 4]
            yield payload
            found = True
            break
        if not found:
            if pending is not None:
                del buffer[:pending]
            elif len(buffer) == 4 and struct.unpack("!I", buffer)[0] > MAX_FRAME_PAYLOAD:
                buffer.clear()
            else:
                # Keep a partial length prefix that may begin the next frame.
                del buffer[:-3]
            break


def parse_start_header(data: bytes, *, verify_crc=False):
    """Return ``(filename, size)`` if *data* begins with a START frame.

    Set verify_crc when accepting a new transfer. Header-only inspection
    is also supported for callers that have not received the trailer yet.
    """
    if not data or len(data) < 7:
        return None
    if data[4:5] != _START:
        return None
    frame_len = struct.unpack("!I", data[:4])[0]
    name_len = struct.unpack("!H", data[5:7])[0]
    if frame_len != 1 + 2 + name_len + 8:
        return None
    if len(data) < 7 + name_len + 8:
        return None
    if verify_crc:
        end = 4 + frame_len
        if len(data) < end + 4 or zlib.crc32(data[4:end]) != struct.unpack_from("!I", data, end)[0]:
            return None
    try:
        filename = data[7:7 + name_len].decode("utf-8")
    except UnicodeDecodeError:
        return None
    size = struct.unpack("!Q", data[7 + name_len:7 + name_len + 8])[0]
    return filename, size


class Sender:
    def __init__(self, fobj, chunk_size: int = 256):
        if not isinstance(chunk_size, int) or not 1 <= chunk_size <= MAX_FRAME_PAYLOAD - 9:
            raise ValueError("chunk_size is outside the protocol payload limit")
        self.fobj = fobj
        self.chunk_size = chunk_size
        self.filesize = os.fstat(fobj.fileno()).st_size
        self.filename = os.path.basename(fobj.name)
        self.offset = 0
        self.acked_offset = 0
        self._finished = False
        self._queue = []      # outgoing packet queue
        self._inbuf = bytearray()
        self._last_packet = b""
        self.last_payload_bytes = 0
        self.state = 'init'

    def is_finished(self):
        return self._finished

    def peek_retransmit(self):
        """Last packet, if still waiting for an ACK/END confirmation."""
        if self.state in ('waiting_ack', 'waiting_end_ack') and self._last_packet:
            return self._last_packet
        return b""

    def _emit(self, packet, payload_bytes=0):
        self._last_packet = packet
        self.last_payload_bytes = payload_bytes
        return packet

    def get_next_packet(self):
        if self._queue:
            return self._emit(self._queue.pop(0))
        if self.state == 'init':
            # send START header
            encoded_name = self.filename.encode('utf-8')
            if len(encoded_name) > 65535:
                raise ValueError("filename is too long for protocol header")
            payload = (
                _START
                + struct.pack("!H", len(encoded_name))
                + encoded_name
            )
            payload += struct.pack("!Q", self.filesize)
            self.state = 'waiting_ack'
            return self._emit(_frame(payload))
        if self.state == 'sending':
            # ensure file position matches current offset
            self.fobj.seek(self.offset)
            remaining = self.filesize - self.offset
            data = self.fobj.read(min(self.chunk_size, remaining + 1))
            if len(data) > remaining or (remaining and not data):
                raise OSError("File size changed during transfer")
            if not remaining:
                self.state = 'waiting_end_ack'
                return self._emit(_frame(_END))
            payload = _DATA + struct.pack("!Q", self.offset) + data
            self.offset += len(data)
            self.state = 'waiting_ack'
            return self._emit(_frame(payload), len(data))
        if self.state in ('finished', 'waiting_end_ack', 'waiting_ack'):
            return b""
        return b""

    def receive(self, data: bytes):
        """Process incoming response from remote and return any packet to send."""
        if not data:
            return b""
        self._inbuf.extend(data)
        out = b""
        for payload in _deframe(self._inbuf, control_only=True):
            tp = payload[:1]
            if tp == _ACK:
                self._on_ack(payload)
            elif tp == _RESUME:
                self._on_resume(payload)
            elif payload == _END and self.state == 'waiting_end_ack':
                self.state = 'finished'
                self._finished = True
            # other control frames ignored
        return out

    def _on_ack(self, payload):
        if len(payload) != 9 or self.state != 'waiting_ack':
            logging.debug("Sender.receive: short ACK frame ignored")
            return
        off = struct.unpack("!Q", payload[1:9])[0]
        # Only an ACK for the outstanding block can advance the sender.
        if off != self.offset or off < self.acked_offset:
            logging.debug(
                "Sender.receive: stale ACK ignored (off=%d acked=%d)",
                off, self.acked_offset)
            return
        self.acked_offset = off
        self.state = 'sending'

    def _on_resume(self, payload):
        if len(payload) != 9 or self.state not in ('waiting_ack', 'waiting_end_ack'):
            logging.debug("Sender.receive: short RESUME frame ignored")
            return
        off = struct.unpack("!Q", payload[1:9])[0]
        # Reject invalid offsets and requests older than confirmed progress.
        # Only the initial START negotiation can skip a pre-existing prefix.
        if off > self.filesize or (self.offset and off > self.offset):
            return
        if off < self.acked_offset or (self.offset and off == self.acked_offset):
            logging.debug(
                "Sender.receive: stale RESUME ignored (off=%d acked=%d)",
                off, self.acked_offset)
            return
        self.acked_offset = off
        self.offset = off
        self.state = 'sending'


class Receiver:
    def __init__(self, fobj_or_path, max_file_size=None):
        """Accept either a file-like object or a filepath string.

        If a path is provided, the Receiver will open/close the file as
        appropriate during the transfer to support resume logic without the
        caller pre-opening the file (which could truncate it).
        """
        if isinstance(fobj_or_path, (str, os.PathLike)):
            self.filepath = os.fspath(fobj_or_path)
            self.fobj = None
        else:
            self.filepath = None
            self.fobj = fobj_or_path
        self._inbuf = bytearray()
        self._queue = []
        self.state = 'waiting'   # waiting for START header
        self.offset = 0
        self.expected_size = None
        self.filename = None
        self.max_file_size = max_file_size

    def is_finished(self):
        return self.state == 'done'

    def receive(self, data: bytes):
        """Feed incoming data; returns an ack/resume packet if appropriate."""
        if not data:
            return b""
        self._inbuf.extend(data)
        out = b""
        for payload in _deframe(self._inbuf, data_limit=self.expected_size):
            tp = payload[:1]
            if tp == _START:
                out += self._on_start(payload)
            elif tp == _DATA and self.state == 'receiving':
                out += self._on_data(payload)
            elif payload == _END and self.state == 'receiving':
                out += self._on_end()
            elif payload == _END and self.state == 'done':
                out += _frame(_END)
        return out

    def _close_fobj(self):
        if not self.fobj:
            return
        try:
            self.fobj.close()
        except Exception:
            pass
        self.fobj = None

    def _on_start(self, payload):
        if len(payload) < 11:
            logging.debug("Receiver.receive: short START frame ignored")
            return b""
        name_len = struct.unpack("!H", payload[1:3])[0]
        if len(payload) != 3 + name_len + 8:
            logging.debug("Receiver.receive: truncated START frame ignored")
            return b""
        try:
            filename = payload[3:3 + name_len].decode("utf-8")
        except UnicodeDecodeError:
            return b""
        size = struct.unpack("!Q",
                             payload[3 + name_len:3 + name_len + 8])[0]
        if self.max_file_size and size > self.max_file_size:
            raise ValueError("Advertised size exceeds max_file_size_bytes")
        if self.state != 'waiting':
            if filename == self.filename and size == self.expected_size:
                return _frame(_RESUME + struct.pack("!Q", self.offset))
            return b""
        self.filename = filename
        self.expected_size = size
        # Keep caller-supplied handles open. Reopening by name would lose
        # exclusive creation and could switch to a different file.
        if self.filepath:
            self.fobj = open(self.filepath, "ab")
        if self.fobj.seekable():
            existing = self.fobj.seek(0, os.SEEK_END)
            if existing and existing < size:
                self.offset = existing
            else:
                self.fobj.seek(0)
                self.fobj.truncate(0)
        self.state = 'receiving'
        response = _RESUME if self.offset else _ACK
        return _frame(response + struct.pack("!Q", self.offset))

    def _on_data(self, payload):
        if len(payload) < 9:
            logging.debug("Receiver.receive: short DATA frame ignored")
            return b""
        off = struct.unpack("!Q", payload[1:9])[0]
        chunk = payload[9:]
        if self.expected_size is not None and off + len(chunk) > self.expected_size:
            return _frame(_RESUME + struct.pack("!Q", self.offset))
        if off != self.offset:
            return _frame(_RESUME + struct.pack("!Q", self.offset))
        if self.fobj.write(chunk) != len(chunk):
            raise OSError("Incomplete file write")
        self.fobj.flush()
        self.offset += len(chunk)
        return _frame(_ACK + struct.pack("!Q", self.offset))

    def _on_end(self):
        if self.expected_size is not None and self.offset != self.expected_size:
            return _frame(_RESUME + struct.pack("!Q", self.offset))
        if self.fobj:
            self.fobj.close()
            self.fobj = None
        self.state = 'done'
        return _frame(_END)
