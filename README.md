# shotcutter

Minimal batch CLI that detects hard cuts in a movie and exports each shot as a separate file.

## Pipeline

For each input video, the script does this:

1. Probe the source with `ffprobe` to get its duration.
2. Run `ffmpeg` scene detection across the full video to find hard cuts.
3. Normalize the cut list and drop boundaries that would create shots shorter than `--min-shot`.
4. Build output filenames like `originalfilename_0001.mp4`.
5. Write `shots.json` and `shots.csv`.
6. Re-encode each shot into its own output file unless `--dry-run` is set.

## Requirements

- Python 3.10+
- `ffmpeg`
- `ffprobe`

## Usage

Process one video file:

```bash
python3 shotcutter.py input.mp4 --output-dir shots
```

Process every supported video file in a folder:

```bash
python3 shotcutter.py /path/to/movies --output-dir shots --overwrite
```

Supported directory input extensions:

- `.avi`
- `.m2ts`
- `.m4v`
- `.mkv`
- `.mov`
- `.mp4`
- `.mpeg`
- `.mpg`
- `.mts`
- `.ts`
- `.webm`

Useful flags:

- `--threshold 0.35`: scene detection sensitivity. Lower catches more cuts.
- `--min-shot 0.4`: discard boundaries that would create very short shots.
- `--workers 4`: number of parallel exports.
- `--overwrite`: clear an existing output directory first.
- `--dry-run`: only detect cuts and write manifests.

## Output

For a single input file, the tool writes clips directly into the output directory using the default pattern:

- `originalfilename_0001.mp4`
- `originalfilename_0002.mp4`
- `shots.json`
- `shots.csv`

For directory input, the tool creates one subdirectory per source file:

- `shots/movie1.mp4/movie1_0001.mp4`
- `shots/movie1.mp4/shots.json`
- `shots/movie2.mov/movie2_0001.mp4`

Example:

```bash
python3 shotcutter.py movie.mp4 \
  --output-dir out/shots \
  --threshold 0.30 \
  --min-shot 0.50 \
  --workers 2
```
