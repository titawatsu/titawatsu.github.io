#!/usr/bin/env python3
"""Pack portrait One-Sheet ad PNGs into mipmap-safe PNG atlases and manifest.json."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
from typing import Any

from PIL import Image, ImageFilter, ImageOps

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
GUTTER_PX = 8
MAX_MANIFEST_BYTES = 16384
WARN_PNG_BYTES = 4 * 1024 * 1024
MAX_PNG_BYTES = 10 * 1024 * 1024

GRID_SPECS: dict[str, dict[str, int]] = {
    "2x1": {
        "sheet_w": 2048,
        "sheet_h": 1536,
        "cols": 2,
        "rows": 1,
        "tile_w": 1008,
        "tile_h": 1494,
        "x0": 8,
        "y0": 21,
        "x_step": 1024,
        "y_step": 1536,
    },
    "3x2": {
        "sheet_w": 2048,
        "sheet_h": 2048,
        "cols": 3,
        "rows": 2,
        "tile_w": 666,
        "tile_h": 988,
        "x0": 8,
        "y0": 18,
        "x_step": 682,
        "y_step": 1024,
    },
}


def validate_input_png(path: Path) -> None:
    raw_head = path.read_bytes()[:8]
    if raw_head != PNG_MAGIC:
        raise ValueError(f"{path}: invalid PNG magic bytes (got {raw_head!r}; Git LFS pointer?)")


def median_border_rgb(img: Image.Image) -> tuple[int, int, int]:
    rgb = img.convert("RGB")
    w, h = rgb.size
    samples_r: list[int] = []
    samples_g: list[int] = []
    samples_b: list[int] = []

    step_x = max(1, w // 64)
    step_y = max(1, h // 64)
    for x in range(0, w, step_x):
        for y in (0, h - 1):
            r, g, b = rgb.getpixel((x, y))
            samples_r.append(r)
            samples_g.append(g)
            samples_b.append(b)
    for y in range(0, h, step_y):
        for x in (0, w - 1):
            r, g, b = rgb.getpixel((x, y))
            samples_r.append(r)
            samples_g.append(g)
            samples_b.append(b)

    return (
        int(statistics.median(samples_r)),
        int(statistics.median(samples_g)),
        int(statistics.median(samples_b)),
    )


def render_tile(path: Path, tile_w: int, tile_h: int) -> Image.Image:
    validate_input_png(path)
    with Image.open(path) as src_raw:
        src_raw = ImageOps.exif_transpose(src_raw)
        w, h = src_raw.size
        if w <= 0 or h <= 0:
            raise ValueError(f"{path}: invalid image dimensions {w}x{h}")
        if h < w:
            raise ValueError(f"{path}: expected portrait image, got {w}x{h}")

        bg = median_border_rgb(src_raw)
        if src_raw.mode in ("RGBA", "LA") or ("transparency" in src_raw.info):
            rgba = src_raw.convert("RGBA")
            backdrop = Image.new("RGBA", rgba.size, (*bg, 255))
            rgb = Image.alpha_composite(backdrop, rgba).convert("RGB")
        else:
            rgb = src_raw.convert("RGB")

    scale = min(tile_w / rgb.width, tile_h / rgb.height)
    new_w = max(1, min(tile_w, round(rgb.width * scale)))
    new_h = max(1, min(tile_h, round(rgb.height * scale)))

    resized = rgb.resize((new_w, new_h), Image.Resampling.LANCZOS)
    if scale < 0.999:
        resized = resized.filter(ImageFilter.UnsharpMask(radius=0.8, percent=45, threshold=3))

    tile = Image.new("RGB", (tile_w, tile_h), bg)
    offset_x = (tile_w - new_w) // 2
    offset_y = (tile_h - new_h) // 2
    tile.paste(resized, (offset_x, offset_y))
    return tile


def paste_tile_with_gutter(sheet: Image.Image, tile: Image.Image, x: int, y: int) -> None:
    tw, th = tile.size
    sheet.paste(tile, (x, y))

    # Top and bottom edges
    top_row = tile.crop((0, 0, tw, 1)).resize((tw, GUTTER_PX), Image.Resampling.NEAREST)
    bot_row = tile.crop((0, th - 1, tw, th)).resize((tw, GUTTER_PX), Image.Resampling.NEAREST)
    sheet.paste(top_row, (x, y - GUTTER_PX))
    sheet.paste(bot_row, (x, y + th))

    # Left and right edges
    left_col = tile.crop((0, 0, 1, th)).resize((GUTTER_PX, th), Image.Resampling.NEAREST)
    right_col = tile.crop((tw - 1, 0, tw, th)).resize((GUTTER_PX, th), Image.Resampling.NEAREST)
    sheet.paste(left_col, (x - GUTTER_PX, y))
    sheet.paste(right_col, (x + tw, y))

    # Four corners
    corners = [
        ((0, 0), (x - GUTTER_PX, y - GUTTER_PX)),
        ((tw - 1, 0), (x + tw, y - GUTTER_PX)),
        ((0, th - 1), (x - GUTTER_PX, y + th)),
        ((tw - 1, th - 1), (x + tw, y + th)),
    ]
    for src_xy, dst_xy in corners:
        color = tile.getpixel(src_xy)
        sheet.paste(Image.new("RGB", (GUTTER_PX, GUTTER_PX), color), dst_xy)


def encode_sheet_png(sheet: Image.Image, target_path: Path) -> bytes:
    sheet.save(target_path, format="PNG", optimize=True, compress_level=9)
    oxipng_bin = shutil.which("oxipng")
    if oxipng_bin:
        subprocess.run([oxipng_bin, "-o", "2", "--strip", "safe", str(target_path)], check=True)
    data = target_path.read_bytes()
    if data[:8] != PNG_MAGIC:
        raise ValueError(f"{target_path}: generated file missing PNG magic bytes")
    if len(data) >= MAX_PNG_BYTES:
        raise ValueError(f"{target_path}: size {len(data)} bytes exceeds {MAX_PNG_BYTES} byte limit")
    if len(data) > WARN_PNG_BYTES:
        print(f"Warning: {target_path.name} is {len(data)} bytes (> {WARN_PNG_BYTES} bytes)", file=sys.stderr)
    return data


def load_ads_config(source_dir: Path) -> dict[str, Any]:
    cfg_path = source_dir / "ads-config.json"
    if not cfg_path.is_file():
        return {"defaultGrid": "3x2", "playlists": {}}
    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    default_grid = cfg.get("defaultGrid", "3x2")
    if default_grid not in GRID_SPECS:
        raise ValueError(f"Unsupported defaultGrid in ads-config.json: {default_grid}")
    playlists = cfg.get("playlists", {})
    for name, grid in playlists.items():
        if grid not in GRID_SPECS:
            raise ValueError(f"Unsupported grid for playlist '{name}': {grid}")
    return {"defaultGrid": default_grid, "playlists": playlists}


def parse_utc(stamp: str) -> datetime:
    dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError(f"Timestamp missing timezone: {stamp}")
    return dt.astimezone(timezone.utc)


def format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_previous_state(prev_dist: Path | None) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    if prev_dist is None or not prev_dist.is_dir():
        return None, {}
    prev_manifest_path = prev_dist / "manifest.json"
    prev_history_path = prev_dist / "slot-history.json"
    prev_manifest = json.loads(prev_manifest_path.read_text(encoding="utf-8-sig")) if prev_manifest_path.is_file() else None
    prev_history = json.loads(prev_history_path.read_text(encoding="utf-8-sig")) if prev_history_path.is_file() else {}
    return prev_manifest, prev_history


def allocate_slots(
    generated_sheets: list[dict[str, Any]],
    prev_manifest: dict[str, Any] | None,
    prev_history: dict[str, Any],
    now_utc: datetime,
    slot_count: int,
    cooldown_minutes: int,
) -> tuple[list[int], dict[str, Any]]:
    prev_active_by_hash: dict[str, int] = {}
    prev_active_slots: set[int] = set()
    if prev_manifest:
        for entry in prev_manifest.get("sheets", []):
            slot_idx = int(entry["slot"])
            prev_active_slots.add(slot_idx)
            prev_active_by_hash[str(entry["sha256"])] = slot_idx

    retired_at: dict[int, datetime] = {}
    for slot_str, iso in prev_history.get("retiredAtUtc", {}).items():
        retired_at[int(slot_str)] = parse_utc(iso)

    assigned: list[int] = [-1] * len(generated_sheets)
    used_slots: set[int] = set()

    # Pass 1: reuse exact matching SHA-256 slots
    for idx, sheet in enumerate(generated_sheets):
        candidate = prev_active_by_hash.get(sheet["sha256"])
        if candidate is not None and 0 <= candidate < slot_count and candidate not in used_slots:
            assigned[idx] = candidate
            used_slots.add(candidate)

    # Pass 2: allocate remaining sheets from inactive slots respecting cooldown
    cooldown = timedelta(minutes=cooldown_minutes)
    inactive_candidates = [s for s in range(slot_count) if s not in prev_active_slots and s not in used_slots]

    never_used = [s for s in inactive_candidates if s not in retired_at]
    cooled_down = [s for s in inactive_candidates if s in retired_at and (now_utc - retired_at[s]) >= cooldown]
    cooled_down.sort(key=lambda s: retired_at[s])
    cooling = [s for s in inactive_candidates if s in retired_at and (now_utc - retired_at[s]) < cooldown]
    cooling.sort(key=lambda s: retired_at[s])

    fallback_active = [s for s in range(slot_count) if s in prev_active_slots and s not in used_slots]
    pool = never_used + cooled_down + cooling + fallback_active

    for idx in range(len(generated_sheets)):
        if assigned[idx] != -1:
            continue
        if not pool:
            raise RuntimeError(f"Insufficient slot pool ({slot_count}) for {len(generated_sheets)} sheets")
        slot_idx = pool.pop(0)
        assigned[idx] = slot_idx
        used_slots.add(slot_idx)

    # Update retirement timestamps: any previously active slot not in used_slots is retired now
    new_retired_at = dict(retired_at)
    for active_slot in used_slots:
        new_retired_at.pop(active_slot, None)
    for old_slot in prev_active_slots:
        if old_slot not in used_slots:
            new_retired_at[old_slot] = now_utc

    history_doc = {
        "updatedAtUtc": format_utc(now_utc),
        "retiredAtUtc": {str(k): format_utc(v) for k, v in sorted(new_retired_at.items())},
    }
    return assigned, history_doc


def build_atlases(
    source_dir: Path,
    prev_dist: Path | None,
    out_dir: Path,
    slot_count: int,
    cooldown_minutes: int,
) -> None:
    if not source_dir.is_dir():
        raise FileNotFoundError(f"Source directory not found: {source_dir}")

    cfg = load_ads_config(source_dir)
    playlist_dirs = sorted(
        [p for p in source_dir.iterdir() if p.is_dir() and not p.name.startswith(".")],
        key=lambda p: p.name.lower(),
    )
    if not playlist_dirs:
        raise ValueError(f"No playlist directories found under {source_dir}")

    temp_dir = out_dir / "_tmp"
    if out_dir.exists():
        shutil.rmtree(out_dir)
    temp_dir.mkdir(parents=True, exist_ok=True)
    slots_out = out_dir / "slots"
    slots_out.mkdir(parents=True, exist_ok=True)

    generated_sheets: list[dict[str, Any]] = []
    staged_entries: list[dict[str, Any]] = []

    for playlist_dir in playlist_dirs:
        playlist_name = playlist_dir.name
        grid_name = cfg["playlists"].get(playlist_name, cfg["defaultGrid"])
        spec = GRID_SPECS[grid_name]
        capacity = spec["cols"] * spec["rows"]

        poster_files = sorted(
            [f for f in playlist_dir.iterdir() if f.is_file() and f.suffix.lower() == ".png"],
            key=lambda f: f.name.lower(),
        )
        if not poster_files:
            continue

        for chunk_start in range(0, len(poster_files), capacity):
            chunk = poster_files[chunk_start : chunk_start + capacity]
            sheet_img = Image.new("RGB", (spec["sheet_w"], spec["sheet_h"]), (0, 0, 0))
            local_entries: list[dict[str, Any]] = []

            for cell_idx, poster_path in enumerate(chunk):
                col = cell_idx % spec["cols"]
                row = cell_idx // spec["cols"]
                x = spec["x0"] + col * spec["x_step"]
                y = spec["y0"] + row * spec["y_step"]
                tile = render_tile(poster_path, spec["tile_w"], spec["tile_h"])
                paste_tile_with_gutter(sheet_img, tile, x, y)
                local_entries.append(
                    {
                        "playlist": playlist_name,
                        "posterId": f"{playlist_name}/{poster_path.stem}",
                        "sheetIndex": len(generated_sheets),
                        "x": x,
                        "y": y,
                        "w": spec["tile_w"],
                        "h": spec["tile_h"],
                    }
                )

            temp_png = temp_dir / f"sheet-{len(generated_sheets):02d}.png"
            png_bytes = encode_sheet_png(sheet_img, temp_png)
            digest = sha256(png_bytes).hexdigest()
            generated_sheets.append(
                {
                    "width": spec["sheet_w"],
                    "height": spec["sheet_h"],
                    "sha256": digest,
                    "tempPath": temp_png,
                }
            )
            staged_entries.extend(local_entries)

    if not generated_sheets:
        raise ValueError(f"No valid poster PNGs found under {source_dir}")

    prev_manifest, prev_history = load_previous_state(prev_dist)
    now_utc = datetime.now(timezone.utc).replace(microsecond=0)
    if prev_manifest and prev_manifest.get("publishedAtUtc"):
        prev_pub = parse_utc(str(prev_manifest["publishedAtUtc"]))
        if now_utc <= prev_pub:
            now_utc = prev_pub + timedelta(seconds=1)

    assigned_slots, history_doc = allocate_slots(
        generated_sheets=generated_sheets,
        prev_manifest=prev_manifest,
        prev_history=prev_history,
        now_utc=now_utc,
        slot_count=slot_count,
        cooldown_minutes=cooldown_minutes,
    )

    manifest_sheets: list[dict[str, Any]] = []
    for idx, sheet in enumerate(generated_sheets):
        slot_idx = assigned_slots[idx]
        dest_png = slots_out / f"slot-{slot_idx:02d}.png"
        shutil.move(str(sheet["tempPath"]), str(dest_png))
        manifest_sheets.append(
            {
                "slot": slot_idx,
                "width": sheet["width"],
                "height": sheet["height"],
                "sha256": sheet["sha256"],
            }
        )

    shutil.rmtree(temp_dir, ignore_errors=True)

    playlists_doc: dict[str, list[dict[str, Any]]] = {}
    for entry in staged_entries:
        slot_idx = assigned_slots[entry["sheetIndex"]]
        playlists_doc.setdefault(entry["playlist"], []).append(
            {
                "posterId": entry["posterId"],
                "slot": slot_idx,
                "x": entry["x"],
                "y": entry["y"],
                "w": entry["w"],
                "h": entry["h"],
            }
        )

    manifest_doc = {
        "schemaVersion": 1,
        "publishedAtUtc": format_utc(now_utc),
        "expiresAtUtc": format_utc(now_utc + timedelta(days=30)),
        "sheets": manifest_sheets,
        "playlists": playlists_doc,
    }
    manifest_bytes = json.dumps(manifest_doc, indent=2).encode("utf-8") + b"\n"
    if len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise ValueError(f"manifest.json ({len(manifest_bytes)} bytes) exceeds {MAX_MANIFEST_BYTES} byte cap")

    (out_dir / "manifest.json").write_bytes(manifest_bytes)
    (out_dir / "slot-history.json").write_text(json.dumps(history_doc, indent=2) + "\n", encoding="utf-8")

    print(
        f"Packed {len(staged_entries)} poster(s) into {len(manifest_sheets)} sheet(s); "
        f"publishedAtUtc={manifest_doc['publishedAtUtc']}"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Pack One-Sheet ad PNGs into atlas sheets.")
    parser.add_argument("--source-dir", required=True, help="Path to tipsyworld_ads-US_One_sheet")
    parser.add_argument("--prev-dist", default="", help="Optional previous ads-dist directory")
    parser.add_argument("--out-dir", required=True, help="Output ads-dist directory")
    parser.add_argument("--slot-count", type=int, default=32, help="Ring buffer slot count")
    parser.add_argument("--cooldown-minutes", type=int, default=25, help="Slot reuse cooldown minutes")
    args = parser.parse_args()

    prev_dist = Path(args.prev_dist) if args.prev_dist else None
    build_atlases(
        source_dir=Path(args.source_dir),
        prev_dist=prev_dist,
        out_dir=Path(args.out_dir),
        slot_count=args.slot_count,
        cooldown_minutes=args.cooldown_minutes,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
