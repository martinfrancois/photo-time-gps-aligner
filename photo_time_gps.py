#!/usr/bin/env python3
"""Correct RAW photo times, match GPX or Google Timeline locations, and optionally rename photos."""

import argparse
import bisect
import datetime as dt
import fcntl
import gzip
import hashlib
import itertools
import json
import logging
import math
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import uuid
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from zoneinfo import ZoneInfo

from matching import (
    DEFAULT_GPX_GAP_POLICY,
    DEFAULT_MAX_ACCURACY,
    DEFAULT_MAX_GAP,
    DEFAULT_STATIONARY_MAX_GAP,
    DEFAULT_STATIONARY_RADIUS,
    DEFAULT_TIMELINE_MAX_GAP,
)
from matching import match as match_locations
from timeline import Timeline
from timestamps import parse_iso_datetime

UTC = dt.timezone.utc
logger = logging.getLogger(__name__)
CHUNK = 8 * 1024 * 1024


def save(path, value):
    path = Path(path)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            temp = Path(f.name)
            json.dump(value, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    except BaseException:
        if temp is not None:
            temp.unlink(missing_ok=True)
        raise


def exif(paths, all_tags=False, gps_inventory=False):
    args = ["exiftool", "-j", "-G1", "-s", "-n", "-fast"]
    if gps_inventory:
        args += [
            "-fast2",
            "-GPSLatitude",
            "-GPSLongitude",
            "-LocationCreatedGPSLatitude",
            "-LocationCreatedGPSLongitude",
            "-Error",
            "-Warning",
        ]
    elif not all_tags:
        args += [
            "-DateTimeOriginal",
            "-SubSecTimeOriginal",
            "-StripOffsets",
            "-StripByteCounts",
            "-PreviewImageStart",
            "-PreviewImageLength",
            "-ThumbnailOffset",
            "-ThumbnailLength",
            "-time:all",
            "-GPS:all",
        ]
    # Argument file avoids operating-system command length limits.
    if any("\n" in str(p) or "\r" in str(p) for p in paths):
        raise ValueError("Newlines in paths are unsupported")
    result = subprocess.run(
        args + ["-@", "-"],
        input="\n".join(map(str, paths)) + "\n",
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        details = result.stderr.strip()
        try:
            failures = [
                f"{row.get('SourceFile')}: {row.get('ExifTool:Error')}"
                for row in json.loads(result.stdout)
                if row.get("ExifTool:Error")
            ]
            details += "\n" + "\n".join(failures)
        except (ValueError, TypeError):
            pass
        raise ValueError(
            f"ExifTool metadata scan failed (exit {result.returncode}): {details.strip()}"
        )
    return json.loads(result.stdout)


def captured(meta):
    value = meta["ExifIFD:DateTimeOriginal"]
    result = dt.datetime.strptime(value, "%Y:%m:%d %H:%M:%S")
    raw = meta.get("ExifIFD:SubSecTimeOriginal")
    fraction = "0" if raw is None else str(raw).strip() or "0"
    if not fraction.isdecimal():
        raise ValueError(f"Invalid SubSecTimeOriginal: {raw!r}")
    return result.replace(microsecond=int((fraction + "000000")[:6]))


def strip(meta, size):
    # Compact, byte-exact backup for TIFF RAWs with one contiguous raw strip.
    # Other layouts return (0, 0) so plan() rejects them before any edit.
    offset = meta.get("SubIFD:StripOffsets")
    length = meta.get("SubIFD:StripByteCounts")
    if (
        isinstance(offset, int)
        and isinstance(length, int)
        and 0 < offset < size
        and 0 < length <= size - offset
    ):
        return offset, length
    return 0, 0


def file_identity(path):
    st = path.stat()
    return st.st_dev, st.st_ino


def hash_region(path, offset, length):
    digest = hashlib.sha256()
    with path.open("rb") as f:
        f.seek(offset)
        while length:
            data = f.read(min(CHUNK, length))
            if not data:
                raise ValueError(f"Truncated file: {path}")
            digest.update(data)
            length -= len(data)
    return digest.hexdigest()


def backup_one(path, meta, destination):
    st = path.stat()
    offset, length = strip(meta, st.st_size)
    whole, raw = hashlib.sha256(), hashlib.sha256()
    with path.open("rb") as f, gzip.open(destination, "wb", compresslevel=1) as out:
        # Store every original byte except the unchanged raw strip.
        for count, is_raw in [
            (offset, False),
            (length, True),
            (st.st_size - offset - length, False),
        ]:
            while count:
                data = f.read(min(CHUNK, count))
                if not data:
                    raise ValueError(f"Truncated file: {path}")
                whole.update(data)
                if is_raw:
                    raw.update(data)
                else:
                    out.write(data)
                count -= len(data)
    with destination.open("rb") as saved:
        os.fsync(saved.fileno())
    previews = {}
    for label, start, size in [
        ("preview", "IFD0:PreviewImageStart", "IFD0:PreviewImageLength"),
        ("thumbnail", "IFD1:ThumbnailOffset", "IFD1:ThumbnailLength"),
    ]:
        if start in meta and size in meta:
            previews[label] = {
                "start_tag": start,
                "size_tag": size,
                "length": meta[size],
                "sha256": hash_region(path, meta[start], meta[size]),
            }
    return {
        "previews": previews,
        "size": st.st_size,
        "offset": offset,
        "length": length,
        "sha256": whole.hexdigest(),
        "raw_sha256": raw.hexdigest(),
        "birthtime": getattr(st, "st_birthtime", None),
        "mtime_ns": st.st_mtime_ns,
        "atime_ns": st.st_atime_ns,
        "mode": st.st_mode,
    }


class TrackSegments(list):
    """Track segments plus recorder provenance for source-specific gap policies."""

    def __init__(self, segments=(), creator="", gap_policy=DEFAULT_GPX_GAP_POLICY):
        super().__init__(segments)
        self.creator = creator
        self.gap_policy = gap_policy


def load_track(path):
    root = ET.parse(path).getroot()
    tracks = TrackSegments(creator=root.get("creator", ""))
    for segment in root.findall(".//{*}trkseg"):
        points = []
        for p in segment.findall("{*}trkpt"):
            t = p.find("{*}time")
            if t is None or not t.text:
                continue
            instant = parse_iso_datetime(t.text)
            if instant.utcoffset() is None:
                raise ValueError("GPX timestamps must include UTC offsets")
            lat, lon = float(p.attrib["lat"]), float(p.attrib["lon"])
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError("Invalid GPX coordinates")
            text = p.findtext("{*}ele", default="").strip()
            elevation = float(text) if text else None
            if elevation is not None and not math.isfinite(elevation):
                raise ValueError("GPX elevation must be finite")
            points.append((instant.timestamp(), lat, lon, elevation))
        points.sort(key=lambda point: point[0])
        if any(a[0] == b[0] and a[1:] != b[1:] for a, b in itertools.pairwise(points)):
            raise ValueError("Conflicting GPX points at the same time")
        if points:
            tracks.append(list(dict.fromkeys(points)))
    if not tracks:
        raise ValueError("GPX contains no timestamped track points")
    return tracks


def load_tracks(paths, gap_policy=DEFAULT_GPX_GAP_POLICY):
    """Combine files without joining segments or losing each recorder's policy."""
    sources = []
    for path in paths:
        source = load_track(path)
        source.gap_policy = gap_policy
        source.path = str(path.resolve())
        sources.append(source)
    tracks = TrackSegments(segment for source in sources for segment in source)
    tracks.sources = sources
    return tracks


def position(tracks, instant, max_gap):
    t = instant.timestamp()
    for points in tracks:
        times = [p[0] for p in points]
        i = bisect.bisect_left(times, t)
        if i < len(points) and times[i] == t:
            return {
                "lat": points[i][1],
                "lon": points[i][2],
                "altitude": points[i][3],
                "gap": 0,
                "method": "exact",
            }
        if not 0 < i < len(points):
            continue
        a, b = points[i - 1], points[i]
        gap = b[0] - a[0]
        if gap > max_gap:
            continue
        fraction = (t - a[0]) / gap

        # Great-circle interpolation also handles the antimeridian.
        def vector(p):
            lat, lon = map(math.radians, p[1:3])
            return [
                math.cos(lat) * math.cos(lon),
                math.cos(lat) * math.sin(lon),
                math.sin(lat),
            ]

        u, v = vector(a), vector(b)
        angle = math.acos(max(-1, min(1, sum(x * y for x, y in zip(u, v)))))
        if angle < 1e-10:
            w = u
        else:
            w = [
                (math.sin((1 - fraction) * angle) * x + math.sin(fraction * angle) * y)
                / math.sin(angle)
                for x, y in zip(u, v)
            ]
        lat = math.degrees(math.atan2(w[2], math.hypot(w[0], w[1])))
        lon = math.degrees(math.atan2(w[1], w[0]))
        altitude = (
            a[3] + fraction * (b[3] - a[3])
            if a[3] is not None and b[3] is not None
            else None
        )
        return {
            "lat": lat,
            "lon": lon,
            "altitude": altitude,
            "gap": gap,
            "method": "interpolated",
        }
    return None


def unmatched_reason(tracks, instant, max_gap, *, source="GPS"):
    if not tracks:
        return "No location track supplied."
    t = instant.timestamp()
    first = min(p[0][0] for p in tracks)
    last = max(p[-1][0] for p in tracks)
    point = "Timeline position" if source == "Timeline" else f"{source} track point"
    if t < first:
        return f"Before first {point} by {first - t:.2f} seconds."
    if t > last:
        return f"After last {point} by {t - last:.2f} seconds."
    for points in tracks:
        times = [p[0] for p in points]
        i = bisect.bisect_left(times, t)
        if 0 < i < len(times):
            gap = times[i] - times[i - 1]
            if gap > max_gap:
                before = dt.datetime.fromtimestamp(times[i - 1], UTC).isoformat()
                after = dt.datetime.fromtimestamp(times[i], UTC).isoformat()
                return f"{source} gap of {gap:.2f} seconds exceeds {max_gap:g}-second limit; bracketing points {before} and {after}."
    return f"Between separate {source} track segments; interpolation is disabled."


def unmatched_report(backup, manifest, phase):
    stamp = dt.datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    output = backup / f"gps-unmatched-{stamp}-{phase}.txt"
    unmatched = [r for r in manifest["records"] if r["gps"] is None]
    lines = [
        f"GPS unmatched report, generated {stamp}",
        f"Phase: {phase}",
        f"Unmatched photos: {len(unmatched)} / {len(manifest['records'])}",
        "Names below are the planned/final names. Existing GPS tags were retained.",
        "",
    ]
    for record in unmatched:
        lines.append(
            f"{record['target']} | original: {record['original']} | capture: {record['corrected']} | {record['gps_reason']}"
        )
    if not unmatched:
        lines.append("All photos matched GPS track points.")
    output.write_text("\n".join(lines) + "\n", encoding="utf-8")
    logger.info("GPS unmatched report: %s (%d photos)", output, len(unmatched))
    print(f"GPS unmatched report: {output}", flush=True)
    return str(output)


def capture_instant(meta, timezone=None):
    """Interpret an existing capture time without changing its stored metadata."""
    local = captured(meta)
    offset = meta.get("ExifIFD:OffsetTimeOriginal")
    if offset:
        if not re.fullmatch(r"[+-]\d{2}:\d{2}", str(offset)):
            raise ValueError("Invalid EXIF OffsetTimeOriginal")
        return dt.datetime.fromisoformat(local.isoformat() + str(offset))
    if not timezone:
        raise ValueError("Capture time has no UTC offset; provide --timezone")
    zone = ZoneInfo(timezone)
    candidates = {
        local.replace(tzinfo=zone, fold=fold).astimezone(UTC)
        for fold in (0, 1)
        if local.replace(tzinfo=zone, fold=fold)
        .astimezone(UTC)
        .astimezone(zone)
        .replace(tzinfo=None)
        == local
    }
    if len(candidates) != 1:
        raise ValueError(
            "Capture time is ambiguous or nonexistent in --timezone; supply an EXIF UTC offset"
        )
    return next(iter(candidates)).astimezone(zone)


def completed_marker(marker):
    previous = json.loads(marker.read_text(encoding="utf-8"))
    state = json.loads(
        (Path(previous["backup"]) / "state.json").read_text(encoding="utf-8")
    )
    if state["phase"] != "complete":
        raise ValueError("Previous run is unfinished; resume it first")
    return previous


def plan(args):
    folder, backup = args.folder.resolve(), args.backup.resolve()
    calibration_path = getattr(args, "calibration", None)
    timeline_path = getattr(args, "timeline", None)
    gpx_paths = args.gpx or []
    if isinstance(gpx_paths, Path):
        gpx_paths = [gpx_paths]
    location_path = gpx_paths or timeline_path

    if calibration_path and (args.reference or args.actual):
        raise ValueError(
            "--calibration cannot be combined with --reference or --actual"
        )
    correct_time = bool(calibration_path or args.reference or args.actual)
    rename = getattr(args, "rename", False)
    if (args.reference is None) != (args.actual is None):
        raise ValueError("--reference and --actual must be supplied together")
    if getattr(args, "gps_only", False) and (
        correct_time or rename or not location_path
    ):
        raise ValueError(
            "--gps-only requires --gpx or --timeline and cannot be combined with clock correction or --rename"
        )
    if not (correct_time or rename or location_path):
        raise ValueError(
            "Choose --gpx/--timeline, --reference with --actual, --calibration, or --rename"
        )
    if getattr(args, "only_missing_gps", False) and (
        correct_time or rename or not location_path
    ):
        raise ValueError(
            "--only-missing-gps requires GPS matching without time correction or renaming"
        )
    previous_run_id = None
    marker = folder / ".photo-clock-fix.json"
    if marker.exists():
        if correct_time or rename:
            raise ValueError(
                "Already processed folder: only GPS matching with unchanged names is allowed"
            )
        previous_run_id = completed_marker(marker)["run_id"]
    previous = None
    if backup.exists():
        if not args.resume:
            raise ValueError(
                "Backup directory already exists; add --resume to continue an unfinished plan"
            )
        previous = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
        if previous["ready"]:
            raise ValueError(
                "Plan is already complete; use apply with this recovery directory"
            )
        if previous["folder"] != str(folder):
            raise ValueError("Resume folder does not match the saved plan")
    elif args.resume:
        raise ValueError("No plan exists to resume")
    zone = ZoneInfo(args.timezone) if args.timezone else None
    actual = parse_iso_datetime(args.actual) if args.actual else None
    if correct_time:
        if zone is None:
            raise ValueError("Clock correction requires --timezone")
        if actual is not None and actual.utcoffset() is None:
            raise ValueError("--actual must include an explicit UTC offset")
        if (
            actual is not None
            and actual.utcoffset() != actual.astimezone(zone).utcoffset()
        ):
            raise ValueError("--actual UTC offset disagrees with --timezone")
    if rename and not re.fullmatch(r"[A-Za-z0-9_-]+", args.prefix):
        raise ValueError(
            "Prefix must contain only letters, digits, underscores or hyphens"
        )
    extensions = {
        "." + ext
        for x in args.extensions.split(",")
        if (ext := x.strip().lstrip(".").lower())
    }
    if not extensions:
        raise ValueError("--extensions must include at least one file extension")
    files = sorted(
        p
        for p in folder.iterdir()
        if p.is_file()
        and not p.is_symlink()
        and p.suffix.lower() in extensions
        and not p.name.startswith(".")
    )
    if not files:
        raise ValueError("No matching photos found")
    ignored_names = []
    if getattr(args, "only_missing_gps", False):
        ignored_names = [
            Path(meta["SourceFile"]).name
            for meta in exif(files, gps_inventory=True)
            if has_position(meta)
        ]
        files = [p for p in files if p.name not in ignored_names]
        if not files:
            raise ValueError("All matching photos already have GPS tags")
    reference = None
    if args.reference:
        for base in (folder, Path.cwd()):
            try:
                # Strict, so that ".." after a missing folder can't name another photo.
                candidate = (base / args.reference).resolve(strict=True)
            except OSError:
                continue
            if candidate in files:
                reference = candidate
                break
        if reference is None:
            raise ValueError("Reference must be one of the selected photos")
    print(f"Reading metadata for {len(files)} photos", flush=True)
    if previous:
        old = {r["original"]: r for r in previous["records"]}
        if set(old) != {p.name for p in files}:
            raise ValueError("Photo inventory changed since the interrupted plan")
        metadata = [old[p.name]["metadata"] for p in files]
        for p in files:
            st = p.stat()
            meta = old[p.name]["metadata"]
            saved_mtime = dt.datetime.strptime(
                meta["System:FileModifyDate"], "%Y:%m:%d %H:%M:%S%z"
            ).timestamp()
            if (
                st.st_size != meta["System:FileSize"]
                or abs(st.st_mtime - saved_mtime) > 2
            ):
                raise ValueError(f"Photo changed since interrupted plan: {p}")
    else:
        metadata = exif(files, all_tags=True)
    by_path = {Path(x["SourceFile"]): x for x in metadata}
    offset = (
        actual.astimezone(zone).replace(tzinfo=None) - captured(by_path[reference])
        if reference
        else dt.timedelta(0)
    )
    calibration = None
    drift = None
    if calibration_path:
        calibration = json.loads(calibration_path.read_text(encoding="utf-8"))
        if (
            not calibration.get("ready")
            or not calibration.get("reference")
            or not calibration.get("actual")
        ):
            raise ValueError(
                "Calibration must be a completed plan with an original clock reference"
            )
        ref_meta = next(
            r["metadata"]
            for r in calibration["records"]
            if r["original"] == calibration["reference"]
        )
        if not ref_meta.get("ExifIFD:OffsetTimeOriginal"):
            raise ValueError("Calibration reference needs an explicit EXIF UTC offset")
        actual = parse_iso_datetime(calibration["actual"])
        if actual.utcoffset() is None:
            raise ValueError("Calibration actual timestamp needs a UTC offset")
        drift = actual - capture_instant(ref_meta)
        for meta in metadata:
            if any(
                meta.get(k) != ref_meta.get(k)
                for k in (
                    "IFD0:Model",
                    "Sony:InternalSerialNumber",
                    "ExifIFD:OffsetTimeOriginal",
                )
            ):
                raise ValueError(
                    "Camera identity or UTC offset differs from calibration reference"
                )
        logger.info(
            "Reused calibration; UTC clock correction %.6f seconds",
            drift.total_seconds(),
        )
    timeline = (
        Timeline(timeline_path, getattr(args, "max_accuracy", DEFAULT_MAX_ACCURACY))
        if timeline_path
        else None
    )
    if timeline:
        logger.info("Timeline sample filtering: %s", dict(timeline.stats))
    tracks = load_tracks(
        gpx_paths, getattr(args, "gpx_gap_policy", DEFAULT_GPX_GAP_POLICY)
    )

    def natural(p):
        return [
            int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", p.name)
        ]

    use_shutter = all(
        isinstance(by_path[p].get("Sony:ShutterCount"), int) for p in files
    )
    identities = {
        (by_path[p].get("IFD0:Model"), by_path[p].get("Sony:InternalSerialNumber"))
        for p in files
    }
    if correct_time and len(identities) > 1:
        raise ValueError(
            "Mixed cameras detected; use a separate run and clock reference for each camera"
        )
    files.sort(
        key=lambda p: (
            captured(by_path[p])
            if correct_time
            else capture_instant(by_path[p], args.timezone),
            by_path[p]["Sony:ShutterCount"] if use_shutter else 0,
            natural(p),
        )
    )

    selected_identities = {file_identity(p) for p in files}
    run_id = previous["run_id"] if previous else uuid.uuid4().hex
    records = []
    for i, p in enumerate(files, 1):
        corrected = (
            (captured(by_path[p]) + offset).replace(tzinfo=zone)
            if correct_time
            else capture_instant(by_path[p], args.timezone)
        )
        if drift is not None:
            corrected = (
                capture_instant(by_path[p]).astimezone(UTC) + drift
            ).astimezone(zone)
        # A single wall-clock offset cannot resolve a skipped or repeated time.
        elif correct_time and (
            corrected.utcoffset() != actual.utcoffset()
            or corrected.astimezone(UTC).astimezone(zone).replace(tzinfo=None)
            != corrected.replace(tzinfo=None)
            or corrected.replace(fold=0).utcoffset()
            != corrected.replace(fold=1).utcoffset()
        ):
            raise ValueError(
                "Photos cross a timezone offset transition; split into separate runs"
            )
        name = (
            f"{args.prefix}{i:0{args.digits}d}{p.suffix.upper()}" if rename else p.name
        )
        target = folder / name
        if target.is_symlink() or (
            target.exists() and file_identity(target) not in selected_identities
        ):
            raise ValueError(f"Destination collision: {target}")
        if strip(by_path[p], p.stat().st_size)[1] == 0:
            raise ValueError(
                f"Unsupported RAW layout: {p.name}. Expected one contiguous SubIFD strip."
            )
        records.append(
            {
                "correct_time": correct_time,
                "original": p.name,
                "target": name,
                "stage": f".photo-clock-{run_id}-{i}{p.suffix}",
                "corrected": corrected.isoformat(timespec="microseconds"),
                "metadata": by_path[p],
            }
        )
        records[-1]["gps"], records[-1]["gps_reason"] = match_locations(
            tracks,
            timeline,
            corrected,
            args.max_gap,
            getattr(args, "timeline_max_gap", DEFAULT_TIMELINE_MAX_GAP),
            getattr(args, "stationary_radius", DEFAULT_STATIONARY_RADIUS),
            getattr(args, "stationary_max_gap", DEFAULT_STATIONARY_MAX_GAP),
            position,
            unmatched_reason,
        )
    backup.mkdir(parents=True, exist_ok=True)
    (backup / "bytes").mkdir(exist_ok=True)
    if previous:
        old_records = {r["original"]: (j, r) for j, r in enumerate(previous["records"])}
        for r in records:
            j, old = old_records[r["original"]]
            if "backup" in old:
                r["backup"] = old["backup"]
                r["backup_file"] = old.get("backup_file", f"{j}.gz")
    for r in records:
        r.setdefault("backup_file", r["original"] + ".gz")
    gpx_sources = [
        {
            "path": source.path,
            "creator": source.creator,
            "sha256": hash_region(path, 0, path.stat().st_size),
        }
        for path, source in zip(gpx_paths, tracks.sources)
    ]
    manifest = {
        "version": 1,
        "folder": str(folder),
        "run_id": run_id,
        "timezone": args.timezone,
        "reference": reference.name if reference else None,
        "correct_time": correct_time,
        "rename": rename,
        "previous_run_id": previous_run_id,
        "ignored_names": ignored_names,
        "only_missing_gps": getattr(args, "only_missing_gps", False),
        "timeline_max_gap": getattr(args, "timeline_max_gap", DEFAULT_TIMELINE_MAX_GAP),
        "gpx_gap_policy": getattr(args, "gpx_gap_policy", DEFAULT_GPX_GAP_POLICY),
        "gpx_creator": tracks.sources[0].creator if len(gpx_paths) == 1 else None,
        "gpx_sources": gpx_sources,
        "stationary_radius": getattr(
            args, "stationary_radius", DEFAULT_STATIONARY_RADIUS
        ),
        "stationary_max_gap": getattr(
            args, "stationary_max_gap", DEFAULT_STATIONARY_MAX_GAP
        ),
        "actual": args.actual,
        "calibration_path": str(calibration_path.resolve())
        if calibration_path
        else None,
        "calibration_sha256": hash_region(
            calibration_path, 0, calibration_path.stat().st_size
        )
        if calibration_path
        else None,
        "utc_correction_seconds": drift.total_seconds() if drift is not None else None,
        "timeline_path": str(timeline_path.resolve()) if timeline_path else None,
        "timeline_sha256": hash_region(timeline_path, 0, timeline_path.stat().st_size)
        if timeline_path
        else None,
        "timeline_stats": dict(timeline.stats) if timeline else None,
        "max_accuracy": getattr(args, "max_accuracy", DEFAULT_MAX_ACCURACY),
        "offset_seconds": offset.total_seconds() if drift is None else None,
        "gpx_path": str(gpx_paths[0].resolve()) if len(gpx_paths) == 1 else None,
        "exiftool_version": subprocess.check_output(
            ["exiftool", "-ver"], text=True
        ).strip(),
        "gpx_sha256": gpx_sources[0]["sha256"] if len(gpx_paths) == 1 else None,
        "max_gap": args.max_gap,
        "tie_breaker": "Sony:ShutterCount" if use_shutter else "natural filename",
        "records": records,
        "ready": False,
    }
    save(backup / "manifest.json", manifest)
    if drift is not None:
        print(
            f"Reused UTC clock correction: {drift.total_seconds()} seconds", flush=True
        )
    print(
        f"Clock correction: {('reused calibration' if drift is not None else str(offset.total_seconds()) + ' seconds') if correct_time else 'disabled'}; GPS matches: {sum(r['gps'] is not None for r in records)}/{len(records)}",
        flush=True,
    )
    for i, record in enumerate(records):
        if "backup" in record:
            logger.info("Reusing completed backup for %s", record["original"])
            continue
        logger.info("Backing up %d/%d %s", i + 1, len(records), record["original"])
        record["backup"] = backup_one(
            folder / record["original"],
            record["metadata"],
            backup / "bytes" / record["backup_file"],
        )
        if i % 25 == 0 or i == len(records) - 1:
            save(backup / "manifest.json", manifest)
            print(f"Backed up and hashed {i + 1}/{len(records)}", flush=True)
    manifest["ready"] = True
    save(backup / "manifest.json", manifest)
    unmatched_report(backup, manifest, "planned")
    print("Backup complete. No photos have been modified.", flush=True)


def load(backup):
    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    if not manifest["ready"]:
        raise ValueError("Backup is incomplete; no changes are allowed")
    return manifest


def reconstructed(backup, index, record, source, meta, output=None):
    info = record["backup"]
    offset, length = strip(meta, source.stat().st_size)
    if length != info["length"]:
        raise ValueError(f"RAW length changed: {source}")
    for preview in info.get("previews", {}).values():
        if (
            meta.get(preview["size_tag"]) != preview["length"]
            or hash_region(source, meta[preview["start_tag"]], preview["length"])
            != preview["sha256"]
        ):
            raise ValueError(f"Embedded preview changed: {source}")
    digest, raw = hashlib.sha256(), hashlib.sha256()

    def consume(data):
        digest.update(data)
        if output:
            output.write(data)

    with (
        gzip.open(
            backup / "bytes" / record.get("backup_file", f"{index}.gz"), "rb"
        ) as saved,
        source.open("rb") as current,
    ):
        for count, stream in [
            (info["offset"], saved),
            (length, current),
            (info["size"] - info["offset"] - length, saved),
        ]:
            if stream is current:
                current.seek(offset)
            while count:
                data = stream.read(min(count, CHUNK))
                if not data:
                    raise ValueError("Truncated restoration input")
                if stream is current:
                    raw.update(data)
                consume(data)
                count -= len(data)
        if saved.read(1):
            raise ValueError("Backup has unexpected trailing data")
    if digest.hexdigest() != info["sha256"] or raw.hexdigest() != info["raw_sha256"]:
        raise ValueError(f"Byte-exact recovery/integrity check failed: {source}")
    return digest.hexdigest()


# Tags that describe the quality of the old fix. A new position does not inherit
# them, so they are cleared in EXIF and XMP when a GPS match is written.
GPS_FIX_QUALITY_TAGS = (
    "GPSDOP",
    "GPSStatus",
    "GPSMeasureMode",
    "GPSSatellites",
    "GPSDifferential",
    "GPSHPositioningError",
)

# The GPS tags write_args() writes or clears. check_metadata() exempts only
# these (plus GPSVersionID, which ExifTool may add), so a change to any other
# GPS tag, such as a destination tag, is reported.
GPS_WRITTEN_KEYS = {
    "GPS:" + tag
    for tag in (
        "GPSLatitude",
        "GPSLatitudeRef",
        "GPSLongitude",
        "GPSLongitudeRef",
        "GPSAltitude",
        "GPSAltitudeRef",
        "GPSDateStamp",
        "GPSTimeStamp",
        "GPSMapDatum",
        "GPSProcessingMethod",
        "GPSVersionID",
        *GPS_FIX_QUALITY_TAGS,
    )
}

# Copies of the capture position that XMP can hold. They are removed when a new EXIF
# position is written. The place shown in the photo, its destination and all other XMP stay.
XMP_CAPTURE_FIX_KEYS = {
    "XMP-exif:GPSLatitude",
    "XMP-exif:GPSLongitude",
    "XMP-exif:GPSAltitude",
    "XMP-exif:GPSAltitudeRef",
    "XMP-exif:GPSDateTime",
    "XMP-exif:GPSMapDatum",
    "XMP-exif:GPSProcessingMethod",
    *("XMP-exif:" + tag for tag in GPS_FIX_QUALITY_TAGS),
    "XMP-iptcExt:LocationCreatedGPSLatitude",
    "XMP-iptcExt:LocationCreatedGPSLongitude",
    "XMP-iptcExt:LocationCreatedGPSAltitude",
    "XMP-iptcExt:LocationCreatedGPSAltitudeRef",
}


def has_position(meta):
    # XMP can hold empty values. Zero is a valid coordinate.
    return any(
        all(
            meta.get(prefix + tag) not in (None, "")
            for tag in ("GPSLatitude", "GPSLongitude")
        )
        for prefix in ("GPS:", "XMP-exif:", "XMP-iptcExt:LocationCreated")
    )


def file_create_date_arg(record):
    if not record.get("set_birthtime"):
        return None
    if record.get("correct_time", True):
        instant = dt.datetime.fromisoformat(record["corrected"])
        stamp = instant.strftime("%Y:%m:%d %H:%M:%S")
        fraction = f"{instant.microsecond:06d}"
        zone = instant.strftime("%z")
        zone = zone[:3] + ":" + zone[3:]
        return f"-FileCreateDate={stamp}.{fraction}{zone}"
    if record["backup"].get("birthtime") is not None:
        birth = dt.datetime.fromtimestamp(record["backup"]["birthtime"], UTC)
        return f"-FileCreateDate={birth:%Y:%m:%d %H:%M:%S}+00:00"
    return None


def write_args(record):
    instant = dt.datetime.fromisoformat(record["corrected"])
    stamp = instant.strftime("%Y:%m:%d %H:%M:%S")
    fraction = f"{instant.microsecond:06d}"
    zone = instant.strftime("%z")
    zone = zone[:3] + ":" + zone[3:]
    args = []
    if record.get("correct_time", True):
        for tag in [
            "ExifIFD:DateTimeOriginal",
            "ExifIFD:CreateDate",
            "IFD0:ModifyDate",
        ]:
            args.append(f"-{tag}={stamp}")
        if "IFD1:ModifyDate" in record["metadata"]:
            args.append(f"-IFD1:ModifyDate={stamp}")
        if "Sony:SonyDateTime" in record["metadata"]:
            args.append(f"-Sony:SonyDateTime={stamp}")
        for tag in ["SubSecTimeOriginal", "SubSecTimeDigitized", "SubSecTime"]:
            args.append(f"-ExifIFD:{tag}={fraction}")
        for tag in ["OffsetTimeOriginal", "OffsetTimeDigitized", "OffsetTime"]:
            args.append(f"-ExifIFD:{tag}={zone}")
    gps = record["gps"]
    if gps:
        utc = instant.astimezone(UTC)
        args += [
            f"-GPS:GPSLatitude={abs(gps['lat']):.12f}",
            f"-GPS:GPSLatitudeRef={'N' if gps['lat'] >= 0 else 'S'}",
            f"-GPS:GPSLongitude={abs(gps['lon']):.12f}",
            f"-GPS:GPSLongitudeRef={'E' if gps['lon'] >= 0 else 'W'}",
            f"-GPS:GPSDateStamp={utc:%Y:%m:%d}",
            f"-GPS:GPSTimeStamp={utc:%H:%M:%S}.{utc.microsecond:06d}",
            "-GPS:GPSMapDatum=WGS-84",
            f"-GPS:GPSProcessingMethod={gps.get('processing_method', 'GPS')}",
            # Do not leave stale fix-quality tags from an earlier fix.
            *(f"-GPS:{tag}=" for tag in GPS_FIX_QUALITY_TAGS),
        ]
        if gps["altitude"] is None:
            # Do not leave stale altitude tags from an earlier track.
            args += ["-GPS:GPSAltitude=", "-GPS:GPSAltitudeRef="]
        if gps["altitude"] is not None:
            args += [
                f"-GPS:GPSAltitude={abs(gps['altitude']):.6f}",
                f"-GPS:GPSAltitudeRef#={0 if gps['altitude'] >= 0 else 1}",
            ]
        args += [
            f"-{key}="
            for key in sorted(XMP_CAPTURE_FIX_KEYS & record["metadata"].keys())
        ]
        # ExifTool normally replaces the XMP toolkit when editing a packet.
        # Preserve its original value (or absence) if other XMP data remains.
        toolkit = "XMP-x:XMPToolkit"
        if XMP_CAPTURE_FIX_KEYS & record["metadata"].keys() and any(
            k.startswith("XMP-") and k not in XMP_CAPTURE_FIX_KEYS and k != toolkit
            for k in record["metadata"]
        ):
            args.append(f"-{toolkit}={record['metadata'].get(toolkit, '')}")
    create_date = file_create_date_arg(record)
    if create_date is not None:
        args.append(create_date)
    return args


def check_metadata(record, meta):
    allowed = {
        "SourceFile",
        "IFD0:ModifyDate",
        "IFD1:ModifyDate",
        "ExifIFD:DateTimeOriginal",
        "ExifIFD:CreateDate",
        "Sony:SonyDateTime",
        "ExifIFD:OffsetTime",
        "ExifIFD:OffsetTimeOriginal",
        "ExifIFD:OffsetTimeDigitized",
        "ExifIFD:SubSecTime",
        "ExifIFD:SubSecTimeOriginal",
        "ExifIFD:SubSecTimeDigitized",
        "IFD0:PreviewImageStart",
        "IFD1:ThumbnailOffset",
        "SubIFD:StripOffsets",
        "SR2:SR2SubIFDLength",
        "SR2:SR2SubIFDOffset",
    }
    if not record.get("correct_time", True):
        allowed = {key for key in allowed if not ("Date" in key or "Time" in key)}
    for key in record["metadata"].keys() | meta.keys():
        if key in allowed or key.startswith(("System:", "Composite:", "ExifTool:")):
            continue
        if record["gps"] and (key in GPS_WRITTEN_KEYS or key in XMP_CAPTURE_FIX_KEYS):
            continue
        # ExifTool removes the XMP toolkit tag with an empty XMP packet.
        if (
            record["gps"]
            and key == "XMP-x:XMPToolkit"
            and key not in meta
            and XMP_CAPTURE_FIX_KEYS & record["metadata"].keys()
            and not any(k.startswith("XMP-") for k in meta)
        ):
            continue
        if record["metadata"].get(key) != meta.get(key):
            raise ValueError(f"Unrelated metadata changed: {key}")
    instant = dt.datetime.fromisoformat(record["corrected"])
    stamp = instant.strftime("%Y:%m:%d %H:%M:%S")
    expected_zone = instant.strftime("%z")
    expected_zone = expected_zone[:3] + ":" + expected_zone[3:]
    if record.get("correct_time", True):
        for tag in [
            "ExifIFD:DateTimeOriginal",
            "ExifIFD:CreateDate",
            "IFD0:ModifyDate",
            "IFD1:ModifyDate",
            "Sony:SonyDateTime",
        ]:
            written = tag in record["metadata"] or tag in [
                "ExifIFD:DateTimeOriginal",
                "ExifIFD:CreateDate",
                "IFD0:ModifyDate",
            ]
            if written and meta.get(tag) != stamp:
                raise ValueError(f"{tag} mismatch: {meta.get(tag)!r} vs {stamp!r}")
        for tag in ["OffsetTime", "OffsetTimeOriginal", "OffsetTimeDigitized"]:
            if meta.get("ExifIFD:" + tag) != expected_zone:
                raise ValueError(f"{tag} mismatch")
        for tag in ["SubSecTime", "SubSecTimeOriginal", "SubSecTimeDigitized"]:
            # ExifTool -n may present the digits as either text or a JSON integer.
            if str(meta.get("ExifIFD:" + tag)).zfill(6) != f"{instant.microsecond:06d}":
                raise ValueError(f"{tag} mismatch")
    if record["gps"]:
        if meta.get("GPS:GPSProcessingMethod") != record["gps"].get(
            "processing_method", "GPS"
        ):
            raise ValueError("GPS processing method mismatch")
        if meta.get("GPS:GPSMapDatum") != "WGS-84":
            raise ValueError("GPS map datum mismatch")
        if {"GPS:GPSHPositioningError", "XMP-exif:GPSHPositioningError"} & meta.keys():
            raise ValueError("Unexpected horizontal error tag")
        stale_quality = {
            prefix + tag
            for prefix in ("GPS:", "XMP-exif:")
            for tag in GPS_FIX_QUALITY_TAGS
        } & meta.keys()
        if stale_quality:
            raise ValueError(
                "Unexpected GPS fix quality tag: " + ", ".join(sorted(stale_quality))
            )
        stale_xmp_fix = XMP_CAPTURE_FIX_KEYS & meta.keys()
        if stale_xmp_fix:
            raise ValueError(
                "Unexpected capture fix in XMP: " + ", ".join(sorted(stale_xmp_fix))
            )
        if record["gps"]["altitude"] is None and any(
            k in meta
            for k in (
                "GPS:GPSAltitude",
                "GPS:GPSAltitudeRef",
            )
        ):
            raise ValueError("Unexpected altitude tag")
        for key, tag, ref in [
            ("lat", "GPSLatitude", "GPSLatitudeRef"),
            ("lon", "GPSLongitude", "GPSLongitudeRef"),
        ]:
            value = float(meta["GPS:" + tag])
            if meta["GPS:" + ref] in ["S", "W"]:
                value = -abs(value)
            if abs(value - record["gps"][key]) > 1e-7:
                raise ValueError(f"{tag} mismatch")
        altitude = record["gps"]["altitude"]
        if altitude is not None:
            read_altitude = float(meta["GPS:GPSAltitude"])
            if int(meta["GPS:GPSAltitudeRef"]) == 1:
                read_altitude = -abs(read_altitude)
            if abs(read_altitude - altitude) > 1e-4:
                raise ValueError("GPS altitude mismatch")
        utc = instant.astimezone(UTC)
        if meta.get("GPS:GPSDateStamp") != utc.strftime("%Y:%m:%d"):
            raise ValueError("GPS date mismatch")
        h, m, s = map(float, str(meta["GPS:GPSTimeStamp"]).split(":"))
        if (
            abs(
                h * 3600
                + m * 60
                + s
                - (
                    utc.hour * 3600
                    + utc.minute * 60
                    + utc.second
                    + utc.microsecond / 1e6
                )
            )
            > 1e-4
        ):
            raise ValueError("GPS time mismatch")


def path_exists(path):
    # Path.exists() returns false for a dangling symlink.
    return path.is_symlink() or path.exists()


def stage_signature(stage, sha256=None):
    st = stage.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Staged photo is not a regular file: {stage}")
    # Verify the file identity and its exact bytes, not merely the run marker
    # or a predictable name. ctime also detects an inode reused at this path.
    return {
        "device": st.st_dev,
        "inode": st.st_ino,
        "ctime_ns": st.st_ctime_ns,
        "sha256": sha256 if sha256 is not None else hash_region(stage, 0, st.st_size),
    }


def check_retry_stage(stage, receipt):
    if (
        receipt is not None
        and not stage.is_symlink()
        and stage.is_file()
        and stage_signature(stage) == receipt
    ):
        return
    raise ValueError(
        f"Unrecognized staging file: {stage}. Move it out of the photo folder "
        "and run apply again; the original photo is still present."
    )


def apply(args):
    backup = args.backup.resolve()
    manifest = load(backup)
    folder = Path(manifest["folder"])
    if manifest.get("only_missing_gps") and any(
        r["gps"] and has_position(r["metadata"]) for r in manifest["records"]
    ):
        raise ValueError(
            "This --only-missing-gps plan would replace a position stored in XMP. Create a new plan."
        )
    marker = folder / ".photo-clock-fix.json"
    if (
        marker.exists()
        and json.loads(marker.read_text(encoding="utf-8"))["run_id"]
        != manifest["run_id"]
    ):
        old = completed_marker(marker)
        if (
            manifest.get("previous_run_id") != old["run_id"]
            or manifest.get("correct_time", True)
            or manifest.get("rename", True)
        ):
            raise ValueError("Folder belongs to a different run")
    save(marker, {"run_id": manifest["run_id"], "backup": str(backup)})
    state_path = backup / "state.json"
    state = (
        json.loads(state_path.read_text(encoding="utf-8"))
        if state_path.exists()
        else {"written": [], "renamed": [], "phase": "write"}
    )
    records = manifest["records"]
    if "filesystem_dates_prepared" not in manifest:
        for i, record in enumerate(records):
            original = folder / record["original"]
            if "birthtime" not in record["backup"]:
                if i not in state["written"] and original.is_symlink():
                    raise ValueError(f"Original photo is a symlink: {original}")
                if not original.is_symlink() and original.exists():
                    record["backup"]["birthtime"] = getattr(
                        original.stat(), "st_birthtime", None
                    )
            # SetFile restores the old creation date for GPS-only rewrites.
            record["set_birthtime"] = bool(
                sys.platform == "darwin"
                and shutil.which("SetFile")
                and (
                    record.get("correct_time", True)
                    or record["backup"].get("birthtime") is not None
                )
            )
        manifest["filesystem_dates_prepared"] = True
        save(backup / "manifest.json", manifest)
    extensions = {Path(r["original"]).suffix.lower() for r in records}
    allowed_names = {r[k] for r in records for k in ["original", "stage", "target"]}
    allowed_names.update(manifest.get("ignored_names", []))
    unexpected = [
        p.name
        for p in folder.iterdir()
        if p.is_file()
        and not p.is_symlink()
        and p.suffix.lower() in extensions
        and not p.name.startswith(".")
        and p.name not in allowed_names
    ]
    if unexpected:
        raise ValueError(f"New photos appeared after planning: {unexpected[:5]}")
    ownership = state.setdefault("stage_ownership", {})
    # Files of an earlier run may have been replaced since it was interrupted.
    written_before = set(state["written"])
    log_lock = threading.Lock()

    def verify_resumed_photo(i, r, path):
        receipt = ownership.get(str(i))
        if receipt is not None:
            if hash_region(path, 0, path.stat().st_size) != receipt["sha256"]:
                raise ValueError(f"Photo changed since this run wrote it: {path}")
            return
        meta = exif([path], all_tags=True)[0]
        check_metadata(r, meta)
        reconstructed(backup, i, r, path, meta)

    def set_dates_and_mode(r, stage, restore_birthtime=False):
        if restore_birthtime:
            create_date = file_create_date_arg(r)
            if create_date is not None:
                result = subprocess.run(
                    ["exiftool", create_date, str(stage)],
                    capture_output=True,
                    check=False,
                    text=True,
                )
                with (
                    log_lock,
                    (backup / "exiftool.log").open("a", encoding="utf-8") as log,
                ):
                    log.write(
                        f"{dt.datetime.now(UTC).isoformat()} file={r['original']} returncode={result.returncode}\n{result.stdout}{result.stderr}\n"
                    )
                if result.returncode or re.search(
                    r"^(?:Error\s*:|Warning:\s+Error\b)", result.stderr, re.MULTILINE
                ):
                    raise ValueError(f"ExifTool failed for {stage}: {result.stderr}")
        if r.get("correct_time", True):
            os.utime(
                stage, (dt.datetime.fromisoformat(r["corrected"]).timestamp(),) * 2
            )
        else:
            os.utime(stage, ns=(r["backup"]["atime_ns"], r["backup"]["mtime_ns"]))
        os.chmod(stage, r["backup"]["mode"] & 0o777)

    def check_resumed_stage(i, r, stage, verify_legacy=True):
        # Inode numbers can change on exFAT, so they can't identify the stage.
        # A second hard link shows that the file is also used elsewhere.
        if stage.stat().st_nlink > 1:
            raise ValueError(
                f"Staged photo has another hard link: {stage}. Put a separate copy "
                "of it at this path and run apply again."
            )
        if verify_legacy or str(i) in ownership:
            verify_resumed_photo(i, r, stage)

    if state["phase"] == "write":
        # Targets may currently be originals selected for this run (including
        # case-only renames). All other existing targets are collisions.
        remaining_originals = {
            folder / r["original"]
            for i, r in enumerate(records)
            if i not in state["written"]
        }
        original_identities = {
            file_identity(original)
            for original in remaining_originals
            if original.is_file() and not original.is_symlink()
        }
        directory_entries = set(folder.iterdir())
        for r in records:
            target = folder / r["target"]
            if target.is_symlink() or (
                target.exists()
                and (
                    file_identity(target) not in original_identities
                    or (
                        target in directory_entries
                        and target not in remaining_originals
                    )
                )
            ):
                raise ValueError(f"Rename collision: {target}")
        for i, r in enumerate(records):
            original, stage = folder / r["original"], folder / r["stage"]
            if i not in state["written"]:
                if original.is_symlink():
                    raise ValueError(f"Original photo is a symlink: {original}")
                if original.exists():
                    if not original.is_file():
                        raise ValueError(
                            f"Original photo is not a regular file: {original}"
                        )
                    if path_exists(stage):
                        check_retry_stage(stage, ownership.get(str(i)))
        state_lock = threading.Lock()

        def process(i, r):
            logger.info(
                "Applying %d/%d %s -> %s; capture=%s; GPS=%s",
                i + 1,
                len(records),
                r["original"],
                r["target"],
                r["corrected"],
                "matched" if r["gps"] else r["gps_reason"],
            )
            if r["gps"]:
                logger.info(
                    "GPS provenance file=%s source=%s method=%s gap_seconds=%s approximate=%s",
                    r["original"],
                    r["gps"].get("source", "GPX"),
                    r["gps"]["method"],
                    r["gps"]["gap"],
                    r["gps"].get("approximate", False),
                )
            original, stage = folder / r["original"], folder / r["stage"]
            if original.is_symlink():
                raise ValueError(f"Original photo is a symlink: {original}")
            # An original that appears later is unverified and must be kept.
            has_original = original.exists()
            if has_original:
                if not original.is_file():
                    raise ValueError(
                        f"Original photo is not a regular file: {original}"
                    )
                if (
                    hash_region(original, 0, original.stat().st_size)
                    != r["backup"]["sha256"]
                ):
                    raise ValueError(f"Original changed since backup: {original}")
                if path_exists(stage):
                    check_retry_stage(stage, ownership.get(str(i)))
                    # Retire the old receipt before retrying. A newly created
                    # but unfinished stage must not inherit old ownership.
                    with state_lock:
                        del ownership[str(i)]
                        save(state_path, state)
                    stage.unlink()  # Verified original and recorded stage; safe retry.
                edits = write_args(r)
                if not r.get("correct_time", True) and not r["gps"]:
                    with original.open("rb") as source, stage.open("xb") as out:
                        shutil.copyfileobj(source, out, CHUNK)
                    shutil.copystat(original, stage)
                    if r.get("set_birthtime"):
                        result = subprocess.run(
                            ["exiftool"] + edits + [str(stage)],
                            capture_output=True,
                            check=False,
                            text=True,
                        )
                    else:
                        result = subprocess.CompletedProcess(
                            [], 0, "Copied unchanged photo\n", ""
                        )
                else:
                    result = subprocess.run(
                        ["exiftool", "-o", str(stage)] + edits + [str(original)],
                        capture_output=True,
                        check=False,
                        text=True,
                    )
                with (
                    log_lock,
                    (backup / "exiftool.log").open("a", encoding="utf-8") as log,
                ):
                    log.write(
                        f"{dt.datetime.now(UTC).isoformat()} file={r['original']} returncode={result.returncode}\n{result.stdout}{result.stderr}\n"
                    )
                # ExifTool reports a failed macOS creation date as "Warning: Error 256
                # running ..." and still exits with 0.
                if result.returncode or re.search(
                    r"^(?:Error\s*:|Warning:\s+Error\b)", result.stderr, re.MULTILINE
                ):
                    raise ValueError(f"ExifTool failed for {original}: {result.stderr}")
            elif not path_exists(stage):
                raise ValueError(f"Both original and staged photo missing: {original}")
            if stage.is_symlink() or not stage.is_file():
                raise ValueError(f"Staged photo is not a regular file: {stage}")
            if not has_original:
                check_resumed_stage(i, r, stage, verify_legacy=False)
            meta = exif([stage], all_tags=True)[0]
            check_metadata(r, meta)
            reconstructed(backup, i, r, stage, meta)
            # Hash before setting final dates so this additional read cannot
            # disturb the saved access time of an unchanged GPS-only photo.
            stage_sha256 = (
                hash_region(stage, 0, stage.stat().st_size) if has_original else None
            )
            set_dates_and_mode(r, stage, restore_birthtime=not has_original)
            # Commit the journal only after the staged file is durable.
            with stage.open("rb") as f:
                os.fsync(f.fileno())
            if has_original:
                # Save ownership before unlinking the original. If interrupted
                # before this journal write, the unrecorded stage is ambiguous:
                # refuse to delete it, but leave the verified original intact.
                receipt = stage_signature(stage, stage_sha256)
                with state_lock:
                    ownership[str(i)] = receipt
                    save(state_path, state)
                original.unlink()
            return i

        executor = ThreadPoolExecutor(max_workers=args.workers)
        futures = [
            executor.submit(process, i, r)
            for i, r in enumerate(records)
            if i not in state["written"]
        ]
        try:
            for future in as_completed(futures):
                i = future.result()
                with state_lock:
                    state["written"].append(i)
                    save(state_path, state)
                    count = len(state["written"])
                if count % 10 == 0 or count == len(records):
                    print(f"Corrected and verified {count}/{len(records)}", flush=True)
        finally:
            # Stop queued work on failure; allow already-running files to finish safely.
            executor.shutdown(wait=True, cancel_futures=True)
        state["phase"] = "rename"
        save(state_path, state)
    if state["phase"] == "rename":
        for i, r in enumerate(records):
            if i in state["renamed"]:
                continue
            stage, target = folder / r["stage"], folder / r["target"]
            if path_exists(stage):
                if stage.is_symlink() or not stage.is_file():
                    raise ValueError(f"Staged photo is not a regular file: {stage}")
                if i in written_before:
                    check_resumed_stage(i, r, stage)
                    # A copy put here as advised above has its own dates and mode.
                    set_dates_and_mode(r, stage, restore_birthtime=True)
                    with stage.open("rb") as f:
                        os.fsync(f.fileno())
                # Check last: reading the stage takes time.
                if path_exists(target):
                    raise ValueError(f"Rename collision: {target}")
                stage.rename(target)
            elif target.is_symlink() or not target.is_file():
                raise ValueError(f"Rename input missing: {stage}")
            else:
                if target.stat().st_nlink > 1:
                    raise ValueError(
                        f"Target photo has another hard link: {target}. Put a separate copy "
                        "of it at this path and run apply again."
                    )
                verify_resumed_photo(i, r, target)
                set_dates_and_mode(r, target, restore_birthtime=True)
                with target.open("rb") as f:
                    os.fsync(f.fileno())
            state["renamed"].append(i)
            save(state_path, state)
        state["phase"] = "complete"
        save(state_path, state)
    unmatched_report(backup, manifest, "applied")
    print("Apply complete. Run verify for the final independent readback.", flush=True)


def verify(args):
    backup = args.backup.resolve()
    manifest = load(backup)
    folder = Path(manifest["folder"])
    records = manifest["records"]
    metas = exif([folder / r["target"] for r in records], all_tags=True)
    report = {
        "photos": len(records),
        "checked": 0,
        "gps_matched": sum(r["gps"] is not None for r in records),
        "gps_unmatched": [r["target"] for r in records if r["gps"] is None],
        "offset_seconds": manifest["offset_seconds"],
        "failures": [],
    }
    for i, (r, meta) in enumerate(zip(records, metas)):
        try:
            check_metadata(r, meta)
            reconstructed(backup, i, r, folder / r["target"], meta)
            if (
                abs(
                    (folder / r["target"]).stat().st_mtime
                    - (
                        dt.datetime.fromisoformat(r["corrected"]).timestamp()
                        if r.get("correct_time", True)
                        else r["backup"]["mtime_ns"] / 1e9
                    )
                )
                > 2
            ):
                raise ValueError("Filesystem modification time mismatch")
            if (
                r.get("set_birthtime")
                and abs(
                    (folder / r["target"]).stat().st_birthtime
                    - (
                        dt.datetime.fromisoformat(r["corrected"]).timestamp()
                        if r.get("correct_time", True)
                        else r["backup"]["birthtime"]
                    )
                )
                > 2
            ):
                raise ValueError("Filesystem creation time mismatch")
            report["checked"] += 1
            logger.info(
                "Verified %d/%d %s: metadata, RAW, previews and byte-exact reconstruction passed",
                i + 1,
                len(records),
                r["target"],
            )
        except Exception as e:
            logger.exception("Verification failed for %s", r["target"])
            report["failures"].append({"file": r["target"], "error": str(e)})
        if i % 25 == 0 or i == len(records) - 1:
            print(f"Final verification {i + 1}/{len(records)}", flush=True)
            save(backup / "verification.json", report)
    if len(metas) != len(records):
        raise ValueError("Metadata record count mismatch")
    report["unmatched_report"] = unmatched_report(backup, manifest, "verified")
    save(backup / "verification.json", report)
    print(
        json.dumps({k: v for k, v in report.items() if k != "gps_unmatched"}, indent=2)
    )
    if report["failures"]:
        raise ValueError("Verification failed; see verification.json")


def restore(args):
    backup = args.backup.resolve()
    manifest = load(backup)
    folder = Path(manifest["folder"])
    destination = args.output.resolve()
    if destination == folder:
        raise ValueError(
            "Restore to a separate directory, then review before replacing photos"
        )
    destination.mkdir(parents=True, exist_ok=True)
    for i, r in enumerate(manifest["records"]):
        target = destination / r["original"]
        if target.is_symlink():
            raise ValueError(f"Restore destination is a symlink: {target}")
        if target.exists():
            if hash_region(target, 0, target.stat().st_size) == r["backup"]["sha256"]:
                continue
            raise ValueError(
                f"Restore destination exists with different content: {target}"
            )
        source = None
        meta = None
        seen_candidates = set()
        for key in ["stage", "original", "target"]:
            candidate = folder / r[key]
            if candidate.is_symlink() or not candidate.exists():
                continue
            identity = file_identity(candidate)
            if identity in seen_candidates:
                continue
            seen_candidates.add(identity)
            candidate_meta = exif([candidate])[0]
            offset, length = strip(candidate_meta, candidate.stat().st_size)
            if (
                length == r["backup"]["length"]
                and hash_region(candidate, offset, length) == r["backup"]["raw_sha256"]
            ):
                source, meta = candidate, candidate_meta
                break
        if source is None:
            raise ValueError(f"Photo missing: {r['original']}")
        temp = target.with_suffix(target.suffix + ".restoring")
        opened = False
        try:
            with temp.open("xb") as out:
                opened = True
                reconstructed(backup, i, r, source, meta, out)
                out.flush()
                os.fsync(out.fileno())
            birthtime = r["backup"].get("birthtime")
            if (
                birthtime is not None
                and sys.platform == "darwin"
                and shutil.which("SetFile")
            ):
                value = dt.datetime.fromtimestamp(birthtime, UTC).strftime(
                    "%Y:%m:%d %H:%M:%S+00:00"
                )
                subprocess.run(
                    ["exiftool", f"-FileCreateDate={value}", str(temp)],
                    capture_output=True,
                    text=True,
                    check=True,
                )
            os.utime(temp, ns=(r["backup"]["atime_ns"], r["backup"]["mtime_ns"]))
            os.chmod(temp, r["backup"]["mode"] & 0o777)
            if path_exists(target):
                raise ValueError(f"Restore destination collision: {target}")
            temp.rename(target)
        except BaseException:
            if opened:
                temp.unlink(missing_ok=True)
            raise
        print(f"Restored {i + 1}/{len(manifest['records'])}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser(
        "plan",
        help="Calculate changes and create a byte-exact recovery backup; photos stay untouched",
    )
    p.add_argument(
        "folder",
        type=Path,
        help="Folder of RAW photos; only matching files directly in the folder are selected",
    )
    p.add_argument(
        "--reference", type=Path, help="Clock reference photo; requires --actual"
    )
    p.add_argument("--actual", help="ISO 8601 timestamp including UTC offset")
    p.add_argument(
        "--timezone",
        help="IANA timezone: required for clock correction, otherwise a fallback for missing EXIF offsets",
    )
    p.add_argument(
        "--gpx",
        type=Path,
        action="append",
        help="GPX recording; repeat for multiple files",
    )
    p.add_argument(
        "--timeline",
        type=Path,
        help="Google device Timeline JSON export with measured rawSignals.position",
    )
    p.add_argument(
        "--max-accuracy",
        type=float,
        default=DEFAULT_MAX_ACCURACY,
        help=f"Maximum reported Timeline horizontal error in meters (default {DEFAULT_MAX_ACCURACY})",
    )
    p.add_argument(
        "--calibration",
        type=Path,
        help="Reuse original reference from a previous recovery manifest; requires unchanged camera clock/settings and --timezone",
    )
    p.add_argument(
        "--gps-only",
        action="store_true",
        help="Only match GPS; preserve dates and names",
    )
    p.add_argument(
        "--rename",
        action="store_true",
        help="Rename in capture order; otherwise keep existing names",
    )
    p.add_argument(
        "--max-gap",
        type=float,
        default=DEFAULT_MAX_GAP,
        help="Maximum interpolation gap in seconds; no extrapolation",
    )
    p.add_argument(
        "--timeline-max-gap",
        type=float,
        default=DEFAULT_TIMELINE_MAX_GAP,
        help=f"Maximum Timeline interpolation gap in seconds (default {DEFAULT_TIMELINE_MAX_GAP}; use {DEFAULT_MAX_GAP} for strict matching)",
    )
    p.add_argument(
        "--gpx-gap-policy",
        choices=["auto", "strict", "stationary"],
        default=DEFAULT_GPX_GAP_POLICY,
        help="auto estimates stop-like gaps for Geo Tracker; strict disables GPX stop estimates; stationary enables them for other known movement-filtered recorders",
    )
    p.add_argument(
        "--stationary-radius",
        type=float,
        default=DEFAULT_STATIONARY_RADIUS,
        help="Maximum distance from estimated stop center to either GPX endpoint in meters; 0 disables",
    )
    p.add_argument(
        "--stationary-max-gap",
        type=float,
        default=DEFAULT_STATIONARY_MAX_GAP,
        help=f"Maximum GPX stop-estimate gap in seconds (default {DEFAULT_STATIONARY_MAX_GAP})",
    )
    p.add_argument(
        "--only-missing-gps",
        action="store_true",
        help="Only process photos without coordinates, preserving already tagged files",
    )
    p.add_argument(
        "--extensions",
        default="ARW",
        help="Comma-separated RAW extensions to select (default ARW)",
    )
    p.add_argument(
        "--prefix",
        default="DSC",
        help="Filename prefix used with --rename (default DSC)",
    )
    p.add_argument(
        "--digits",
        type=int,
        default=4,
        help="Minimum digits in renamed filenames (default 4); width expands if needed",
    )
    p.add_argument(
        "--backup",
        type=Path,
        required=True,
        help="Recovery directory for the saved plan, backups, and reports",
    )
    p.add_argument(
        "--resume",
        action="store_true",
        help="Resume an interrupted plan using its saved metadata and completed backups",
    )
    p.set_defaults(func=plan)
    for command, function, description in [
        ("apply", apply, "Apply the saved plan to the photos"),
        (
            "verify",
            verify,
            "Read the processed photos again and check the saved plan",
        ),
        (
            "restore",
            restore,
            "Restore original names, file bytes, and modification times to a separate directory",
        ),
    ]:
        p = sub.add_parser(command, help=description)
        p.add_argument(
            "--backup",
            type=Path,
            required=True,
            help="Recovery directory created by plan",
        )
        if command == "apply":
            p.add_argument(
                "--workers",
                type=int,
                choices=range(1, 9),
                default=2,
                help="Concurrent photo writers, default 2",
            )
        if command == "restore":
            p.add_argument(
                "--output",
                type=Path,
                required=True,
                help="Directory that receives the restored original photos",
            )
        p.set_defaults(func=function)
    args = parser.parse_args()
    if (
        not math.isfinite(getattr(args, "max_gap", DEFAULT_MAX_GAP))
        or getattr(args, "max_gap", DEFAULT_MAX_GAP) <= 0
    ) or getattr(args, "digits", 4) < 1:
        parser.error("max-gap and digits must be positive")
    for name, default in (
        ("timeline_max_gap", DEFAULT_TIMELINE_MAX_GAP),
        ("stationary_max_gap", DEFAULT_STATIONARY_MAX_GAP),
        ("max_accuracy", DEFAULT_MAX_ACCURACY),
        ("stationary_radius", DEFAULT_STATIONARY_RADIUS),
    ):
        value = getattr(args, name, default)
        if (
            not math.isfinite(value)
            or value < 0
            or (value == 0 and name != "stationary_radius")
        ):
            parser.error(
                f"{name.replace('_', '-')} must be finite and positive (stationary-radius may be zero)"
            )
    if not shutil.which("exiftool"):
        parser.error("Install ExifTool first: https://exiftool.org/")
    args.backup = args.backup.resolve()
    args.backup.parent.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    log_path = args.backup.parent / f"{args.backup.name}-{stamp}-{args.command}.log"
    logging.basicConfig(
        filename=log_path,
        encoding="utf-8",
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )
    logger.info(
        "Command %s; Python %s; platform %s; arguments %s",
        args.command,
        sys.version,
        platform.platform(),
        vars(args),
    )
    print(f"Operation log: {log_path}", flush=True)
    lock_path = args.backup.parent / f".{args.backup.name}.lock"
    try:
        with lock_path.open("a", encoding="utf-8") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("Another command is using this recovery directory")
            args.func(args)
        logger.info("Command completed successfully")
    except Exception as e:
        logger.exception("Command failed")
        print(f"Error: {e}. Details: {log_path}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        logger.warning("Interrupted by user; use the saved journal to resume apply")
        print(f"Interrupted. Details: {log_path}", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
