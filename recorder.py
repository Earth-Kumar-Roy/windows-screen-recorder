import ctypes
import datetime
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk

import mss
import numpy as np
from PIL import Image, ImageDraw, ImageFont
import win32con
import win32gui

NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
RATE = 48000  # mono s16le
WDA_NONE = 0x00
WDA_EXCLUDEFROMCAPTURE = 0x11
LWA_COLORKEY = 0x01
HWND_TOPMOST = -1
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020


def enable_dpi_awareness():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def resolve_ffmpeg():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg") or "ffmpeg"


FFMPEG = resolve_ffmpeg()


def output_dir():
    try:
        path = os.path.dirname(os.path.abspath(__file__))
    except NameError:
        path = os.getcwd()
    os.makedirs(path, exist_ok=True)
    return path


def find_mic():
    try:
        out = subprocess.run(
            [FFMPEG, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
            errors="replace", timeout=8, creationflags=NOWIN).stdout
    except Exception:
        return None
    names = [m.group(1) for line in out.splitlines() if "(audio)" in line
             for m in [re.search(r'"([^"]+)"', line)] if m]

    def rank(n):
        n = n.lower()
        if any(k in n for k in ("headset", "hands-free", "bluetooth")):
            return 2
        return 0 if "mic" in n else 1

    return min(names, key=rank) if names else None


def mic_command(name):
    return [FFMPEG, "-v", "error", "-f", "dshow", "-audio_buffer_size", "50",
            "-i", f"audio={name}", "-ac", "1", "-ar", str(RATE),
            "-f", "s16le", "-flush_packets", "1", "pipe:1"]


def _top_hwnd(widget):
    user32 = ctypes.windll.user32
    hwnd = user32.GetAncestor(widget.winfo_id(), 2)
    return hwnd or widget.winfo_id()


def _hex_to_colorref(hex_color: str) -> int:
    hex_color = hex_color.lstrip("#")
    r = int(hex_color[0:2], 16)
    g = int(hex_color[2:4], 16)
    b = int(hex_color[4:6], 16)
    return (b << 16) | (g << 8) | r


def _set_display_affinity(widget, affinity):
    try:
        hwnd = _top_hwnd(widget)
        ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, affinity)
    except Exception:
        pass


def _apply_click_through_styles(widget, exclude_from_capture: bool = False, key_hex: str | None = None):
    try:
        hwnd = _top_hwnd(widget)
        user32 = ctypes.windll.user32

        is_64 = sys.maxsize > 2**32
        get_long = user32.GetWindowLongPtrW if is_64 else user32.GetWindowLongW
        set_long = user32.SetWindowLongPtrW if is_64 else user32.SetWindowLongW

        if is_64:
            get_long.argtypes = [ctypes.c_void_p, ctypes.c_int]
            get_long.restype = ctypes.c_ssize_t
            set_long.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
            set_long.restype = ctypes.c_ssize_t

        ex = get_long(hwnd, win32con.GWL_EXSTYLE)
        new_ex = (
            ex
            | win32con.WS_EX_TRANSPARENT
            | win32con.WS_EX_NOACTIVATE
            | win32con.WS_EX_TOPMOST
        )
        if key_hex:
            new_ex |= win32con.WS_EX_LAYERED
        set_long(hwnd, win32con.GWL_EXSTYLE, new_ex)

        if key_hex:
            user32.SetLayeredWindowAttributes(hwnd, _hex_to_colorref(key_hex), 0, LWA_COLORKEY)

        user32.SetWindowPos(
            hwnd, HWND_TOPMOST, 0, 0, 0, 0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )

        affinity = WDA_EXCLUDEFROMCAPTURE if exclude_from_capture else WDA_NONE
        user32.SetWindowDisplayAffinity(hwnd, affinity)
    except Exception:
        pass


class Clock:
    """Single timeline shared by video, audio and the on-screen timer."""

    def __init__(self):
        self.spans = []
        self.lock = threading.Lock()

    def resume(self, now=None):
        with self.lock:
            if not self.spans or self.spans[-1][1] is not None:
                self.spans.append([time.perf_counter() if now is None else now, None])

    def pause(self, now=None):
        with self.lock:
            if self.spans and self.spans[-1][1] is None:
                self.spans[-1][1] = time.perf_counter() if now is None else now

    def elapsed(self, now=None):
        now = time.perf_counter() if now is None else now
        with self.lock:
            return sum((now if e is None else e) - s for s, e in self.spans)

    def overlaps(self, t0, t1):
        parts, before = [], 0.0
        with self.lock:
            for s, e in self.spans:
                e = t1 if e is None else e
                a, b = max(s, t0), min(e, t1)
                if b > a:
                    parts.append((a - t0, before + a - s, b - a))
                before += e - s
        return parts


class AudioTrack:
    """Keeps only un-paused samples and places them on the video timeline."""

    def __init__(self, path, clock):
        self.file = open(path, "wb")
        self.clock = clock
        self.samples = 0
        self.padded = 0

    def _silence(self, n):
        self.file.write(bytes(2 * n))
        self.samples += n
        self.padded += n

    def add(self, data, arrived):
        dur = len(data) / 2 / RATE
        for offset, pos, length in self.clock.overlaps(arrived - dur, arrived):
            a = int(offset * RATE)
            chunk = data[2 * a: 2 * (a + int(round(length * RATE)))]
            drift = int(pos * RATE) - self.samples
            if drift > RATE * 0.15:
                self._silence(drift)
            elif drift < -RATE * 0.25:
                continue
            self.file.write(chunk)
            self.samples += len(chunk) // 2

    def finish(self, seconds):
        target = int(round(seconds * RATE))
        if target > self.samples:
            self._silence(target - self.samples)
        self.file.truncate(2 * target)
        self.file.close()


def burn_timer_bgra(frame_bytes, width, height, seconds):
    """Draw a compact MM:SS timer stamp into the top-left of a BGRA frame."""
    mins, secs = divmod(max(0, int(seconds)), 60)
    text = f"{mins:02d}:{secs:02d}"
    img = Image.frombuffer("RGBA", (width, height), frame_bytes, "raw", "BGRA", 0, 1).copy()
    draw = ImageDraw.Draw(img, "RGBA")
    try:
        font = ImageFont.truetype("consola.ttf", 20)
    except Exception:
        font = ImageFont.load_default()
    draw.rounded_rectangle((12, 12, 108, 44), radius=6, fill=(20, 23, 28, 190))
    draw.text((22, 18), text, fill=(241, 245, 249, 255), font=font)
    return img.tobytes("raw", "BGRA")


class Session:
    """One recording. Pause gates a continuous capture, so there is nothing to concat."""

    def __init__(self, region, folder, fps=15, audio_cmd=None, cursor=None,
                 grabber=None, burn_timer=False):
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        base = os.path.join(folder, f"rec_{stamp}")
        self.output, self.raw_v, self.raw_a = base + ".mp4", base + "_raw.mkv", base + "_raw.pcm"
        self.log_path = base + "_ffmpeg.log"
        self.region, self.fps, self.cursor = dict(region), fps, cursor
        self.grabber, self.burn_timer = grabber, burn_timer
        self.clock = Clock()
        self.stopping = threading.Event()
        self.error = None
        self.warning = None
        self.frames = self.duplicates = 0
        self.audio = self.audio_proc = self.audio_thread = None
        self.log = open(self.log_path, "w")

        w, h = region["width"], region["height"]
        self.video = subprocess.Popen(
            [FFMPEG, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgra",
             "-s", f"{w}x{h}", "-r", str(fps), "-i", "-", "-c:v", "libx264",
             "-preset", "ultrafast" if w * h > 1280 * 720 else "veryfast",
             "-crf", "20", "-pix_fmt", "yuv420p", self.raw_v],
            stdin=subprocess.PIPE, stderr=self.log, creationflags=NOWIN)

        if audio_cmd:
            ready = threading.Event()
            try:
                self.audio = AudioTrack(self.raw_a, self.clock)
                self.audio_proc = subprocess.Popen(
                    audio_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=self.log, creationflags=NOWIN)
                self.audio_thread = threading.Thread(target=self._audio_loop, args=(ready,), daemon=True)
                self.audio_thread.start()
                if not ready.wait(5):
                    self.warning = "Microphone sent no data"
            except Exception as exc:
                self.warning = f"Microphone failed: {exc}"

        self.clock.resume()
        self.video_thread = threading.Thread(target=self._video_loop, daemon=True)
        self.video_thread.start()

    def _audio_loop(self, ready):
        try:
            while True:
                data = self.audio_proc.stdout.read1(9600)
                if not data:
                    break
                now = time.perf_counter()
                if len(data) % 2:
                    data += self.audio_proc.stdout.read(1)
                ready.set()
                self.audio.add(data, now)
        except Exception as exc:
            self.warning = f"Audio error: {exc}"
        if not self.stopping.is_set():
            self.warning = self.warning or "Microphone disconnected"

    def _video_loop(self):
        sct = None
        try:
            if self.grabber is None:
                sct = mss.MSS()
            frame = None
            w, h = self.region["width"], self.region["height"]
            while True:
                stopping = self.stopping.is_set()
                elapsed_now = self.clock.elapsed()
                due = int(elapsed_now * self.fps)
                if self.frames >= due:
                    if stopping:
                        break
                    time.sleep(0.005)
                    continue
                if not stopping or frame is None:
                    if self.grabber:
                        frame = self.grabber(self.region)
                    else:
                        raw = sct.grab(self.region)
                        buf = bytearray(raw.bgra)
                        if self.cursor and self.cursor.enabled:
                            self.cursor.draw(buf, self.region)
                        frame = burn_timer_bgra(bytes(buf), w, h, elapsed_now) if self.burn_timer else bytes(buf)
                    due = max(self.frames + 1, int(self.clock.elapsed() * self.fps))
                while self.frames < due:
                    self.video.stdin.write(frame)
                    self.frames += 1
                    self.duplicates += 1
                self.duplicates -= 1
        except Exception as exc:
            self.error = f"Video capture failed: {exc}"
            self.clock.pause()
        finally:
            if sct:
                sct.close()
            try:
                self.video.stdin.close()
            except OSError:
                pass

    def stop(self):
        self.clock.pause()
        self.stopping.set()
        self.video_thread.join()
        try:
            self.video.wait(timeout=60)
        except subprocess.TimeoutExpired:
            self.video.kill()
        if self.audio_proc:
            time.sleep(0.3)
            try:
                self.audio_proc.stdin.write(b"q\n")
                self.audio_proc.stdin.flush()
            except OSError:
                pass
            self.audio_thread.join(timeout=5)
            if self.audio_proc.poll() is None:
                self.audio_proc.kill()
            self.audio_thread.join()

        cmd = [FFMPEG, "-v", "error", "-y", "-i", self.raw_v]
        has_audio = False
        if self.audio:
            has_audio = self.audio.samples > self.audio.padded
            self.audio.finish(self.frames / self.fps)
        if has_audio:
            cmd += ["-f", "s16le", "-ar", str(RATE), "-ac", "1", "-i", self.raw_a,
                    "-c:a", "aac", "-b:a", "160k"]
        cmd += ["-c:v", "copy", "-movflags", "+faststart", self.output]
        ok = self.frames > 0 and subprocess.run(cmd, stderr=self.log, creationflags=NOWIN).returncode == 0
        self.log.close()
        if not ok:
            return None
        if not self.error:
            for p in (self.raw_v, self.raw_a, self.log_path):
                if os.path.exists(p):
                    os.remove(p)
        return self.output


class Cursor:
    """Draws the pointer at its hotspot with true transparency."""

    def __init__(self):
        self.enabled = True

    def draw(self, frame, region):
        try:
            flags, handle, (cx, cy) = win32gui.GetCursorInfo()
            if not flags & win32con.CURSOR_SHOWING:
                return
            _, hot_x, hot_y, mask, color = win32gui.GetIconInfo(handle)
            for bmp in (mask, color):
                if bmp:
                    bmp.Close() if hasattr(bmp, "Close") else win32gui.DeleteObject(bmp)
            size = max(32, ctypes.windll.user32.GetSystemMetrics(13))
            black = self._render(handle, size, win32con.BLACKNESS)
            white = self._render(handle, size, win32con.WHITENESS)
            blend(frame, region["width"], region["height"], black, white,
                  cx - region["left"] - hot_x, cy - region["top"] - hot_y)
        except Exception as exc:
            print(f"[Recorder] Cursor disabled: {exc}", flush=True)
            self.enabled = False

    @staticmethod
    def _render(handle, size, fill):
        screen = win32gui.GetDC(0)
        dc = win32gui.CreateCompatibleDC(screen)
        bmp = win32gui.CreateCompatibleBitmap(screen, size, size)
        old = win32gui.SelectObject(dc, bmp)
        try:
            win32gui.PatBlt(dc, 0, 0, size, size, fill)
            win32gui.DrawIconEx(dc, 0, 0, handle, size, size, 0, None, win32con.DI_NORMAL)
            buf = ctypes.create_string_buffer(size * size * 4)
            get_bits = ctypes.windll.gdi32.GetBitmapBits
            get_bits.argtypes = [ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p]
            get_bits(int(bmp), len(buf), buf)
            return np.frombuffer(buf.raw, np.uint8).reshape(size, size, 4)
        finally:
            win32gui.SelectObject(dc, old)
            win32gui.DeleteObject(bmp)
            win32gui.DeleteDC(dc)
            win32gui.ReleaseDC(0, screen)


def blend(frame, w, h, black, white, x, y):
    size = black.shape[0]
    x0, y0, x1, y1 = max(0, x), max(0, y), min(w, x + size), min(h, y + size)
    if x1 <= x0 or y1 <= y0:
        return
    b = black[y0 - y:y1 - y, x0 - x:x1 - x, :3].astype(np.int16)
    wh = white[y0 - y:y1 - y, x0 - x:x1 - x, :3].astype(np.int16)
    alpha = np.clip(255 - (wh - b), 0, 255)
    b = np.where(wh < b, 0, b)
    view = np.frombuffer(frame, np.uint8).reshape(h, w, 4)[y0:y1, x0:x1, :3]
    view[:] = np.clip(b + view.astype(np.int32) * (255 - alpha) // 255, 0, 255)


def make_region(x1, y1, x2, y2):
    left, top = min(x1, x2), min(y1, y2)
    w, h = abs(x2 - x1), abs(y2 - y1)
    w, h = w - w % 2, h - h % 2
    if w < 64 or h < 64:
        return None
    return {"left": left, "top": top, "width": w, "height": h}


class RegionBorder:
    """Click-through yellow dashed border with a transparent background."""

    COLOR = "#facc15"
    KEY = "#010203"
    THICKNESS = 4
    DASH_ON = 8
    DASH_GAP = 6
    EXCLUDE_FROM_CAPTURE = False

    def __init__(self, parent):
        self.parent = parent
        self.strips = []
        for _ in range(4):
            win = tk.Toplevel(parent)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            try:
                win.wm_attributes("-transparentcolor", self.KEY)
            except Exception:
                pass
            win.withdraw()
            canvas = tk.Canvas(win, highlightthickness=0, bd=0, bg=self.KEY)
            canvas.pack(fill=tk.BOTH, expand=True)
            self.strips.append((win, canvas))
        self._last_region = None

    def _place_strip(self, win, canvas, x, y, w, h, horizontal):
        w = max(2, int(w))
        h = max(2, int(h))
        win.geometry(f"{w}x{h}+{int(x)}+{int(y)}")
        canvas.delete("all")
        canvas.configure(bg=self.KEY)
        step = self.DASH_ON + self.DASH_GAP
        if horizontal:
            pos = 0
            while pos < w:
                canvas.create_rectangle(
                    pos, 0, min(w, pos + self.DASH_ON), h,
                    fill=self.COLOR, outline=self.COLOR,
                )
                pos += step
        else:
            pos = 0
            while pos < h:
                canvas.create_rectangle(
                    0, pos, w, min(h, pos + self.DASH_ON),
                    fill=self.COLOR, outline=self.COLOR,
                )
                pos += step
        win.deiconify()
        win.lift()
        win.update_idletasks()
        try:
            win.wm_attributes("-transparentcolor", self.KEY)
        except Exception:
            pass
        _apply_click_through_styles(
            win,
            exclude_from_capture=self.EXCLUDE_FROM_CAPTURE,
            key_hex=self.KEY,
        )

    def show(self, region):
        self._last_region = dict(region)
        t = self.THICKNESS
        left = region["left"]
        top = region["top"]
        w = region["width"]
        h = region["height"]

        top_win, top_c = self.strips[0]
        bot_win, bot_c = self.strips[1]
        left_win, left_c = self.strips[2]
        right_win, right_c = self.strips[3]

        self._place_strip(top_win, top_c, left - t, top - t, w + t * 2, t, True)
        self._place_strip(bot_win, bot_c, left - t, top + h, w + t * 2, t, True)
        self._place_strip(left_win, left_c, left - t, top, t, h, False)
        self._place_strip(right_win, right_c, left + w, top, t, h, False)

    def hide(self):
        for win, _ in self.strips:
            try:
                win.withdraw()
            except Exception:
                pass

    def destroy(self):
        for win, _ in self.strips:
            try:
                win.destroy()
            except Exception:
                pass
        self.strips.clear()


class RegionSelector:
    """Overlay across all monitors, including ones at negative coordinates."""

    def __init__(self, parent, on_done):
        self.on_done, self.start, self.rect = on_done, None, None
        with mss.MSS() as sct:
            v = sct.monitors[0]
        self.win = win = tk.Toplevel(parent)
        win.overrideredirect(True)
        win.geometry(f"{v['width']}x{v['height']}+{v['left']}+{v['top']}")
        win.attributes("-topmost", True)
        win.attributes("-alpha", 0.25)
        self.canvas = tk.Canvas(win, bg="black", highlightthickness=0, cursor="crosshair")
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.canvas.bind("<ButtonPress-1>", self.press)
        self.canvas.bind("<B1-Motion>", self.drag)
        self.canvas.bind("<ButtonRelease-1>", self.release)
        win.bind("<Escape>", lambda e: self.done(None))
        win.focus_force()

    def press(self, e):
        self.start = (e.x_root, e.y_root, e.x, e.y)
        self.rect = self.canvas.create_rectangle(e.x, e.y, e.x, e.y, outline="#00e5ff", width=3)

    def drag(self, e):
        if self.start:
            self.canvas.coords(self.rect, self.start[2], self.start[3], e.x, e.y)

    def release(self, e):
        if self.start:
            self.done(make_region(self.start[0], self.start[1], e.x_root, e.y_root))

    def done(self, region):
        self.win.destroy()
        self.on_done(region)


class RecorderBar:
    def __init__(self, root):
        self.root = root
        self.region = self.session = None
        self.audio_on = self.paused = self.busy = False
        self.cursor = Cursor()
        self.border = RegionBorder(root)
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.configure(bg="#14171c")
        grip = tk.Label(root, text="⋮⋮", fg="#64748b", bg="#14171c", cursor="fleur", padx=6)
        grip.pack(side=tk.LEFT)
        grip.bind("<ButtonPress-1>", lambda e: setattr(self, "offset", (e.x, e.y)))
        grip.bind("<B1-Motion>", lambda e: root.geometry(
            f"+{e.x_root - self.offset[0]}+{e.y_root - self.offset[1]}"))
        self.btn_area = self.button("⛶", self.toggle_area, "#38bdf8")
        self.btn_audio = self.button("♪×", self.toggle_audio, "#94a3b8")
        self.btn_cursor = self.button("⌖", self.toggle_cursor, "#22c55e")
        self.btn_rec = self.button("●", self.start, "#ef4444")
        self.btn_pause = self.button("❚❚", self.toggle_pause, "#facc15")
        self.btn_off = self.button("■", self.stop_and_exit, "#94a3b8")
        self.btn_pause.config(state="disabled")
        self.label = tk.Label(root, text="00:00", fg="#e2e8f0", bg="#14171c",
                              font=("Consolas", 12, "bold"), padx=6)
        self.label.pack(side=tk.LEFT)
        self.dot = tk.Label(root, text="●", fg="#475569", bg="#14171c", padx=4)
        self.dot.pack(side=tk.LEFT)
        root.protocol("WM_DELETE_WINDOW", self.stop_and_exit)
        root.after(200, self.allow_capture)

    def button(self, text, command, color):
        b = tk.Button(self.root, text=text, command=command, fg=color, bg="#222730",
                      activebackground="#333b48", activeforeground=color, relief="flat",
                      width=4, font=("Segoe UI Symbol", 14, "bold"), cursor="hand2")
        b.pack(side=tk.LEFT, padx=3, pady=4)
        return b

    def allow_capture(self):
        """Ensure WDA_NONE (0x00) on the toolbar so it is never blacked out."""
        _set_display_affinity(self.root, WDA_NONE)

    def toggle_area(self):
        if self.session or self.busy:
            return
        if self.region:
            self.region = None
            self.border.hide()
            self.btn_area.config(bg="#222730")
            return
        self.busy = True
        self.root.withdraw()
        self.root.after(150, lambda: RegionSelector(self.root, self.area_done))

    def area_done(self, region):
        self.busy = False
        self.region = region
        self.btn_area.config(bg="#1e3a5f" if region else "#222730")
        self.root.deiconify()
        self.allow_capture()
        if region:
            self.border.show(region)
        else:
            self.border.hide()

    def toggle_audio(self):
        if self.session:
            return
        self.audio_on = not self.audio_on
        self.btn_audio.config(text="🎤" if self.audio_on else "♪×",
                              fg="#38bdf8" if self.audio_on else "#94a3b8")

    def toggle_cursor(self):
        self.cursor.enabled = not self.cursor.enabled
        self.btn_cursor.config(fg="#22c55e" if self.cursor.enabled else "#64748b")

    def start(self):
        if self.session or self.busy:
            return
        region = self.region
        if not region:
            with mss.MSS() as sct:
                m = sct.monitors[1]
            region = make_region(m["left"], m["top"], m["left"] + m["width"], m["top"] + m["height"])
        mic = find_mic() if self.audio_on else None
        try:
            self.session = Session(
                region, output_dir(),
                audio_cmd=mic_command(mic) if mic else None,
                cursor=self.cursor,
                burn_timer=False,
            )
        except Exception as exc:
            print(f"[Recorder] Start failed: {exc}", flush=True)
            self.dot.config(fg="#f97316")
            return
        if self.region:
            self.border.show(self.region)
        if self.audio_on and not mic:
            self.session.warning = "No microphone found; video only"
        for b in (self.btn_rec, self.btn_area, self.btn_audio):
            b.config(state="disabled")
        self.btn_pause.config(state="normal")
        self.tick()

    def tick(self):
        s = self.session
        if not s or self.busy:
            return
        m, sec = divmod(int(s.clock.elapsed()), 60)
        self.label.config(text=f"{m:02d}:{sec:02d}")
        self.dot.config(fg="#a855f7" if s.error else "#f97316" if s.warning
                        else "#facc15" if self.paused else "#ef4444")
        self.root.after(200, self.tick)

    def toggle_pause(self):
        if not self.session or self.busy or self.session.error:
            return
        self.paused = not self.paused
        self.session.clock.pause() if self.paused else self.session.clock.resume()
        self.btn_pause.config(text="▶" if self.paused else "❚❚")

    def stop_and_exit(self):
        if self.busy:
            return
        if not self.session:
            self.border.destroy()
            self.root.destroy()
            return
        self.busy = True
        self.btn_pause.config(state="disabled")
        self.btn_off.config(state="disabled")
        self.dot.config(fg="#22c55e")

        def finalize():
            s = self.session
            try:
                path = s.stop()
                print(f"[Recorder] Saved: {path}" if path else
                      f"[Recorder] Finalize failed; raw files kept: {s.raw_v}", flush=True)
                if s.warning or s.error:
                    print(f"[Recorder] Note: {s.warning or s.error}", flush=True)
                print(f"[Recorder] Frames={s.frames}, repeated={s.duplicates}", flush=True)
            except Exception as exc:
                print(f"[Recorder] Finalize error: {exc}. Raw: {s.raw_v}", flush=True)

        worker = threading.Thread(target=finalize)
        worker.start()

        def wait():
            if worker.is_alive():
                self.root.after(100, wait)
            else:
                self.border.destroy()
                self.root.destroy()

        wait()


if __name__ == "__main__":
    enable_dpi_awareness()
    app_root = tk.Tk()
    RecorderBar(app_root)
    app_root.mainloop()
