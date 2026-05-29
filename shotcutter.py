#!/usr/bin/env python3

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, TextIO


PTS_TIME_RE = re.compile(r"pts_time:(-?\d+(?:\.\d+)?)")
PROGRESS_WIDTH = 28
VIDEO_EXTENSIONS = {
    ".avi",
    ".m2ts",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp4",
    ".mpeg",
    ".mpg",
    ".mts",
    ".ts",
    ".webm",
}


@dataclass(frozen=True)
class Shot:
    index: int
    start: float
    end: float
    duration: float
    file: str


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Detect hard cuts in a movie and export one file per shot."
    )
    parser.add_argument(
        "input",
        type=Path,
        help="Input movie file or a directory containing movie files.",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        type=Path,
        default=Path("shots"),
        help="Directory to write shot clips and manifests into.",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=0.35,
        help="ffmpeg scene threshold; lower catches more cuts. Default: 0.35",
    )
    parser.add_argument(
        "--min-shot",
        type=float,
        default=0.4,
        help="Minimum shot duration in seconds. Default: 0.4",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=min(4, os.cpu_count() or 1),
        help="Number of parallel export workers. Default: min(4, CPU count)",
    )
    parser.add_argument(
        "--crf",
        type=int,
        default=20,
        help="Video quality for x264 export. Lower is higher quality. Default: 20",
    )
    parser.add_argument(
        "--preset",
        default="veryfast",
        help="x264 preset for export speed/size tradeoff. Default: veryfast",
    )
    parser.add_argument(
        "--extension",
        default="mp4",
        help="Output file extension/container. Default: mp4",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite the output directory if it already exists.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Detect cuts and write manifests without exporting video files.",
    )
    return parser.parse_args()


def require_binary(name: str) -> None:
    if shutil.which(name) is None:
        raise SystemExit(f"Missing required binary: {name}")


def run_command(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        check=check,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def format_progress_bar(completed: float, total: float) -> str:
    if total <= 0:
        ratio = 1.0
    else:
        ratio = max(0.0, min(1.0, completed / total))
    filled = int(round(ratio * PROGRESS_WIDTH))
    return "[" + "#" * filled + "-" * (PROGRESS_WIDTH - filled) + "]"


def render_progress(
    label: str,
    completed: float,
    total: float,
    *,
    unit: str,
    done: bool = False,
) -> None:
    total_value = total if total > 0 else 1.0
    ratio = max(0.0, min(1.0, completed / total_value))
    bar = format_progress_bar(completed, total)
    line = (
        f"{label}: {bar} {ratio * 100:6.1f}% "
        f"({completed:.1f}/{total_value:.1f} {unit})"
    )
    print(f"\r{line.ljust(100)}", end="\n" if done else "", file=sys.stderr, flush=True)


def collect_stream(stream: TextIO, sink: list[str]) -> None:
    for line in stream:
        sink.append(line)


def ffprobe_duration(input_path: Path) -> float:
    result = run_command(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(input_path),
        ]
    )
    try:
        duration = float(result.stdout.strip())
    except ValueError as exc:
        raise RuntimeError(
            f"Unable to parse duration from ffprobe output: {result.stdout!r}"
        ) from exc
    if duration <= 0:
        raise RuntimeError(f"Input duration must be positive, got {duration}")
    return duration


def detect_cuts(input_path: Path, threshold: float, duration: float, label: str) -> list[float]:
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "info",
        "-nostats",
        "-progress",
        "pipe:1",
        "-i",
        str(input_path),
        "-filter:v",
        f"select='gt(scene,{threshold})',showinfo",
        "-an",
        "-f",
        "null",
        "-",
    ]
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    assert process.stderr is not None

    stderr_lines: list[str] = []
    stderr_thread = threading.Thread(
        target=collect_stream,
        args=(process.stderr, stderr_lines),
        daemon=True,
    )
    stderr_thread.start()

    render_progress(f"{label}: detecting cuts", 0.0, duration, unit="s")
    for raw_line in process.stdout:
        line = raw_line.strip()
        if line.startswith("out_time_us="):
            value = line.partition("=")[2]
            try:
                completed = min(duration, int(value) / 1_000_000)
            except ValueError:
                continue
            render_progress(f"{label}: detecting cuts", completed, duration, unit="s")

    return_code = process.wait()
    stderr_thread.join()
    render_progress(f"{label}: detecting cuts", duration, duration, unit="s", done=True)

    if return_code != 0:
        raise subprocess.CalledProcessError(
            return_code,
            command,
            output="",
            stderr="".join(stderr_lines),
        )

    matches = PTS_TIME_RE.findall("".join(stderr_lines))
    cuts = [float(match) for match in matches]
    return sorted(set(cut for cut in cuts if cut > 0))


def normalize_cuts(cuts: Iterable[float], duration: float, min_shot: float) -> list[float]:
    boundaries = [0.0]
    for cut in sorted(cuts):
        if cut <= 0 or cut >= duration:
            continue
        if cut - boundaries[-1] < min_shot:
            continue
        boundaries.append(cut)

    if duration - boundaries[-1] < min_shot and len(boundaries) > 1:
        boundaries.pop()

    boundaries.append(duration)
    return boundaries


def output_prefix(input_path: Path) -> str:
    prefix = input_path.stem.strip()
    return prefix or "video"


def build_shots(boundaries: list[float], prefix: str, extension: str) -> list[Shot]:
    shot_count = max(0, len(boundaries) - 1)
    width = max(4, len(str(shot_count)))
    normalized_extension = extension.lstrip(".")
    shots: list[Shot] = []

    for index, (start, end) in enumerate(zip(boundaries, boundaries[1:]), start=1):
        duration = max(0.0, end - start)
        shots.append(
            Shot(
                index=index,
                start=round(start, 6),
                end=round(end, 6),
                duration=round(duration, 6),
                file=f"{prefix}_{index:0{width}d}.{normalized_extension}",
            )
        )

    return shots


def write_manifests(
    output_dir: Path,
    input_path: Path,
    threshold: float,
    min_shot: float,
    shots: list[Shot],
) -> None:
    manifest = {
        "input": str(input_path.resolve()),
        "threshold": threshold,
        "min_shot": min_shot,
        "shot_count": len(shots),
        "shots": [asdict(shot) for shot in shots],
    }
    (output_dir / "shots.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )

    with (output_dir / "shots.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["index", "start", "end", "duration", "file"])
        writer.writeheader()
        for shot in shots:
            writer.writerow(asdict(shot))


def export_shot(
    input_path: Path,
    output_dir: Path,
    shot: Shot,
    *,
    crf: int,
    preset: str,
) -> None:
    output_path = output_dir / shot.file
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        f"{shot.start:.6f}",
        "-i",
        str(input_path),
        "-t",
        f"{shot.duration:.6f}",
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
        "-c:v",
        "libx264",
        "-preset",
        preset,
        "-crf",
        str(crf),
        "-c:a",
        "aac",
        "-movflags",
        "+faststart",
        str(output_path),
    ]
    run_command(command)


def clear_directory(output_dir: Path) -> None:
    for path in output_dir.iterdir():
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()


def prepare_output_dir(output_dir: Path, overwrite: bool) -> None:
    if output_dir.exists():
        if not output_dir.is_dir():
            raise SystemExit(f"Output path exists and is not a directory: {output_dir}")
        if overwrite:
            clear_directory(output_dir)
        elif any(output_dir.iterdir()):
            raise SystemExit(
                f"Output directory already exists: {output_dir}. Use --overwrite to reuse it."
            )
    output_dir.mkdir(parents=True, exist_ok=True)


def print_summary(label: str, shots: list[Shot]) -> None:
    if not shots:
        print(f"{label}: no shots generated.", file=sys.stderr)
        return

    total_duration = sum(shot.duration for shot in shots)
    print(
        f"{label}: detected {len(shots)} shots covering {total_duration:.2f}s.",
        file=sys.stderr,
    )


def export_all_shots(
    input_path: Path,
    output_dir: Path,
    shots: list[Shot],
    *,
    label: str,
    workers: int,
    crf: int,
    preset: str,
) -> None:
    worker_count = max(1, workers)
    if not shots:
        return

    render_progress(f"{label}: exporting shots", 0, len(shots), unit="shots")
    with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as executor:
        futures = [
            executor.submit(
                export_shot,
                input_path,
                output_dir,
                shot,
                crf=crf,
                preset=preset,
            )
            for shot in shots
        ]
        completed = 0
        for future in concurrent.futures.as_completed(futures):
            future.result()
            completed += 1
            render_progress(
                f"{label}: exporting shots",
                completed,
                len(shots),
                unit="shots",
                done=completed == len(shots),
            )


def collect_input_files(input_path: Path) -> list[Path]:
    if input_path.is_file():
        return [input_path]
    if input_path.is_dir():
        video_files = sorted(
            path
            for path in input_path.iterdir()
            if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS
        )
        if not video_files:
            supported = ", ".join(sorted(VIDEO_EXTENSIONS))
            raise SystemExit(
                f"No supported video files found in directory: {input_path} "
                f"(supported: {supported})"
            )
        return video_files
    raise SystemExit(f"Input path does not exist: {input_path}")


def validate_output_location(
    input_files: list[Path],
    output_dir: Path,
    overwrite: bool,
) -> None:
    if not overwrite:
        return

    resolved_output = output_dir.resolve()
    for input_file in input_files:
        if input_file.resolve().is_relative_to(resolved_output):
            raise SystemExit(
                "Refusing to overwrite an output directory that contains the input file(s). "
                "Choose a different --output-dir."
            )


def output_dir_for_input(output_root: Path, input_path: Path, batch_mode: bool) -> Path:
    if not batch_mode:
        return output_root
    return output_root / input_path.name


def process_input(
    input_path: Path,
    output_root: Path,
    batch_mode: bool,
    args: argparse.Namespace,
) -> int:
    destination_dir = output_dir_for_input(output_root, input_path, batch_mode)
    if batch_mode:
        destination_dir.mkdir(parents=True, exist_ok=False)

    print(f"{input_path.name}: probing duration.", file=sys.stderr)
    duration = ffprobe_duration(input_path)
    cuts = detect_cuts(input_path, args.threshold, duration, input_path.name)
    print(f"{input_path.name}: normalizing boundaries.", file=sys.stderr)
    boundaries = normalize_cuts(cuts, duration, args.min_shot)
    shots = build_shots(boundaries, output_prefix(input_path), args.extension)

    print(f"{input_path.name}: writing manifests.", file=sys.stderr)
    write_manifests(destination_dir, input_path, args.threshold, args.min_shot, shots)
    print_summary(input_path.name, shots)

    if not args.dry_run:
        export_all_shots(
            input_path,
            destination_dir,
            shots,
            label=input_path.name,
            workers=args.workers,
            crf=args.crf,
            preset=args.preset,
        )

    return len(shots)


def validate_args(args: argparse.Namespace) -> None:
    if not 0 < args.threshold <= 1:
        raise SystemExit("--threshold must be between 0 and 1.")
    if args.min_shot <= 0:
        raise SystemExit("--min-shot must be positive.")
    if args.workers <= 0:
        raise SystemExit("--workers must be positive.")
    if args.crf < 0:
        raise SystemExit("--crf must be non-negative.")
    if not args.extension.strip():
        raise SystemExit("--extension must not be empty.")


def main() -> int:
    args = parse_args()
    validate_args(args)
    require_binary("ffmpeg")
    require_binary("ffprobe")

    input_files = collect_input_files(args.input)
    batch_mode = args.input.is_dir()
    validate_output_location(input_files, args.output_dir, args.overwrite)
    prepare_output_dir(args.output_dir, args.overwrite)

    total_shots = 0
    if batch_mode:
        render_progress("Batch files", 0, len(input_files), unit="files", done=True)

    for index, input_file in enumerate(input_files, start=1):
        total_shots += process_input(input_file, args.output_dir, batch_mode, args)
        if batch_mode:
            render_progress(
                "Batch files",
                index,
                len(input_files),
                unit="files",
                done=True,
            )

    if batch_mode:
        print(
            f"Finished {len(input_files)} input files with {total_shots} shots total.",
            file=sys.stderr,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
