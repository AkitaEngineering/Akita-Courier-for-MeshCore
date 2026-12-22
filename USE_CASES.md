# Akita Courier for MeshCore in the field

Courier moves small files between MeshCore contacts when the stations lack a
shared internet connection. A field crew can send a CSV that opens directly
in a spreadsheet, a GPX track for a mapping tool or a group of logs for
later review.

## Collect a field survey

At the base station, start a receiver for the day's survey.

```bash
meshcore-courier receive surveys/north.csv
```

At the field station, send the export to the receiving radio's contact.

```bash
meshcore-courier send BaseCamp survey.csv
```

If the connection drops after part of the file arrives, first confirm that
the field station still has the same export. Run
`meshcore-courier receive surveys/north.csv --resume` at base and repeat
the send command. The receiver requests only the remaining bytes.

## Collect logs from unattended stations

For a base station that accepts periodic files, save this profile as
`base.json`. Substitute your radio contacts and adjust the
[connection settings](docs/CONFIGURATION.md#radio-connection) as needed.

```json
{
    "allowed_senders": ["NorthPlot", "SouthPlot"],
    "incoming_dir": "daily-logs",
    "auto_receive": true
}
```

Start the base receiver with `meshcore-courier --config base.json`. A station
can now send a file with `meshcore-courier send BaseCamp north-plot.csv`.
If the same filename arrives again, Courier keeps the earlier copy and
writes `north-plot-1.csv`.

For a group of files, send the folder. The listener saves the ZIP for
later inspection. To extract it immediately, use a
[one-time directory receiver](docs/USAGE.md#transfer-a-directory) instead.

## Choose what to send

| Field work | Useful files | Example |
| --- | --- | --- |
| Drone operations | Flight logs, mission plans, waypoint lists, geofences | Send a compact flight log to the maintenance team. |
| Agriculture | Crop records, station readings, irrigation schedules | Collect soil moisture summaries from remote plots. |
| Infrastructure | Inspection reports, event logs, configuration backups | Send a diagnostic export from an isolated site. |
| Search and rescue | GPX tracks, grid assignments, annotated maps | Share a completed search track with the base station. |
| Research and expeditions | Sample manifests, calibration files, observations | Collect a day's measurements in a CSV file. |
| Disaster response | Damage reports, supply lists, route updates | Share a small logistics worksheet between sites. |
| Remote maintenance | Service records, settings, diagnostic bundles | Collect logs for review before a site visit. |

## Plan for limited airtime

Every block requires a reply, and every retry uses airtime. Prefer a small
export, a cropped image or a short log excerpt. The default size limit is
1 MiB, including the uncompressed contents of a transferred directory.
Streaming, large media collections, continuous telemetry and time-critical
delivery are poor fits for this workflow.

See the [command guide](docs/USAGE.md) and [configuration reference](docs/CONFIGURATION.md).
