# Akita Courier for MeshCore changelog

## Unreleased

- Rename the project and repository to Akita Courier for MeshCore. Install
  `akita-courier-meshcore` from the checkout and run `meshcore-courier`.
- Read `akita_courier_meshcore_config.json` and `courier_app_port` while
  accepting the previous settings. Preserve the `AZM1:` radio format.
  See [the upgrade guide](docs/CONFIGURATION.md#upgrading-an-existing-installation).
- Show the product name in CLI help and version output. Separate progress
  from the completion message and illustrate both ends of a transfer in
  the [README](README.md).
- Limit binary fragments to 114 bytes to fit the companion firmware's
  160-byte direct message limit. Load contacts on connection and distinguish
  identical fragments sent in the same second.
- Apply sender restrictions to explicit receives as well as the daemon.
  Malformed configuration now stops startup without changing the file.
- Make `receive --overwrite` replace the destination only after the last block
  is received. Use `receive --resume` for a known partial file.
- Recover after failed receiver replies, reject impossible frame lengths,
  and let acknowledgements wake the sender immediately.
- Check ZIP contents before extraction and clean up cancelled directory
  transfers. Bound waits on the local control socket.
- Exercise CLI transfers with the installed MeshCore client and simulated
  TCP companion radios in CI.
- Recover from failed sends and lost or duplicated data fragments. Prevent
  stale ACKs, repeated STARTs, and premature ENDs from advancing or resetting
  transfers. Running receivers can repeat a lost final confirmation.
- Assemble and validate complete START headers before selecting filenames or
  accepting file sizes. Enforce advertised sizes before writing data.
- Serialize outgoing frame fragments, route active peers before waiting receive
  slots, report payload progress, and stop send tasks when canceled. Outbound
  retries no longer keep an unresponsive peer alive indefinitely.
- Reject ZIP paths escaping through existing symlinks, preserve empty
  directories, and enforce uncompressed size limits when sending directories.
  Canceled directory transfers are not extracted.
- Reject null, boolean, and non-finite numeric configuration values. Return
  nonzero CLI exit codes for failed operations and invalid configuration.
- Add protocol and application fault-injection regression tests and isolate
  test fixtures from files in the developer's checkout.

## 1.0.0 - 2026-08-17

- Support MeshCore 2.3.7 with `create_serial(port, baudrate=...)`,
  `create_tcp(host, port)`, `disconnect()`, contact resolution, and
  `start_auto_message_fetching()`.
- Send file chunks as `AZM1:` + base64 text so they
  survive companion `send_msg(dst, msg: str)` and stay distinct from chat.
- Inbound events read MeshCore `{pubkey_prefix, text}` (legacy Meshtastic-style
  `decoded.payload` is still accepted).
- Auto-reconnect is enabled on serial and TCP companion connections.
- Daemon auto-receive writes inbound files into `incoming_dir` using the
  advertised filename. Optional `allowed_senders` allowlist.
- Receive-side `max_file_size_bytes` enforcement (default 1 MiB). Set `0` to
  disable. Oversized advertised files are rejected before write. Directory
  extracts also refuse archives whose uncompressed size exceeds the cap.
- Stop-and-wait ACKs between DATA blocks, with timed retransmission of the
  last unacked packet.
- Invalid JSON configs are no longer overwritten with defaults.
- Legacy `mesh_packet_chunk_size` values above the encoded TXT_MSG limit are
  clamped instead of aborting startup.
- Packaged as version `1.0.0` (`pyproject.toml`, `--version`, console script).
- CI runs on Python 3.10 and 3.12 and fails on flake8 findings.

### Additional fixes included in 1.0.0

- Validate ZIP entries with `_safe_extract_zip()` before extraction.
- Move MD5 calculations off the event loop with `asyncio.to_thread`.
- Seek to acknowledged offsets when resuming or retransmitting a file.
- Validate configuration and report invalid paths, missing MeshCore clients
  and file-open failures.
- Clean up temporary ZIP files on exit and add optional `cleanup` flags to
  directory transfers.
- Copy transfer entries before modifying them during iteration.
