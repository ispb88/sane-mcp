"""sane-mcp: scanning (SANE) for any MCP client, with full-quality files shared through S3-compatible storage.

Settings (environment): see README.md. Everything has a working default except storage (S3_*), which
only download links (upload=True) need.

Run: sane-mcp            -> stdio
     sane-mcp --http     -> streamable HTTP on 127.0.0.1:$MCP_PORT (default 8711) at $MCP_PATH
"""

import io
import os
import re
import secrets
import sys
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Literal

import _sane
import sane
from PIL import Image as PILImage, ImageDraw, ImageFont
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError  # the only errors whose message reaches the client
from mcp.server.transport_security import TransportSecuritySettings

SCAN_DIR = Path(os.environ.get("MCP_SCAN_DIR") or Path.home() / "Documents" / "Scans")
# How long scan download links work, in minutes (S3 presigned links last at most 7 days).
LINK_MINUTES = int(os.environ.get("MCP_SCAN_LINK_MINUTES") or 5)
if not 1 <= LINK_MINUTES <= 7 * 24 * 60:
    sys.exit("MCP_SCAN_LINK_MINUTES must be between 1 and 10080 (7 days)")
LINK_VALID = f"{LINK_MINUTES} minute{'' if LINK_MINUTES == 1 else 's'}"

_public = [h.strip() for h in os.environ.get("MCP_PUBLIC_HOST", "").split(",") if h.strip()]
# Browser origins allowed to call the server, besides localhost and the public hosts (comma-separated).
_origins = [o.strip() for o in os.environ.get("MCP_ALLOWED_ORIGINS", "").split(",") if o.strip()]
mcp = MCPServer("sane-mcp")
# Streamable HTTP settings, used by main() --http. Always 127.0.0.1: put an authenticating proxy in front.
HTTP_SETTINGS = dict(
    host="127.0.0.1",
    port=int(os.environ.get("MCP_PORT", "8711")),
    streamable_http_path=os.environ.get("MCP_PATH", "/mcp"),
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:*", "localhost:*", *_public],
        allowed_origins=["http://127.0.0.1:*", "http://localhost:*",
                         *[f"https://{h}" for h in _public], *_origins],
    ),
)


# ===================== Scanning =====================

# Scanning goes through libsane (python-sane); pages come back as Pillow images, which also make the
# previews and the PDFs. Every scanner SANE finds can be used; tools take an optional scanner argument
# (default: the first one found). Clients can only pick scanners SANE found, never an arbitrary device
# name (a SANE "net:" name could reach any host). A device's source/mode choices are matched to the
# tool's names by their words (feeder/flatbed, color/gray/lineart); its own names are accepted too.
PREVIEW_PX = 1200      # longest side of preview images sent to the client
PREVIEW_MAX_PAGES = 5  # per tool call; use get_scan for the rest
PREVIEW_DIR = ".previews"  # inside the scans folder: one subfolder of page previews per saved file

SOURCE_WORDS = {"flatbed": ("flatbed", "platen", "glass"), "adf_duplex": ("duplex",),
                "adf": ("adf", "feeder", "automatic document")}
MODE_WORDS = {"color": ("color", "colour"), "gray": ("gray", "grey"),
              "bw": ("lineart", "black", "binary", "halftone", "mono")}
PAPER = {"letter": (215.9, 279.4), "legal": (215.9, 355.6), "a4": (210.0, 297.0)}

_sane_lock = threading.Lock()  # libsane isn't thread-safe (even across devices); tools may run concurrently
_sane_ready = False
_device: str | None = None  # the default scanner, pinned once chosen (discovery order can change)
_devices: list[tuple[str, str, str, str]] | None = None  # discovery is slow: cached until a refresh
_choices: dict[str, dict[str, list[str]]] = {}  # per device: {"source"/"mode": allowed values}


def _sane_init() -> None:
    global _sane_ready
    if not _sane_ready:
        sane.init()
        _sane_ready = True


def known_scanners(refresh: bool = False) -> list[tuple[str, str, str, str]]:
    """(device, vendor, model, type) of every scanner SANE finds."""
    global _devices
    if _devices is None or refresh:
        with _sane_lock:
            _sane_init()
            try:
                _devices = sane.get_devices()
            except _sane.error as e:
                raise ToolError(f"scanner error: {e}")
    return list(_devices)


def describe(d: tuple[str, str, str, str]) -> str:
    what = f"{d[1]} {d[2]}".strip()
    return f"{d[0]} ({what})" if what else d[0]


def resolve_scanner(choice: str | None = None) -> str:
    """The device name for a scanner choice: a device name, or a part of one scanner's device name,
    make or model. None or empty: the default scanner."""
    global _device
    if not choice:
        if not _device:
            found = known_scanners()
            if not found:
                raise ToolError("no scanner found")
            _device = found[0][0]
        return _device
    for refresh in (False, True):  # a scanner that's new since the last discovery needs a refresh
        found = known_scanners(refresh)
        if any(d[0] == choice for d in found):
            return choice
        hits = [d for d in found if choice.lower() in " ".join(d[:3]).lower()]
        if len(hits) == 1:
            return hits[0][0]
        if hits:
            raise ToolError(f"{choice!r} matches several scanners: {'; '.join(map(describe, hits))}. Give more of the name")
    raise ToolError(f"no scanner matches {choice!r}; scanners found: {'; '.join(map(describe, found)) or 'none'}")


@contextmanager
def open_scanner(name: str):
    """The scanner (a device name), opened for exclusive use; SANE errors become messages for the caller."""
    with _sane_lock:
        _sane_init()
        try:
            dev = sane.open(name)
        except _sane.error as e:
            raise ToolError(f"can't open scanner {name}: {e}")
        try:
            yield dev
        except _sane.error as e:
            raise ToolError(f"scanner error: {e}")
        finally:
            dev.close()


def option_constraints(dev) -> dict[str, object]:
    """{option name: constraint} (a list of allowed values, or a (min, max, step) range)."""
    return {o[1]: o[8] for o in dev.get_options() if o[1]}


def device_choices(name: str, option: str) -> list[str]:
    """The device's allowed values for its source or mode option."""
    if name not in _choices:  # read once for both; an empty answer isn't cached
        with open_scanner(name) as dev:
            found = {k: list(v) for k, v in option_constraints(dev).items()
                     if k in ("source", "mode") and isinstance(v, list)}
        if not found:
            return []
        _choices[name] = found
    return _choices[name].get(option, [])


def device_value(name: str, kind: str, key: str) -> str:
    """Map a tool name (adf, gray, ...) or one of the device's own values to the device's value."""
    words = SOURCE_WORDS if kind == "source" else MODE_WORDS
    choices = device_choices(name, kind)
    if key in choices:
        return key
    if key not in words:
        raise ToolError(f"unknown {kind} {key!r}; see list_scan_sources (this scanner offers: {', '.join(choices) or 'none listed'})")
    hits = [c for c in choices if any(w in c.lower() for w in words[key])]
    if key == "adf":  # plain feeder: prefer a choice that isn't the duplex one
        hits = [c for c in hits if "duplex" not in c.lower()] or hits
    if not hits:
        raise ToolError(f"this scanner has no {kind} matching {key!r}; its choices: {', '.join(choices) or 'none listed'}")
    return hits[0]


def optional_source(name: str, key: str) -> str | None:
    """The device's source for a tool name (adf, flatbed), or None if it has none."""
    try:
        return device_value(name, "source", key)
    except ToolError:
        return None


def is_glass(device_source: str) -> bool:
    return any(w in device_source.lower() for w in SOURCE_WORDS["flatbed"])


@mcp.tool()
def list_scan_sources(scanner: str | None = None) -> str:
    """List the scanners available, then show one scanner (default: the default scanner) with its own
    source and mode names, and which of them the scan tool's names (adf, flatbed, color, gray, ...)
    map to. scan accepts either kind of name."""
    found = known_scanners(refresh=True)
    name, default = resolve_scanner(scanner), resolve_scanner()
    lines = []
    if len(found) > 1:
        lines += ["Scanners (choose one with scanner=<device name, or a unique part of its name, make or model>):",
                  *[f"  {'*' if d[0] == default else ' '} {describe(d)}" for d in found], "  (* = default)", ""]
    lines.append(f"Scanner: {name}" + (" (default)" if name == default and len(found) > 1 else ""))
    for kind, words in (("source", SOURCE_WORDS), ("mode", MODE_WORDS)):
        lines.append(f"\n{kind.capitalize()}s offered by the scanner: {', '.join(device_choices(name, kind)) or 'none listed'}")
        for k in words:
            try:
                lines.append(f"  {k:<11} -> {device_value(name, kind, k)}")
            except ToolError:
                lines.append(f"  {k:<11} -> (not available on this scanner)")
    return "\n".join(lines)


def make_preview(page: "PILImage.Image") -> bytes:
    """Small, heavily compressed and watermarked, so nobody mistakes a preview for the scan."""
    img = page.convert("RGB")
    img.thumbnail((PREVIEW_PX, PREVIEW_PX))
    mark = PILImage.new("RGBA", img.size, (0, 0, 0, 0))
    font = ImageFont.load_default(size=max(24, min(img.size) // 5))
    text = PILImage.new("RGBA", ImageDraw.Draw(mark).textbbox((0, 0), "PREVIEW", font=font)[2:], (0, 0, 0, 0))
    ImageDraw.Draw(text).text((0, 0), "PREVIEW", font=font, fill=(220, 0, 0, 64))
    text = text.rotate(35, expand=True)
    mark.alpha_composite(text, ((img.width - text.width) // 2, (img.height - text.height) // 2))
    img = PILImage.alpha_composite(img.convert("RGBA"), mark).convert("RGB")
    out = io.BytesIO()
    img.save(out, "JPEG", quality=25, optimize=True, progressive=True)
    return out.getvalue()


def preview_folder(saved: Path) -> Path:
    return SCAN_DIR / PREVIEW_DIR / saved.name


def store_previews(saved: Path, pages: list) -> None:
    folder = preview_folder(saved)
    folder.mkdir(parents=True, exist_ok=True)
    for i, page in enumerate(pages, 1):
        (folder / f"p{i:03d}.jpg").write_bytes(make_preview(page))


def show_previews(saved: Path, first: int = 1) -> list:
    pages = sorted(preview_folder(saved).glob("p*.jpg"))
    if not pages:
        return [f"(no preview stored for {saved.name}: it wasn't scanned by this server)"]
    if first > len(pages):
        raise ToolError(f"{saved.name} has only {len(pages)} page(s)")
    out: list = []
    for i, p in enumerate(pages[first - 1:first - 1 + PREVIEW_MAX_PAGES], first):
        out += [f"Page {i}:", Image(data=p.read_bytes(), format="jpeg")]
    rest = len(pages) - (first - 1 + PREVIEW_MAX_PAGES)
    if rest > 0:
        out.append(f"({rest} more page(s) not shown; use get_scan with first_page={first + PREVIEW_MAX_PAGES}.)")
    return out


def scan_file(filename: str) -> Path:
    path = (SCAN_DIR / filename).resolve()
    if path.parent != SCAN_DIR.resolve() or not path.is_file():
        raise ToolError(f"No scan named {filename!r}; see list_scans")
    return path


def unique_path(p: Path) -> Path:
    n = 2
    while p.exists():
        p = p.with_name(f"{p.stem.rsplit('_v', 1)[0]}_v{n}{p.suffix}")
        n += 1
    return p


SCAN_DOC = """Scan a document. Returns the saved file name and watermarked, low-quality preview images.

    source (default auto): auto tries the document feeder first and reads every page in it; if
    the feeder is empty, it scans the glass instead. Use auto unless the user says where the
    pages are. Otherwise one of these names, or a source name exactly as list_scan_sources
    shows it (also for mode):
      adf        pages stacked in the document feeder: scans every page in it.
      adf_duplex feeder, both sides of each page (if the scanner supports it).
      flatbed    ONE page lying on the glass under the lid.
    Some scanners take paper from the feeder whenever it holds any, even if flatbed is
    chosen, so whenever pages may be in the feeder use auto or adf.

    upload=True also uploads the full-quality file and returns a download link valid
    for """ + LINK_VALID + """ (only ask for it when the actual file is needed, e.g. to save or send it).

    name: optional file name stem, e.g. "lease-signed".
    scanner: which scanner to use, if there are several (list_scan_sources lists them): a device
    name, or a unique part of its name, make or model. Default: the default scanner.
    Tool names: source """ + "|".join(SOURCE_WORDS) + ", mode " + "|".join(MODE_WORDS) + """.
    """


@mcp.tool(description=SCAN_DOC)
def scan(
    source: str = "auto",
    mode: str = "gray",
    resolution: Literal[150, 200, 300, 600] = 300,
    paper: Literal["letter", "legal", "a4"] = "letter",
    format: Literal["pdf", "png", "jpeg"] = "pdf",
    name: str | None = None,
    upload: bool = False,
    scanner: str | None = None,
) -> list:
    ts = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    stem = (re.sub(r"[^\w.-]+", "-", name).strip("-.") if name else "") or f"scan_{ts}"
    device = resolve_scanner(scanner)
    # Device values are looked up before opening the scanner (the lookup may query the device).
    mod = device_value(device, "mode", mode)
    if source == "auto":
        feeder, glass = optional_source(device, "adf"), optional_source(device, "flatbed")
        if not (feeder or glass):
            raise ToolError("can't find this scanner's feeder or glass; choose a source (see list_scan_sources)")
    else:
        chosen = device_value(device, "source", source)
    w, h = PAPER[paper]
    with open_scanner(device) as dev:
        limits = option_constraints(dev)

        def clamp(option: str, value: float) -> float:
            rng = limits.get(option)
            return min(value, rng[1]) if isinstance(rng, tuple) else value

        def read(src: str) -> list:
            """One page from the glass; from a feeder, pages until the scanner reports it empty."""
            dev.source, dev.mode, dev.resolution = src, mod, resolution
            dev.tl_x, dev.tl_y, dev.br_x, dev.br_y = 0.0, 0.0, clamp("br-x", w), clamp("br-y", h)
            return [dev.scan()] if is_glass(src) else list(dev.multi_scan())

        if source != "auto":
            used, pages = chosen, read(chosen)
        else:
            # Unknown source: the feeder first, so no page is ever left behind; an empty feeder
            # gives no pages (SANE's "no documents"), and then the glass is scanned.
            used, pages = feeder, (read(feeder) if feeder else [])
            if not pages and glass:
                used, pages = glass, read(glass)
    fell_back = source == "auto" and bool(feeder) and used == glass
    if not pages:
        hint = "" if is_glass(used) else " Is there paper in the feeder?"
        raise ToolError(f"Scan produced no pages.{hint}")
    if mode == "bw" or any(w in mod.lower() for w in MODE_WORDS["bw"]):
        # Some backends send line art as 8-bit pages of pure black and white: make them 1-bit (lossless),
        # so PDFs get G4 compression instead of JPEG.
        pages = [p.convert("1", dither=PILImage.Dither.NONE) if p.mode != "1" else p for p in pages]

    SCAN_DIR.mkdir(parents=True, exist_ok=True)
    if format == "pdf":
        # Pillow writes black-and-white pages with G4 compression and grey/colour pages as JPEG.
        out = unique_path(SCAN_DIR / f"{stem}.pdf")
        part = out.with_name(f".{out.name}.part")  # renamed when complete: no half-written scans
        jpeg = {} if pages[0].mode == "1" else {"quality": 85}  # the G4 encoder rejects a quality setting
        pages[0].save(part, "PDF", save_all=True, append_images=pages[1:], resolution=resolution, **jpeg)
        part.rename(out)
        store_previews(out, pages)
        saved = [out]
    else:
        saved = []
        for i, page in enumerate(pages, 1):
            out = unique_path(SCAN_DIR / f"{stem}{'' if len(pages) == 1 else f'_p{i}'}.{'png' if format == 'png' else 'jpg'}")
            if format == "png":
                page.save(out, "PNG", dpi=(resolution, resolution))
            else:
                page.convert("L" if page.mode in ("1", "L") else "RGB").save(out, "JPEG", quality=90, dpi=(resolution, resolution))
            store_previews(out, [page])
            saved.append(out)

    where = ("glass (flatbed)" if is_glass(used) else
             "document feeder (both sides)" if "duplex" in used.lower() else "document feeder")
    on = f" of {device}" if scanner else ""
    header = f"Scanned {len(pages)} page(s) from the {where}{on}, saved as: " + ", ".join(p.name for p in saved)
    if fell_back:
        header += " (the feeder was empty, so the glass was scanned)"
    elif is_glass(used):
        header += " (the glass scans one page; if pages were in the feeder, scan again with source=auto)"
    elif source == "auto" and len(pages) == 1:
        header += " (some scanners scan the glass when the feeder is empty, so this page may be from the glass)"
    extra = share_scan_files(saved) if upload else [offer_link([p.name for p in saved])]
    shown = [p for s in saved for p in show_previews(s)] if len(saved) > 1 else show_previews(saved[0])
    return [header, *extra, *shown[:3 * PREVIEW_MAX_PAGES]]


@mcp.tool()
def list_scans(limit: int = 20) -> str:
    """List saved scans, newest first."""
    if not SCAN_DIR.is_dir():
        return "No scans yet."
    files = sorted((p for p in SCAN_DIR.iterdir() if p.is_file() and not p.name.startswith(".")),
                   key=lambda p: p.stat().st_mtime, reverse=True)[:max(1, min(limit, 200))]
    if not files:
        return "No scans yet."
    return "\n".join(f"{p.name}\t{datetime.fromtimestamp(p.stat().st_mtime):%Y-%m-%d %H:%M}\t"
                     f"{p.stat().st_size // 1024} KB" for p in files)


@mcp.tool()
def get_scan(filename: str, first_page: int = 1, upload: bool = False) -> list:
    """Show a saved scan's pages as watermarked preview images (up to 5 per call, starting at
    first_page). upload=True also returns a download link to the full-quality file."""
    path = scan_file(filename)
    total = len(list(preview_folder(path).glob("p*.jpg")))
    extra = share_scan_files([path]) if upload else [offer_link([path.name])]
    return [f"{path.name}" + (f" ({total} page(s))" if total else ""), *extra, *show_previews(path, max(1, first_page))]


# ===================== Download links (S3-compatible storage) =====================
# Settings: S3_ENDPOINT_URL (e.g. https://s3.us-east-1.amazonaws.com), S3_REGION (default us-east-1),
# S3_BUCKET, S3_ACCESS_KEY_ID, S3_SECRET_ACCESS_KEY; optional S3_ADDRESSING_STYLE (path|virtual|auto).
# Private bucket; only this server holds a key. scan/get_scan(upload=True) upload the full-quality
# file and return a presigned download link (MCP_SCAN_LINK_MINUTES); nothing else is ever shared.

S3_BUCKET = os.environ.get("S3_BUCKET", "")
_s3 = None


def s3():
    global _s3
    if _s3 is None:
        endpoint, key, secret = (os.environ.get(k, "") for k in ("S3_ENDPOINT_URL", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY"))
        if not (endpoint and key and secret and S3_BUCKET):
            raise ToolError("download links are not configured on this server (S3 settings missing)")
        import boto3
        from botocore.config import Config
        _s3 = boto3.client("s3", endpoint_url=endpoint, aws_access_key_id=key, aws_secret_access_key=secret,
                           region_name=os.environ.get("S3_REGION") or "us-east-1",
                           config=Config(signature_version="s3v4", retries={"max_attempts": 3},
                                         s3={"addressing_style": os.environ.get("S3_ADDRESSING_STYLE") or "auto"}))
    return _s3


def offer_link(names: list[str]) -> str:
    """The note sent with previews when no link was asked for: the full file exists, so offer it."""
    return ("These are low-quality previews. The full-quality file is saved on the scanner's computer: "
            "offer the user a download link to it (get_scan(filename, upload=True) gives one, valid "
            "for " + LINK_VALID + ") for: " + ", ".join(names))


def share_scan_files(paths: list[Path]) -> list[str]:
    """Upload saved scan files to the private bucket; return lines with download links."""
    client, lines = s3(), []
    for path in paths:
        key = f"scans/{secrets.token_hex(8)}/{path.name}"
        ctype = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}.get(path.suffix.lower(), "application/octet-stream")
        client.upload_file(str(path), S3_BUCKET, key, ExtraArgs={"ContentType": ctype})
        url = client.generate_presigned_url("get_object", Params={"Bucket": S3_BUCKET, "Key": key}, ExpiresIn=LINK_MINUTES * 60)
        lines.append(f"{path.name}: {url}")
    return ["Full-quality file(s), download links valid for " + LINK_VALID + " "
            "(download them with an HTTP client, e.g. curl -sS -o <name> \"<link>\"):", *lines]


def main() -> None:
    if "--http" in sys.argv:
        mcp.run("streamable-http", **HTTP_SETTINGS)
    else:
        mcp.run("stdio")


if __name__ == "__main__":
    main()
