# Akita Courier for MeshCore

Send files and folders to a [MeshCore](https://github.com/meshcore-dev/MeshCore)
contact from the command line. Courier splits each transfer into short radio
messages, checks each frame with CRC32 and retries unacknowledged data. If
a link drops, you can resume a partially received file.

![Field sends survey.csv to BaseCamp with meshcore-courier. The progress bar reaches 100% and the transfer completes.](docs/screenshots/send.png)

*Field sends a 3,289-byte survey to BaseCamp. Both screenshots show the actual
CLI connected to [simulated TCP companions](tests/test_companion.py).
The speed shown is for this local test.*

## Install on both computers

Use Python 3.10 or newer and a MeshCore companion radio at each end.
The radio can connect over USB serial or TCP. Make sure the sender's radio
has the receiving station in its contact list.

```bash
git clone https://github.com/AkitaEngineering/Akita-Courier-for-MeshCore.git
cd Akita-Courier-for-MeshCore
python -m venv .venv
source .venv/bin/activate
python -m pip install .
meshcore-courier --version
```

On Windows, use `.venv\Scripts\Activate.ps1` in PowerShell to activate the
environment. Installation includes the MeshCore Python client and the
`tqdm` progress bar.

Already have a checkout or a configuration file? See the
[upgrade instructions](docs/CONFIGURATION.md#upgrading-an-existing-installation).

## Send your first file

**At BaseCamp**, start the receiver first. Choose a new filename on disk.

```bash
meshcore-courier receive survey.csv
```

**At Field**, send the local file. Replace `BaseCamp` with the receiving
radio's contact name or a unique public key prefix.

```bash
meshcore-courier send BaseCamp survey.csv
```

![BaseCamp receives survey.csv, reports the same byte count and checksum, and displays the first two survey records.](docs/screenshots/receive.png)

The receiver saves the file at the path you chose. Both terminals print the
byte count and checksum so you can compare the copies.

## Set up your radio

Courier defaults to `/dev/ttyUSB0` at 115200 baud. Put connection options
**before** the command to override those settings for one run.

```bash
meshcore-courier --serial-port /dev/ttyACM0 receive survey.csv
meshcore-courier --mesh-type tcp --tcp-host 192.168.1.50 --tcp-port 4403 send BaseCamp survey.csv
```

For persistent settings, edit `akita_courier_meshcore_config.json` in the
working directory. Courier creates it on first use. You can also start from
the [example configuration](akita_courier_meshcore_config.json.example)
or pass `--config path/to/file.json`.

**By default, any sender can offer a file.** Set `allowed_senders` to the
contact names or key prefixes you accept before leaving a receiver unattended.
The default size limit is **1 MiB**. Small files take less airtime.

## Common tasks

| Task | Command |
| --- | --- |
| Listen continuously and save files under `incoming/` | `meshcore-courier` |
| Resume a known partial copy of the same file | `meshcore-courier receive survey.csv --resume` |
| Send a folder as a ZIP archive | `meshcore-courier send BaseCamp logs/` |
| Receive and extract a folder | `meshcore-courier receive logs/ --directory` |
| Check active transfers from another terminal | `meshcore-courier status` |
| Cancel transfer 1 | `meshcore-courier cancel 1` |

## Documentation

- [Command guide](docs/USAGE.md) covers contacts, resume, overwrites and transfer status.
- [Configuration](docs/CONFIGURATION.md) covers connection settings, limits and running a service.
- [Field examples](USE_CASES.md) show what to send over a low-bandwidth mesh.
- [Contributing](CONTRIBUTING.md) explains how to run the tests without radio hardware.
- [Changelog](CHANGELOG.md) records changes and compatibility notes.

## License

Copyright (C) 2025-2026 Akita Labs Inc., Niagara Falls, Ontario, Canada.
[Akita Engineering](https://akitaengineering.com) develops this program as
the research and development division of Akita Labs Inc.

Akita Courier for MeshCore is distributed under the
[GNU General Public License, version 3 only](LICENSE) (GPL-3.0-only).
See the [project license notice](LICENSE_NOTICE.md).
