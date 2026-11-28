# sane-mcp

An MCP server that lets an AI assistant (any MCP client) use a scanner on your network through SANE: scan
pages, look at them, and get the full-quality file through a short-lived link.

- **Scanning** through SANE: feeder or flatbed, colour/grey/black-and-white, PDF or images. The client gets
  small watermarked previews; the full-quality file stays on the machine, or is shared through a 5-minute
  download link from any S3-compatible bucket.

## Why this one?

This one is built for assistants that run elsewhere, such as web or mobile clients, as well as local ones:

- **Results the AI can see.** Feeder or flatbed, multi-page PDFs or images. The client gets small
  watermarked previews to read and check, so nobody mistakes a preview for the scan.
- **Full-quality files without exposing your disk.** Scans stay on your machine. When the client needs the
  actual file, the server uploads that one file to *your* private S3-compatible bucket and returns a
  download link valid for 5 minutes. The client never gets access to anything else.
- **Works with quirky scanners.** The scanner, its sources and its modes are detected automatically and
  matched by name, with overrides for devices that name them oddly.
- **Lean and hardened.** Libraries only (`mcp`, `boto3`, `python-sane`, `pillow`): no scanimage, ImageMagick
  or Poppler. It comes with a sandboxed systemd unit.

## Tools

| Tool | What it does |
|---|---|
| `scan` | Scan from the feeder or the flatbed; returns the saved file name and previews. With no source given, it reads every page in the feeder, or scans the glass if the feeder is empty, so pages are never left behind |
| `list_scan_sources` | The scanner in use, its own source and mode names, and how the tool's names map to them |
| `list_scans`, `get_scan` | Saved scans: list, previews, download link |

## Requirements

Linux with SANE and a supported scanner. The server talks to SANE through libsane, using `python-sane`, so
pip needs the libsane development headers to build it, or install your distro's package (e.g.
`python-sane`). Python 3.11+. Pillow handles scan images, previews and PDFs; no other tools are needed.

## Install

```sh
python -m venv venv && venv/bin/pip install .
venv/bin/sane-mcp               # stdio, for local clients
venv/bin/sane-mcp --http        # streamable HTTP on 127.0.0.1:8711/mcp
```

For a local client that starts servers itself, the usual configuration looks like:

```json
{
  "mcpServers": {
    "scanner": {
      "command": "/path/to/venv/bin/sane-mcp",
      "env": { "MCP_SCAN_DIR": "/home/me/Scans" }
    }
  }
}
```

To run it permanently over HTTP, see `examples/sane-mcp.service` (systemd, sandboxed) and
"Connecting remote clients" below.

## Settings (environment variables)

| Variable | Default | |
|---|---|---|
| `MCP_PORT`, `MCP_PATH` | `8711`, `/mcp` | HTTP listener (always 127.0.0.1) |
| `MCP_PUBLIC_HOST` | – | Public hostname(s) in front of it, comma-separated (Host/Origin checks) |
| `MCP_ALLOWED_ORIGINS` | – | Extra browser origins allowed to call it, comma-separated, e.g. `https://app.example.com` |
| `MCP_SCANNER` | first device SANE finds | SANE device name, e.g. `escl:https://192.0.2.10:443` |
| `MCP_SCAN_SOURCES`, `MCP_SCAN_MODES` | matched by name | JSON maps from tool names to the device's values, e.g. `{"adf": "ADF Front", "flatbed": "Flatbed"}`. The keys become the tool's choices |
| `MCP_SCAN_NOTES` | – | Extra guidance for the client about your scanner's quirks |
| `MCP_SCAN_DIR` | `~/Documents/Scans` | Where scans are saved |
| `S3_ENDPOINT_URL`, `S3_REGION`, `S3_BUCKET`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_ADDRESSING_STYLE` | – , `us-east-1`, …, `auto` | Storage for download links; see `examples/s3.env.example`. Without it, scanning and previews still work |

Without a scanner mapping, the server reads the device's source and mode choices and matches them
by name (feeder/flatbed/duplex, colour/grey/lineart). If that picks the wrong one, `list_scan_sources`
shows the device's own names; `scan` accepts those too, or set `MCP_SCAN_SOURCES`.

## Scans and previews

Scans are saved in `MCP_SCAN_DIR`: PDFs (black-and-white pages G4-compressed, grey and colour as JPEG) or
one PNG/JPEG per page. Each saved file gets small watermarked previews in a hidden `.previews` folder next
to it; that's what `scan` and `get_scan` show the client. Files that weren't scanned by the server have no
previews; `get_scan` still gives their download link.

## Connecting remote clients

Local clients can use stdio. Remote (web) clients need a public HTTPS URL. **The server has no
authentication of its own**: put it behind a reverse proxy or tunnel that does (for example an OAuth-capable
proxy or a zero-trust tunnel), and set `MCP_PUBLIC_HOST` to that hostname. If the client calls it from a
browser page, add that page's origin to `MCP_ALLOWED_ORIGINS`. To fetch download links, the client (or its
sandbox) must be allowed to reach your bucket's endpoint host.

## Security

- Run it as a dedicated user with no access to anything else; `examples/sane-mcp.service` shows a
  systemd sandbox (no home directories, read-only system, no devices).
- Download links: use a bucket-scoped key and a short lifecycle rule. Links last 5 minutes and are only
  made for a scan the client asks for.
- The server never downloads from URLs it's given, so a tool call can't make it contact an arbitrary host.

## Known issues

- **Linux only.** It talks to SANE through libsane (python-sane).

## Licence

MIT, see [LICENSE](LICENSE).
