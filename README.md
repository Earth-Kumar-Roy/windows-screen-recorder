
# Windows Screen Recorder

A lightweight Windows screen recorder in Python built with Tkinter, MSS, Pillow, pywin32, and FFmpeg (`recorder.py`). It supports multi-monitor region selection with a click-through yellow dotted reference border, hotspot-aware cursor rendering, pause/resume on a shared timeline with DirectShow microphone capture, and MP4 output saved in the same directory as `recorder.py`.

## Setup

Install the required dependencies:

```cmd
pip install mss numpy Pillow pywin32 imageio-ffmpeg

```

`imageio-ffmpeg` provides a bundled FFmpeg fallback if `ffmpeg` is not already in your `PATH`.

## How to Use

Run `recorder.py` on Windows:

```cmd
python recorder.py

```

### Toolbar Controls

* **Drag grip (`⋮⋮`):** Move the floating toolbar.
* **Region (`⛶`):** Drag across monitors to pick a capture area (click again to clear). A click-through yellow dotted border stays visible as a reference outline.
* **Audio (`♪×` / `🎤`):** Toggle DirectShow microphone recording before starting.
* **Cursor (`⌖`):** Toggle cursor rendering on captured frames.
* **Record (`●`):** Start recording.
* **Pause / Resume (`❚❚` / `▶`):** Gate the shared timeline without splitting into separate files to concatenate.
* **Stop (`■`):** Finalize and exit.

## Output

Recorded `.mp4` files are saved in the **same directory as `recorder.py`** (for example, `rec_YYYYMMDD_HHMMSS_ffffff.mp4`).

```
