# Configuring Akita Courier for MeshCore

Courier reads `akita_courier_meshcore_config.json` from the current working
directory. A command that needs settings creates the file if it is missing.
To edit settings before connecting, copy the
[example file](../akita_courier_meshcore_config.json.example) in a new checkout.

```bash
cp -n akita_courier_meshcore_config.json.example akita_courier_meshcore_config.json
```

For a separate station profile, pass `--config` before the command.

```bash
meshcore-courier --config station.json receive survey.csv
```

Each profile is a JSON object. Omitted settings use the defaults below.
Command-line options override settings for one run. Invalid JSON stops
startup with exit code `2` and leaves the file untouched.

## Upgrading an existing installation

Keep the original configuration, particularly any sender restrictions.
When no `--config` is supplied, Courier reads the previous default file
`akita_zmodem_meshcore_config.json` if the new default is absent. It
recognizes `zmodem_app_port` in any profile. The new filename and the
`courier_app_port` key take precedence if both are present.

1. Update the remote in an existing checkout and pull the renamed project.

   ```bash
   git remote set-url origin https://github.com/AkitaEngineering/Akita-Courier-for-MeshCore.git
   git pull --ff-only
   ```

2. In the project's virtual environment, replace the previous package.
   If you moved the checkout, create a fresh environment using the
   [installation guide](../README.md#install-on-both-computers).

   ```bash
   python -m pip uninstall akita-zmodem-meshcore
   python -m pip install .
   meshcore-courier --version
   ```

3. Update scripts and service units to call `meshcore-courier`. Python
   integrations can import `AkitaCourierMeshCore` from
   `akita_courier_meshcore`. The frame implementation is now
   `courier_protocol.py`.
4. To adopt the new names, rename your existing configuration to
   `akita_courier_meshcore_config.json` and change the port key to
   `courier_app_port`. Keep the same numeric value on both stations.

The radio message prefix `AZM1:` and the frame layout stay the same.
Peers using that format can continue to exchange files.

## Radio connection

| Setting | Default | Purpose |
| --- | --- | --- |
| `mesh_connection_type` | `"serial"` | Use `"serial"` or `"tcp"`. |
| `mesh_serial_port` | `"/dev/ttyUSB0"` | Device path or Windows port such as `COM3`. |
| `mesh_serial_baud` | `115200` | Positive integer matching the radio's baud rate. |
| `mesh_tcp_host` | `"127.0.0.1"` | Host running the MeshCore companion TCP service. |
| `mesh_tcp_port` | `4403` | Port of that service, from 1 to 65535. |

A USB radio on Linux might use the following profile.

```json
{
    "mesh_connection_type": "serial",
    "mesh_serial_port": "/dev/ttyACM0",
    "mesh_serial_baud": 115200,
    "allowed_senders": ["Field"]
}
```

For a companion on the local network, use its actual host and TCP port.

```json
{
    "mesh_connection_type": "tcp",
    "mesh_tcp_host": "192.168.1.50",
    "mesh_tcp_port": 4403,
    "allowed_senders": ["Field", "!aabbccddeeff"]
}
```

To try another connection for a single transfer, use the
[connection options](USAGE.md#connect-a-radio).

```bash
meshcore-courier --mesh-type tcp --tcp-host 192.168.1.50 --tcp-port 6500 send BaseCamp survey.csv
```

## Receiving files

| Setting | Default | Purpose |
| --- | --- | --- |
| `auto_receive` | `true` | Save incoming transfers when running without a command. A one-time `receive` still works if this is `false`. |
| `incoming_dir` | `"incoming"` | Folder for unattended reception. Relative paths start at the working directory. Courier creates the folder when needed. |
| `allowed_senders` | `[]` | Accept all senders by default. Supply a list of contact names or public key prefixes to restrict reception. |
| `max_file_size_bytes` | `1048576` | Limit sent and received files to 1 MiB by default. Applies to ZIPs and their uncompressed contents. Set to `0` to disable. |

The sender list applies to both listeners and one-time receives. Use
`!` before a key prefix to distinguish it from a name. Courier loads the
radio's contact list when it connects and uses it to match names and
longer keys. Acknowledgements for outgoing transfers remain enabled.

## Transfer settings

| Setting | Default | Purpose |
| --- | --- | --- |
| `courier_app_port` | `2001` | Two-byte application identifier, from 0 to 65535. Both stations must use the same value. |
| `chunk_size` | `256` | File bytes per acknowledged data block, from 1 to 4096. |
| `mesh_packet_chunk_size` | `114` | Binary bytes per message including the application port, from 18 to 114. Larger values are clamped with a warning. |
| `timeout` | `120` | Seconds without progress before cancellation. Retrying the same data does not extend this timer. |
| `retransmit_timeout_s` | `8` | Seconds to wait before retrying an unacknowledged frame. |
| `tx_delay_ms` | `150` | Delay in milliseconds between fragments to limit radio traffic. |
| `min_tx_delay_ms` | `50` | Minimum permitted delay under normal operation. |
| `allow_unsafe_tx_delay` | `false` | Allow shorter delays for controlled testing. Leave disabled on shared networks. |
| `max_consecutive_send_failures` | `5` | Cancel after this many consecutive companion send failures. |
| `max_inbound_queue` | `128` | Maximum queued messages. Courier logs a warning and drops additional messages if the queue fills. |

The default fragment holds 112 bytes of a protocol frame and the two-byte
port. After base64 encoding and the `AZM1:` prefix, it occupies 157 of the
companion's 160 text bytes. See [how messages travel](USAGE.md#how-messages-travel).

## Local control

| Setting | Default | Purpose |
| --- | --- | --- |
| `control_host` | `"127.0.0.1"` | Local interface for control requests. Keep it on loopback for local use. |
| `control_port` | `8765` | TCP port for `status` and `cancel`. Setting it to `0` asks the OS to assign a port. |

Use the address printed at startup when querying a process. For example,
if it reports port 8766, run `meshcore-courier --control-port 8766 status`.

## Run a listener with systemd

This example assumes an installation in
`/opt/akita/Akita-Courier-for-MeshCore/.venv` and a service account named
`akita`. Adjust the paths and account for your system. Give the account
access to the radio, the configuration and the incoming directory.
Save the unit as `/etc/systemd/system/meshcore-courier.service`.

```ini
[Unit]
Description=Akita Courier for MeshCore
After=network.target

[Service]
User=akita
Group=akita
WorkingDirectory=/opt/akita/Akita-Courier-for-MeshCore
ExecStart=/opt/akita/Akita-Courier-for-MeshCore/.venv/bin/meshcore-courier
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now meshcore-courier
```

## Troubleshooting

- For a serial permission error, check the device path and group with
  `ls -l /dev/ttyUSB0`. Verify that the service account has read and write access.
- For a refused TCP connection, check the bridge's host and listening port.
  The bridge must speak the MeshCore companion protocol.
- For a transfer that never starts, check the contact, allowed senders
  and matching application ports on both stations.
- For repeated fragment failures, check the radio's text limit and try a
  smaller `mesh_packet_chunk_size`.
