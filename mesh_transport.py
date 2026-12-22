"""MeshCore 2.3.7 transport helpers.

Companion ``send_msg`` takes a UTF-8 text body, not raw radio bytes. File
chunks are therefore framed as ``AZM1:`` plus base64 so they survive that
API and stay distinguishable from ordinary chat.

The companion firmware checks the UTF-8 text against MAX_TEXT_LEN in
src/helpers/BaseChatMesh.h (10 blocks of 16 bytes). The encoded body is ASCII.
"""

import base64
import os
import re
import struct

AZM_PREFIX = "AZM1:"
MESHCORE_MAX_TEXT_CHARS = 160
APP_PORT_HEADER_FORMAT = "!H"
APP_PORT_HEADER_SIZE = struct.calcsize(APP_PORT_HEADER_FORMAT)


def max_binary_chunk_size(max_text=MESHCORE_MAX_TEXT_CHARS, prefix=AZM_PREFIX):
    """Largest binary blob whose encoded form fits in a MeshCore text body."""
    usable = max_text - len(prefix)
    if usable < 4:
        return 0
    return (usable // 4) * 3


MESHCORE_MAX_BINARY_CHUNK = max_binary_chunk_size()


def encoded_length(n_binary, prefix=AZM_PREFIX):
    return len(prefix) + 4 * ((n_binary + 2) // 3)


def encode_mesh_message(chunk: bytes) -> str:
    if not isinstance(chunk, (bytes, bytearray)):
        raise TypeError("chunk must be bytes")
    return AZM_PREFIX + base64.b64encode(bytes(chunk)).decode("ascii")


def decode_mesh_message(text):
    if not isinstance(text, str) or not text.startswith(AZM_PREFIX):
        return None
    try:
        return base64.b64decode(text[len(AZM_PREFIX):], validate=True)
    except (ValueError, TypeError):
        return None


def parse_inbound_event(event):
    """Normalize a MeshCore (or legacy) inbound event into {source, data}.

    ``data`` is the binary mesh chunk, including the 2-byte app-port header
    when the peer used this transport.
    """
    payload = getattr(event, "payload", event)
    if not isinstance(payload, dict):
        return None

    src = payload.get("pubkey_prefix") or payload.get("from") or payload.get("from_num")
    if src is None or not str(src).strip():
        return None
    src = str(src).strip()

    text = payload.get("text")
    if isinstance(text, str):
        data = decode_mesh_message(text)
        if data:
            return {"source": src, "data": data}

    decoded = payload.get("decoded") or {}
    raw = decoded.get("payload") if isinstance(decoded, dict) else None
    if isinstance(raw, (bytes, bytearray)) and raw:
        return {"source": src, "data": bytes(raw)}
    if isinstance(text, (bytes, bytearray)) and text:
        return {"source": src, "data": bytes(text)}
    return None


def is_command_error(result, error_type):
    if result is None:
        return False
    result_type = getattr(result, "type", None)
    if result_type is None:
        return False
    return result_type == error_type


def resolve_destination(mesh, dest):
    """Map a name, ``!``-prefixed id, or key prefix to a MeshCore contact."""
    if not isinstance(dest, str) or not dest or mesh is None:
        return dest
    key = dest.removeprefix("!")
    getter = getattr(mesh, "get_contact_by_name", None)
    if callable(getter) and key == dest:
        contact = getter(dest)
        if contact:
            return contact
    prefix_getter = getattr(mesh, "get_contact_by_key_prefix", None)
    if callable(prefix_getter) and key:
        contact = prefix_getter(key)
        if contact:
            return contact
    return key


def sanitize_filename(name):
    if not name:
        return None
    name = os.path.basename(str(name).replace("\\", "/")).strip()
    if not name or name in (".", "..") or "\x00" in name:
        return None
    return name


def _is_hex(value):
    return re.fullmatch(r"[0-9a-f]+", value) is not None


def peer_matches(stored, src):
    """True if an inbound pubkey prefix/name refers to *stored* destination."""
    if stored is None or src is None:
        return False
    src = str(src).lstrip("!").lower()
    if not src:
        return False
    if isinstance(stored, dict):
        key = stored.get("public_key") or stored.get("public_key_hex")
        if key and _is_hex(src):
            return str(key).lower().startswith(src)
        return any(src == str(stored.get(field, "")).lower() for field in ("adv_name", "name"))
    token = str(stored).lstrip("!").lower()
    return src == token or (_is_hex(src) and _is_hex(token)
                            and (src.startswith(token) or token.startswith(src)))


def sender_is_allowed(src, allowed_senders, mesh=None):
    """Match complete names or configured prefixes of the incoming public key."""
    if src is None:
        return False
    src = str(src).strip().lstrip("!").lower()
    if not src:
        return False
    if not allowed_senders:
        return True
    # The companion supplies only the first six bytes in inbound messages.
    # Consult its contact list for names and longer configured keys.
    lookup = getattr(mesh, "get_contact_by_key_prefix", None)
    contact = lookup(src) if callable(lookup) and _is_hex(src) else None
    key = str(contact.get("public_key", "")).lower() if contact else src
    name = str(contact.get("adv_name", "")).lower() if contact else ""
    for allowed in allowed_senders:
        token = str(allowed).strip().lstrip("!").lower()
        if not token:
            continue
        if src == token or (not allowed.startswith("!") and name == token):
            return True
        if _is_hex(token) and _is_hex(key) and key.startswith(token):
            return True
    return False
