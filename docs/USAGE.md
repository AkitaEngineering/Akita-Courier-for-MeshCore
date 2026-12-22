# Using Akita Courier for MeshCore

[Install Courier](../README.md#install-on-both-computers) on each computer.
Start the receiver before sending. A one-time `send` or `receive` waits for
that operation to finish, then exits. Running Courier without a command
starts a continuous listener.

```text
meshcore-courier [options] [command] [arguments]
```

The installed commands `meshcore-courier` and `akita-courier-meshcore` run the
same program. From a checkout with dependencies installed, you can also use
`python akita_courier_meshcore.py` or `python -m akita_courier_meshcore`.

## Connect a radio

Put global options before the command. Omit them to use the
[configuration file](CONFIGURATION.md).

```bash
meshcore-courier --mesh-type serial --serial-port /dev/ttyUSB0 --serial-baud 115200
meshcore-courier --mesh-type tcp --tcp-host 192.168.1.50 --tcp-port 4403
```

Each example starts a listener. For Windows serial connections, use the
device's port name, such as `--serial-port COM3`. For TCP, use the address
and port of your MeshCore companion or bridge.

| Option | Purpose |
| --- | --- |
| `--config PATH` | Read a specific JSON configuration or create it if missing. |
| `--mesh-type serial` or `--mesh-type tcp` | Choose the radio connection. |
| `--serial-port PORT`, `--serial-baud RATE` | Set the serial device and speed. |
| `--tcp-host HOST`, `--tcp-port PORT` | Set the companion endpoint. |
| `--control-host HOST`, `--control-port PORT` | Set the local address for `status` and `cancel`. |
| `--help`, `--version` | Show usage or the installed version without connecting. |

## Send a file

On the receiving computer, choose the destination path for the next file
from an allowed sender. The receiver waits for the transfer even when
`auto_receive` is disabled.

```bash
meshcore-courier receive reports/survey.csv
```

On the sending computer, use a MeshCore contact name or a unique key prefix.
These commands are alternatives. Single quotes prevent a shell from
interpreting the `!` in the prefix.

```bash
meshcore-courier send BaseCamp survey.csv
meshcore-courier send '!aabbccddeeff' survey.csv
```

The sender reports progress as the receiver acknowledges blocks. If a
message goes missing, Courier retries the unacknowledged frame. See the
[example transfer](../README.md#send-your-first-file) for the two terminal views.

## Resume or replace a file

A regular `receive` refuses to overwrite an existing file. Choose one of
the following approaches when a destination already exists.

- **Resume a known partial file** with `meshcore-courier receive reports/survey.csv --resume`.
  Repeat the original `send` command on the other computer. Courier resumes
  at the existing file length. The partial file must be smaller than the
  incoming file. Its existing bytes are trusted, so only use this option
  when you know they came from the same source file.
- **Replace a file** with `meshcore-courier receive reports/survey.csv --overwrite`.
  Courier writes to a temporary file and replaces the destination after
  the transfer completes.

The two flags are mutually exclusive. Resume works only for individual files.

## Transfer a directory

At the receiving station, name the directory where Courier should extract
the archive. Use `--directory` when the destination does not exist yet.

```bash
meshcore-courier receive station-logs/ --directory
```

At the sending station, pass a directory to `send`.

```bash
meshcore-courier send BaseCamp logs/
```

Courier packages the contents as a ZIP, preserving empty subdirectories
and skipping symlinks. After reception, it checks archive paths, sizes
and CRCs before extraction. Existing files block extraction unless you
specify `--overwrite`. The configured size limit applies to the ZIP and
the total uncompressed contents.

## Run an unattended receiver

Set [allowed senders and limits](CONFIGURATION.md#receiving-files) in the
configuration before starting the listener. An empty sender list permits
all senders.

```bash
meshcore-courier
```

With `auto_receive` enabled, the listener saves files under `incoming/` by
default. It adds a numeric suffix to avoid overwriting an existing file,
for example `survey-1.csv`. A directory transfer stays in ZIP form.
Stop the listener with **Ctrl+C**.

## Inspect or cancel a transfer

From a second terminal on the same computer, use the same configuration
and control address as the running process.

```bash
meshcore-courier status
meshcore-courier status 1
meshcore-courier cancel 1
```

The first command lists active transfers as JSON. In this example,
`1` is the numeric ID from `[Tx-1]` or `[Rx-1]`. The next two commands
inspect and cancel that transfer. These commands use the local control
socket and leave the radio connection with the running process.

| Exit code | Meaning |
| --- | --- |
| `0` | The operation succeeded. |
| `1` | The operation failed, timed out or was cancelled. |
| `2` | An argument or configuration setting was invalid. |

## How messages travel

[Courier's transfer protocol](../courier_protocol.py) uses a length, a
frame type, payload bytes and a CRC32. The receiver acknowledges byte
offsets, allowing the sender to ignore stale replies and retry missing
blocks. [The MeshCore transport](../mesh_transport.py) fragments frames
for the companion's text API. Each message carries an `AZM1:` prefix
followed by base64-encoded bytes, including the two-byte application port.
The prefix and frame format are unchanged by the rename.
