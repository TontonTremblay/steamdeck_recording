#!/usr/bin/env python3
"""Stitch Valve Game Recording DASH segments into a single MP4.

Features
--------
* Scans Steam Deck background recordings (and clips) for a specific game
* Extracts metadata (start time, duration, size) and shows it in a terminal UI
* Lets you interactively select/deselect recordings before processing
* Converts each recording's raw DASH segments into MP4 using ffmpeg
* Concatenates the chosen recordings into one long MP4

Requirements
------------
* Python 3.9+
* ffmpeg available on PATH

Usage examples
--------------
# Stitch every Cairn recording into ~/Videos/Cairn_stitched.mp4
./stitch_cairn_recordings.py --game-name "Cairn" --output ~/Videos/Cairn_stitched.mp4

# Skip the interactive picker and process everything that matches
./stitch_cairn_recordings.py --game-name "Cairn" --yes
"""

from __future__ import annotations

import argparse
import dataclasses
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple
import xml.etree.ElementTree as ET

import convert_valve_video

HOME = Path.home()
USERDATA_ROOT = HOME / ".local/share/Steam/userdata"
DEFAULT_OUTPUT = HOME / "Videos/Cairn_full_stitch.mp4"


@dataclasses.dataclass
class Recording:
    path: Path
    rec_type: str
    app_id: str
    game_name: str
    start_time: datetime
    duration_seconds: float
    chunk_count: int
    chunk_duration: float
    size_bytes: int

    def duration_str(self) -> str:
        return format_duration(self.duration_seconds)

    def end_time(self) -> datetime:
        return self.start_time + timedelta(seconds=self.duration_seconds)

    def label(self) -> str:
        friendly = self.game_name or f"App {self.app_id}"
        type_display = {
            "bg": "background",
            "fg": "clip",
            "clip": "clip",
        }.get(self.rec_type, self.rec_type)
        return f"{friendly} ({type_display})"


class FFmpegError(RuntimeError):
    pass


def debug_print(enabled: bool, message: str) -> None:
    if enabled:
        print(f"[debug] {message}")


def format_duration(seconds: float) -> str:
    seconds = int(round(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours:d}h {minutes:02d}m {secs:02d}s"
    if minutes:
        return f"{minutes:d}m {secs:02d}s"
    return f"{secs:d}s"


def ensure_ffmpeg() -> None:
    if shutil.which("ffmpeg"):
        return
    raise FFmpegError("ffmpeg is required but was not found on PATH")


def discover_recording_dirs(
    userdata_root: Path, include_clips: bool = False, debug: bool = False
) -> List[Path]:
    paths: List[Path] = []
    seen: Set[Path] = set()
    if not userdata_root.exists():
        debug_print(debug, f"Userdata root {userdata_root} does not exist")
        return paths
    debug_print(debug, f"Scanning userdata root {userdata_root}")
    for user_dir in sorted(userdata_root.iterdir()):
        if not user_dir.is_dir():
            continue
        gr_root = user_dir / "gamerecordings"
        if not gr_root.exists():
            debug_print(debug, f"- {user_dir.name}: no gamerecordings directory")
            continue
        debug_print(debug, f"- {user_dir.name}: found gamerecordings")
        video_dir = gr_root / "video"
        if video_dir.exists():
            debug_print(debug, f"  - scanning {video_dir}")
            paths.extend(_collect_dash_dirs(video_dir, seen, debug))
        else:
            debug_print(debug, "  - missing video directory")
        if include_clips:
            clips_dir = gr_root / "clips"
            if not clips_dir.exists():
                debug_print(debug, "  - missing clips directory")
            else:
                for clip_dir in sorted(clips_dir.iterdir()):
                    if not clip_dir.is_dir() or not clip_dir.name.startswith("clip_"):
                        continue
                    clip_video_dir = clip_dir / "video"
                    if not clip_video_dir.exists():
                        debug_print(debug, f"    - {clip_dir.name} missing video subfolder")
                        continue
                    debug_print(debug, f"    - scanning {clip_video_dir}")
                    paths.extend(_collect_dash_dirs(clip_video_dir, seen, debug))
    debug_print(debug, f"Discovered {len(paths)} recording folders")
    return paths


def _collect_dash_dirs(base_dir: Path, seen: Set[Path], debug: bool) -> List[Path]:
    found: List[Path] = []
    for init_file in base_dir.rglob("init-stream0.m4s"):
        rec_dir = init_file.parent
        real = rec_dir.resolve()
        if real in seen:
            continue
        if not (rec_dir / "session.mpd").exists():
            continue
        seen.add(real)
        found.append(rec_dir)
        debug_print(debug, f"    - added {rec_dir}")
    return found


def parse_folder_name(folder: Path) -> Optional[Tuple[str, str, datetime]]:
    match = re.match(r"(bg|clip|fg)_(\d+)_([0-9]{8})(?:T|_)?([0-9]{6})", folder.name)
    if not match:
        return None
    rec_type, app_id, date_part, time_part = match.groups()
    try:
        start_time = datetime.strptime(f"{date_part}{time_part}", "%Y%m%d%H%M%S")
    except ValueError:
        return None
    return rec_type, app_id, start_time


def total_folder_size(path: Path) -> int:
    total = 0
    for file in path.rglob("*.m4s"):
        total += file.stat().st_size
    return total


def parse_mpd(session_path: Path) -> Tuple[Optional[float], Optional[float], Optional[int]]:
    """Return (chunk_duration_seconds, total_duration_seconds, timeline_chunk_count)."""
    if not session_path.exists():
        return None, None, None
    try:
        tree = ET.parse(session_path)
    except ET.ParseError:
        return None, None, None
    root = tree.getroot()
    if root.tag.startswith("{"):
        ns_uri = root.tag.split("}", 1)[0][1:]
        ns = {"mpd": ns_uri}
    else:
        ns = {"mpd": ""}
    segment_template = root.find(".//mpd:Period/mpd:AdaptationSet/mpd:SegmentTemplate", ns)
    if segment_template is None:
        return None, None, None
    timescale = float(segment_template.attrib.get("timescale", "1"))
    chunk_duration = None
    total_duration = None
    timeline_chunk_count = None
    duration_attr = segment_template.attrib.get("duration")
    if duration_attr:
        chunk_duration = int(duration_attr) / timescale
    timeline = segment_template.find("mpd:SegmentTimeline", ns)
    if timeline is not None:
        total_ticks = 0
        chunk_counter = 0
        for s_el in timeline.findall("mpd:S", ns):
            dur = int(s_el.attrib.get("d", "0"))
            repeat = int(s_el.attrib.get("r", "0")) + 1
            total_ticks += dur * repeat
            chunk_counter += repeat
        if chunk_counter:
            timeline_chunk_count = chunk_counter
        if total_ticks:
            total_duration = total_ticks / timescale
            if chunk_counter:
                chunk_duration = total_duration / chunk_counter
    return chunk_duration, total_duration, timeline_chunk_count


def build_recording(folder: Path, game_names: Dict[str, str]) -> Optional[Recording]:
    parsed = parse_folder_name(folder)
    if not parsed:
        return None
    rec_type, app_id, start_time = parsed
    chunk_duration_hint, total_duration_hint, timeline_chunk_count = parse_mpd(folder / "session.mpd")
    video_chunks = sorted(folder.glob("chunk-stream0-*.m4s"))
    chunk_count = len(video_chunks)
    chunk_duration = chunk_duration_hint or 3.0
    if chunk_count:
        chunk_duration = chunk_duration_hint or chunk_duration
    if total_duration_hint is not None:
        duration_seconds = total_duration_hint
    else:
        use_count = timeline_chunk_count or chunk_count
        duration_seconds = use_count * chunk_duration
    size_bytes = total_folder_size(folder)
    game_name = game_names.get(app_id, f"App {app_id}")
    return Recording(
        path=folder,
        rec_type=rec_type,
        app_id=app_id,
        game_name=game_name,
        start_time=start_time,
        duration_seconds=duration_seconds,
        chunk_count=chunk_count,
        chunk_duration=chunk_duration,
        size_bytes=size_bytes,
    )


def load_game_names(debug: bool = False) -> Dict[str, str]:
    manifest_dirs = set()
    candidates = [HOME / ".local/share/Steam", HOME / ".steam/steam"]
    for base in candidates:
        steamapps = base / "steamapps"
        if steamapps.exists():
            manifest_dirs.add(steamapps)
            library_vdf = steamapps / "libraryfolders.vdf"
            if library_vdf.exists():
                manifest_dirs.update(extract_library_paths(library_vdf))
    names: Dict[str, str] = {}
    for steamapps in manifest_dirs:
        for manifest in steamapps.glob("appmanifest_*.acf"):
            app_id = None
            app_name = None
            text = manifest.read_text(errors="ignore")
            app_id_match = re.search(r'"appid"\s+"(\d+)"', text)
            name_match = re.search(r'"name"\s+"([^"]+)"', text)
            if app_id_match:
                app_id = app_id_match.group(1)
            if name_match:
                app_name = name_match.group(1)
            if app_id and app_name:
                names[app_id] = app_name
                debug_print(debug, f"Mapped app {app_id} -> {app_name}")
    return names


def extract_library_paths(library_vdf: Path) -> Iterable[Path]:
    text = library_vdf.read_text(errors="ignore")
    for match in re.finditer(r'"path"\s+"([^"]+)"', text):
        raw = match.group(1).replace("\\\\", "/")
        path = Path(raw)
        steamapps = path / "steamapps"
        if steamapps.exists():
            yield steamapps


def filter_recordings(recordings: Sequence[Recording], app_ids: Optional[Sequence[str]], name_query: Optional[str]) -> List[Recording]:
    if not recordings:
        return []
    results = []
    lowered = name_query.lower() if name_query else None
    app_id_set = set(app_ids) if app_ids else None
    for rec in recordings:
        if app_id_set and rec.app_id not in app_id_set:
            continue
        if lowered and lowered not in rec.game_name.lower():
            continue
        results.append(rec)
    return results


def interactive_picker(recordings: List[Recording]) -> List[Recording]:
    selected = set(range(len(recordings)))
    while True:
        print_table(recordings, selected)
        print("Commands: [Enter]=start, numbers=toggle, a=all, n=none, r=reverse, q=quit")
        cmd = input("> ").strip().lower()
        if not cmd:
            if selected:
                return [recordings[i] for i in sorted(selected)]
            print("No recordings selected. Choose at least one.")
            continue
        if cmd == "a":
            selected = set(range(len(recordings)))
        elif cmd == "n":
            selected.clear()
        elif cmd == "r":
            selected = set(range(len(recordings))) - selected
        elif cmd == "q":
            sys.exit(0)
        else:
            for token in cmd.split():
                if not token.isdigit():
                    print(f"Ignoring invalid entry '{token}'")
                    continue
                idx = int(token)
                if 0 <= idx < len(recordings):
                    if idx in selected:
                        selected.remove(idx)
                    else:
                        selected.add(idx)
                else:
                    print(f"Index {idx} is out of range")


def print_table(recordings: Sequence[Recording], selected_indices: Iterable[int]) -> None:
    selected_set = set(selected_indices)
    headers = f"{'Sel':<3} {'#':<3} {'Game':<20} {'Start':<19} {'Duration':<12} {'Size':<10} Path"
    print("\n" + headers)
    print("-" * len(headers))
    for idx, rec in enumerate(recordings):
        mark = "[x]" if idx in selected_set else "[ ]"
        line = f"{mark:<3} {idx:<3} {truncate(rec.game_name, 20):<20} {rec.start_time:%Y-%m-%d %H:%M:%S} {rec.duration_str():<12} {human_size(rec.size_bytes):<10} {rec.path}"
        print(line)
    total_selected = sum(rec.duration_seconds for i, rec in enumerate(recordings) if i in selected_set)
    print(f"\nSelected {len(selected_set)} recordings, total duration {format_duration(total_selected)}\n")


def truncate(text: str, width: int) -> str:
    return text if len(text) <= width else text[: width - 1] + "…"


def human_size(size: int) -> str:
    suffixes = ["B", "KB", "MB", "GB", "TB"]
    value = float(size)
    for suffix in suffixes:
        if value < 1024.0 or suffix == suffixes[-1]:
            return f"{value:.1f}{suffix}"
        value /= 1024.0
    return f"{value:.1f}TB"


def convert_recording(rec: Recording, temp_dir: Path) -> Path:
    """Use the provided convert_valve_video helper to build an MP4 for this folder."""
    output_path = temp_dir / f"{rec.path.name}.mp4"
    if output_path.exists():
        output_path.unlink()
    convert_valve_video.decode_video(rec.path, str(output_path))
    return output_path


def concat_final(mp4s: Sequence[Path], final_path: Path) -> None:
    final_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", delete=False) as list_file:
        for part in mp4s:
            list_file.write(f"file '{part}'\n")
        concat_path = list_file.name
    command = [
        "ffmpeg",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        concat_path,
        "-c",
        "copy",
        str(final_path),
    ]
    proc = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    os.unlink(concat_path)
    if proc.returncode != 0:
        raise FFmpegError(proc.stderr.decode(errors="ignore"))


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Convert Valve background recordings into a single MP4",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--userdata", type=Path, default=USERDATA_ROOT, help="Steam userdata root")
    parser.add_argument("--game-name", default="Cairn", help="Game name filter (case-insensitive substring)")
    parser.add_argument("--appid", action="append", help="Restrict to one or more Steam app IDs")
    parser.add_argument(
        "--include-clips",
        action="store_true",
        help="Include editor clips in addition to background recordings (auto-enabled if no backgrounds are found)",
    )
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="Final stitched MP4 path")
    parser.add_argument("--yes", action="store_true", help="Skip the interactive picker and use every match")
    parser.add_argument("--keep-temporary", action="store_true", help="Do not delete per-recording MP4s")
    parser.add_argument("--dry-run", action="store_true", help="Perform discovery/selection but skip actual ffmpeg work")
    parser.add_argument("--debug", action="store_true", help="Print extra details about discovery and parsing")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    debug_enabled = bool(args.debug)

    if args.dry_run:
        debug_print(debug_enabled, "Skipping ffmpeg availability check due to --dry-run")
    else:
        ensure_ffmpeg()

    print("Scanning for recordings...")
    effective_include_clips = bool(args.include_clips)
    recording_dirs = discover_recording_dirs(
        args.userdata.expanduser(), include_clips=effective_include_clips, debug=debug_enabled
    )
    if not recording_dirs and not effective_include_clips:
        print("No background recordings found. Checking clip folders...")
        effective_include_clips = True
        recording_dirs = discover_recording_dirs(
            args.userdata.expanduser(), include_clips=True, debug=debug_enabled
        )
    if not recording_dirs:
        print("No recordings found.")
        if not debug_enabled:
            print("Tip: run again with --debug to see searched paths.")
        sys.exit(1)

    game_names = load_game_names(debug=debug_enabled)
    recordings: List[Recording] = []
    for folder in recording_dirs:
        rec = build_recording(folder, game_names)
        if rec:
            recordings.append(rec)

    filtered = filter_recordings(recordings, args.appid, args.game_name)
    if not filtered:
        print("No recordings matched your criteria.")
        debug_print(debug_enabled, f"Game filter='{args.game_name}', appid filter={args.appid}")
        sys.exit(1)

    filtered.sort(key=lambda r: r.start_time)
    if args.yes:
        selected = filtered
    else:
        selected = interactive_picker(filtered)

    if not selected:
        print("Nothing selected. Exiting.")
        sys.exit(0)

    if args.dry_run:
        print("Dry run summary:")
        for idx, rec in enumerate(selected, 1):
            print(
                f"{idx:02d}. {rec.start_time:%Y-%m-%d %H:%M:%S} {rec.label()} "
                f"duration={rec.duration_str()} path={rec.path}"
            )
        print(
            f"Would convert {len(selected)} recordings and merge into {args.output.expanduser()}"
        )
        sys.exit(0)

    print(f"Converting {len(selected)} recordings...")
    temp_dir = Path(tempfile.mkdtemp(prefix="cairn_segments_"))
    converted: List[Path] = []
    try:
        for rec in selected:
            print(f"-> {rec.start_time:%Y-%m-%d %H:%M:%S} {rec.label()} ({rec.duration_str()})")
            converted_path = convert_recording(rec, temp_dir)
            converted.append(converted_path)
        print("Merging into final MP4...")
        concat_final(converted, args.output.expanduser())
        print(f"Done! Final video saved to {args.output.expanduser()}")
    finally:
        if args.keep_temporary:
            print(f"Temporary MP4s kept in {temp_dir}")
        else:
            shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
