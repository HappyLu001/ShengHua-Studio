"""A general Windows tool for timestamped voice-over, subtitles and annotations."""

from __future__ import annotations

import asyncio
import base64
import ctypes
import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
import winsound
from dataclasses import dataclass, replace, asdict
from pathlib import Path
from queue import Empty, Queue
from typing import Callable

import edge_tts
import imageio_ffmpeg
import tkinter as tk
from PIL import Image, ImageDraw, ImageFont, ImageTk
from tkinter import font as tkfont
from tkinter_ui import COLORS, FONT_FAMILY, DarkTooltip, ModernSlider, RoundedButton, SegmentedTabs, ShenghuaApp, ToggleSwitch
from tkinter import filedialog, messagebox, simpledialog, ttk
from tkinterdnd2 import DND_FILES, TkinterDnD


from app import (
    AIProviderConfig,
    AI_PROVIDER_DEFAULTS,
    Cue,
    FONT_NAME,
    MALE_VOICE,
    NO_CONSOLE,
    OPENAI_TTS_VOICES,
    PREVIEW_FPS,
    PREVIEW_HEIGHT,
    PREVIEW_WIDTH,
    PROJECT_SCHEMA_VERSION,
    QWEN_TTS_VOICES,
    RenderCancelled,
    TTSProviderConfig,
    TTS_PROVIDER_AUTO,
    TTS_PROVIDER_DEFAULTS,
    TTS_PROVIDER_EDGE,
    TTS_PROVIDER_OPENAI,
    TTS_PROVIDER_QWEN,
    api_chat_completion,
    build_tts_audio,
    extract_preview_audio,
    generate_visual_caption_cues,
    media_duration,
    media_has_audio,
    parse_srt,
    render,
    resource_path,
    run,
    seconds_to_time,
    strip_subtitle_streams,
    synthesize_cues,
    time_to_seconds,
    tts_cache_root,
    voice_display_name,
    write_srt,
)

def mci_send(command: str) -> bool:
    """Send an asynchronous media command without opening a console window."""
    try:
        return ctypes.windll.winmm.mciSendStringW(command, None, 0, None) == 0
    except (AttributeError, OSError):
        return False


class PreviewAudioPlayer:
    """A seekable WAV player with deterministic stop semantics.

    Windows MCI can leave a looping wave device audible after `close`.  The
    bundled PortAudio backend is controlled by this process, so pause and app
    exit can stop the output stream immediately.
    """

    def __init__(self, on_status: Callable[[str], None]) -> None:
        self.on_status = on_status
        self._lock = threading.RLock()
        self._stream: object | None = None
        self._reader: wave.Wave_read | None = None
        self._generation = 0

    def play(self, path: Path, seconds: float) -> bool:
        self.stop()
        try:
            import sounddevice as sd
            reader = wave.open(str(path), "rb")
            if reader.getcomptype() != "NONE" or reader.getsampwidth() != 2:
                raise RuntimeError("预览音频不是可播放的 PCM WAV 格式。")
            start_frame = min(reader.getnframes(), max(0, round(seconds * reader.getframerate())))
            reader.setpos(start_frame)
            channels, rate = reader.getnchannels(), reader.getframerate()
            with self._lock:
                self._generation += 1
                generation = self._generation
                self._reader = reader

            def callback(outdata: memoryview, frames: int, _time_info: object, _status: object) -> None:
                with self._lock:
                    active = self._reader if generation == self._generation else None
                    data = active.readframes(frames) if active is not None else b""
                outdata[:len(data)] = data
                if len(data) < len(outdata):
                    outdata[len(data):] = b"\0" * (len(outdata) - len(data))
                    raise sd.CallbackStop

            def finished() -> None:
                with self._lock:
                    if generation == self._generation and self._reader is reader:
                        self._reader = None
                        self._stream = None
                        reader.close()

            stream = sd.RawOutputStream(
                samplerate=rate,
                channels=channels,
                dtype="int16",
                callback=callback,
                finished_callback=finished,
            )
            with self._lock:
                if generation != self._generation:
                    stream.close()
                    reader.close()
                    return False
                self._stream = stream
            stream.start()
            return True
        except Exception as error:
            try:
                reader.close()  # type: ignore[name-defined]
            except Exception:
                pass
            self.stop()
            self.on_status(f"应用内音频输出不可用：{error}")
            return False

    def stop(self) -> None:
        with self._lock:
            self._generation += 1
            stream, reader = self._stream, self._reader
            self._stream, self._reader = None, None
        if stream is not None:
            try:
                stream.abort()  # type: ignore[union-attr]
                stream.close()  # type: ignore[union-attr]
            except Exception:
                pass
        if reader is not None:
            try:
                reader.close()
            except Exception:
                pass


class VideoPreview:
    """FFmpeg-backed visual preview with play/pause and exact seeking."""

    def __init__(
        self,
        label: tk.Label,
        on_time: Callable[[float], None],
        overlay_at: Callable[[float], tuple[str, str]],
        overlay_style: Callable[[], tuple[int, int, tuple[float, float]]],
        on_audio_status: Callable[[str], None],
    ) -> None:
        self.label, self.on_time = label, on_time
        self.overlay_at, self.overlay_style = overlay_at, overlay_style
        self.on_audio_status = on_audio_status
        self.audio_player = PreviewAudioPlayer(on_audio_status)
        self.width = PREVIEW_WIDTH
        self.ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        self.video: Path | None = None
        self.duration = 0.0
        self.current = 0.0
        self.process: subprocess.Popen[bytes] | None = None
        self.frames: Queue[tuple[bytes | None, float]] = Queue(maxsize=8)
        self.playing = False
        self.play_session = 0
        self.playback_started_at = 0.0
        self.playback_start_position = 0.0
        self.pending_frame: tuple[bytes | None, float] | None = None
        self.photo: ImageTk.PhotoImage | None = None
        self.base_image: Image.Image | None = None
        self.audio_file: Path | None = None
        self.audio_generation = 0
        self.audio_alias = f"shenghua_preview_{id(self)}"
        # Preview audio is rendered to one WAV stream before playback.  Some
        # Windows MCI drivers cannot mix several `waveaudio` aliases, which
        # made imported music silent on those machines.
        self.background_audio_file: Path | None = None
        self.background_audio_duration = 0.0
        self.background_audio_volume = 0.20
        self.background_audio_alias = f"shenghua_background_{id(self)}"
        self.voiceover_audio_file: Path | None = None
        self.voiceover_audio_alias = f"shenghua_voiceover_{id(self)}"
        self.compare_original = False
        self.voice_muted = False
        self.duck_music = False
        self.solo_voice = False
        self.source_audio_muted = False
        self.mixed_audio_file: Path | None = None
        self.mixed_audio_alias = f"shenghua_mixed_preview_{id(self)}"
        self.mix_generation = 0
        self.mix_lock = threading.RLock()

    def load(self, video: Path) -> float:
        self.stop()
        self._dispose_audio_file()
        # A generated timeline belongs to the previous video and must never be
        # played against a newly imported one.  Imported background music is a
        # project-level asset, so it remains available for the new video.
        self.mix_generation += 1
        self.clear_voiceover_audio(refresh=False)
        self._clear_mixed_audio()
        self.video = video
        self.duration = media_duration(self.ffmpeg, video)
        self.seek(0.0)
        self._prepare_audio(video)
        return self.duration

    def stop(self) -> None:
        # Invalidate frame readers before stopping FFmpeg.  A pipe read may
        # finish after `kill()`, so old frames must never revive a paused view.
        self.play_session += 1
        self.playing = False
        self._stop_all_audio()
        # Stops any waveform launched by this process as an additional safety
        # net for sound drivers that retain a completed MCI device briefly.
        winsound.PlaySound(None, 0)
        if self.process and self.process.poll() is None:
            self.process.kill()
        self.process = None
        while not self.frames.empty():
            try:
                self.frames.get_nowait()
            except Empty:
                break
        self.pending_frame = None

    def close(self) -> None:
        self.unload()

    def unload(self) -> None:
        """Release all project media and return the reusable preview to empty state."""
        self.stop()
        self._dispose_audio_file()
        self.mix_generation += 1
        self.clear_background_audio(refresh=False)
        self.clear_voiceover_audio(refresh=False)
        self._clear_mixed_audio()
        self.video = None
        self.duration = 0.0
        self.current = 0.0
        self.base_image = None
        self.photo = None
        self.label.configure(image="", text="拖入视频或点击导入")
        self.on_time(0.0)

    def _prepare_audio(self, video: Path) -> None:
        self.audio_generation += 1
        generation = self.audio_generation
        if not media_has_audio(self.ffmpeg, video):
            self.on_audio_status("当前视频没有可播放的原声音轨。")
            return
        handle, target_name = tempfile.mkstemp(prefix="shenghua_video_audio_", suffix=".wav")
        os.close(handle)
        target = Path(target_name)
        self.on_audio_status("正在准备视频原声预览…")
        threading.Thread(target=self._audio_worker, args=(video, target, generation), daemon=True).start()

    def _audio_worker(self, video: Path, target: Path, generation: int) -> None:
        ready = extract_preview_audio(self.ffmpeg, video, target)
        if generation != self.audio_generation or self.video != video:
            target.unlink(missing_ok=True)
            return
        if ready:
            self.audio_file = target
            self._request_mixed_audio()
            self.on_audio_status("视频原声已就绪：点击播放可在应用内听到声音。")
        else:
            target.unlink(missing_ok=True)
            self.on_audio_status("视频原声准备失败；仍可正常预览画面。")

    def _start_wave(
        self,
        path: Path | None,
        alias: str,
        seconds: float,
        *,
        loop: bool = False,
        duration: float = 0.0,
        volume: float | None = None,
    ) -> bool:
        if path is None or not path.is_file():
            return False
        # Do not fall back to MCI: certain Windows drivers leave an MCI loop
        # audible after pause/close.  A failed controlled stream is reported
        # instead of spawning an uncontrollable second audio path.
        return self.audio_player.play(path, seconds)

    @staticmethod
    def _stop_alias(alias: str) -> None:
        # `wait` makes stop/close deterministic on Windows waveaudio drivers;
        # without it some drivers keep a looping mix alive after a pause click.
        mci_send(f"stop {alias} wait")
        mci_send(f"close {alias} wait")

    def _start_source_audio(self, seconds: float) -> None:
        if ((self.source_audio_muted or self.solo_voice) and not self.compare_original) or self.audio_file is None:
            return
        if not self._start_wave(self.audio_file, self.audio_alias, seconds):
            self.on_audio_status("无法播放视频原声；请检查系统音频设备。")

    def _start_mixed_audio(self, seconds: float) -> None:
        if self.mixed_audio_file is None:
            return
        if not self._start_wave(self.mixed_audio_file, self.mixed_audio_alias, seconds):
            self.on_audio_status("无法播放混音预览；请检查系统音频设备。")

    def _start_background_audio(self, seconds: float) -> None:
        if self.background_audio_file is None:
            return
        if not self._start_wave(
            self.background_audio_file,
            self.background_audio_alias,
            seconds,
            loop=True,
            duration=self.background_audio_duration,
            volume=self.background_audio_volume,
        ):
            self.on_audio_status("无法播放背景音乐；请检查系统音频设备。")

    def _start_voiceover_audio(self, seconds: float) -> None:
        if self.voiceover_audio_file is None:
            return
        if not self._start_wave(self.voiceover_audio_file, self.voiceover_audio_alias, seconds):
            self.on_audio_status("无法播放配音试听；请检查系统音频设备。")

    def _stop_all_audio(self) -> None:
        self.audio_player.stop()

    def restart_audio_layers(self, seconds: float | None = None) -> None:
        """Restart all enabled preview layers from exactly the video timestamp."""
        if not self.playing:
            return
        position = self.current if seconds is None else seconds
        self._stop_all_audio()
        if self.compare_original:
            self._start_source_audio(position)
        elif self.mixed_audio_file is not None:
            self._start_mixed_audio(position)
        else:
            self._start_source_audio(position)

    def set_source_audio_muted(self, muted: bool) -> None:
        if self.source_audio_muted == muted:
            return
        self.source_audio_muted = muted
        self._request_mixed_audio()

    def set_background_audio(self, path: Path, duration: float, volume: float) -> None:
        self.clear_background_audio(refresh=False)
        self.background_audio_file = path
        self.background_audio_duration = max(0.0, duration)
        self.background_audio_volume = max(0.0, min(1.0, volume))
        self._request_mixed_audio()

    def clear_background_audio(self, *, refresh: bool = True) -> None:
        self._stop_alias(self.background_audio_alias)
        if self.background_audio_file is not None:
            self.background_audio_file.unlink(missing_ok=True)
        self.background_audio_file = None
        self.background_audio_duration = 0.0
        if refresh:
            self._request_mixed_audio()

    def set_background_volume(self, volume: float) -> None:
        normalized = max(0.0, min(1.0, volume))
        if abs(normalized - self.background_audio_volume) < 0.002:
            return
        self.background_audio_volume = normalized
        if self.background_audio_file is not None:
            self._request_mixed_audio()

    def set_voiceover_audio(self, path: Path) -> None:
        self.clear_voiceover_audio(refresh=False)
        self.voiceover_audio_file = path
        self._request_mixed_audio()

    def clear_voiceover_audio(self, *, refresh: bool = True) -> None:
        self._stop_alias(self.voiceover_audio_alias)
        if self.voiceover_audio_file is not None:
            self.voiceover_audio_file.unlink(missing_ok=True)
        self.voiceover_audio_file = None
        if refresh:
            self._request_mixed_audio()

    def _clear_mixed_audio(self) -> None:
        # The active preview is played by PortAudio, not just by MCI.  Stop it
        # before replacing the mixed WAV so an old background-music stream
        # cannot continue beneath the new (including 0%) mix.
        self.audio_player.stop()
        if self.mixed_audio_file is not None:
            self.mixed_audio_file.unlink(missing_ok=True)
        self.mixed_audio_file = None

    def _request_mixed_audio(self) -> None:
        """Render every enabled layer into one seekable preview WAV stream."""
        with self.mix_lock:
            self.mix_generation += 1
            generation = self.mix_generation
            self._clear_mixed_audio()
            if self.background_audio_file is None and self.voiceover_audio_file is None:
                self.restart_audio_layers()
                return
            sources: list[tuple[Path, float, bool]] = []
            if not self.solo_voice and not self.source_audio_muted and self.audio_file is not None and self.audio_file.is_file():
                # Match the exported mix: the original sound is a soft bed
                # beneath narration and background music, not a 100% layer
                # that masks every background-volume adjustment in preview.
                sources.append((self.audio_file, 0.18, False))
            if (
                not self.solo_voice and self.background_audio_file is not None
                and self.background_audio_file.is_file()
                and self.background_audio_volume > 0.002
            ):
                sources.append((self.background_audio_file, self.background_audio_volume, True))
            if not self.voice_muted and self.voiceover_audio_file is not None and self.voiceover_audio_file.is_file():
                sources.append((self.voiceover_audio_file, 1.0, False))
            if not sources or self.duration <= 0:
                self.restart_audio_layers()
                return

        handle, target_name = tempfile.mkstemp(prefix="shenghua_mixed_preview_", suffix=".wav")
        os.close(handle)
        target = Path(target_name)
        command = [self.ffmpeg, "-y"]
        for path, _volume, loop in sources:
            if loop:
                command.extend(["-stream_loop", "-1"])
            command.extend(["-i", str(path)])
        labels: list[str] = []
        filters: list[str] = []
        for index, (_path, volume, _loop) in enumerate(sources):
            label = f"a{index}"
            labels.append(f"[{label}]")
            filters.append(f"[{index}:a]aresample=48000,volume={volume:.3f}[{label}]")
        music = next((i for i,(path,_,loop) in enumerate(sources) if loop),None)
        voice = next((i for i,(path,_,_) in enumerate(sources) if path==self.voiceover_audio_file),None)
        if self.duck_music and music is not None and voice is not None:
            filters.append(f"{labels[voice]}asplit[narration][side]")
            filters.append(f"{labels[music]}[side]sidechaincompress=threshold=0.025:ratio=8:release=350[ducked]")
            labels[voice],labels[music]="[narration]","[ducked]"
        if len(labels) == 1:
            filters.append(f"{labels[0]}atrim=duration={self.duration:.3f}[mix]")
        else:
            filters.append(f"{''.join(labels)}amix=inputs={len(labels)}:duration=longest:normalize=0,atrim=duration={self.duration:.3f}[mix]")
        command.extend([
            "-filter_complex", ";".join(filters), "-map", "[mix]", "-t", f"{self.duration:.3f}",
            "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le", str(target),
        ])
        self.on_audio_status("正在准备背景音乐与配音的同步混音预览…")
        threading.Thread(target=self._mix_audio_worker, args=(command, target, generation), daemon=True).start()

    def _mix_audio_worker(self, command: list[str], target: Path, generation: int) -> None:
        try:
            run(command)
            if not target.is_file() or target.stat().st_size <= 4096:
                raise RuntimeError("混音预览文件为空。")
        except Exception:
            target.unlink(missing_ok=True)
            if generation == self.mix_generation:
                self.on_audio_status("背景音乐预览混音失败；将继续播放原视频声音。")
            return
        with self.mix_lock:
            if generation != self.mix_generation:
                target.unlink(missing_ok=True)
                return
            self.mixed_audio_file = target
            if self.playing:
                self.restart_audio_layers()
        self.on_audio_status("同步混音预览已就绪：背景音乐、原声和配音将跟随视频播放。")

    def _dispose_audio_file(self) -> None:
        self.audio_generation += 1
        self._stop_alias(self.audio_alias)
        if self.audio_file is not None:
            self.audio_file.unlink(missing_ok=True)
        self.audio_file = None

    def seek(self, seconds: float) -> None:
        if self.video is None:
            return
        self.stop()
        self.current = min(max(seconds, 0.0), self.duration)
        result = subprocess.run(
            [self.ffmpeg, "-ss", f"{self.current:.3f}", "-i", str(self.video), "-frames:v", "1", "-vf", f"scale={self.width}:{PREVIEW_HEIGHT}:force_original_aspect_ratio=decrease,pad={self.width}:{PREVIEW_HEIGHT}:(ow-iw)/2:(oh-ih)/2", "-f", "image2pipe", "-vcodec", "png", "-"],
            capture_output=True,
            creationflags=NO_CONSOLE,
        )
        if result.returncode == 0 and result.stdout:
            self._show_png(result.stdout)
        self.on_time(self.current)

    def toggle(self) -> bool:
        if self.playing:
            self.stop()
            return False
        if self.video is None or self.current >= self.duration:
            return False
        self.playing = True
        self.play_session += 1
        session = self.play_session
        self.playback_started_at = time.monotonic()
        self.playback_start_position = self.current
        self.pending_frame = None
        self.restart_audio_layers(self.current)
        self.process = subprocess.Popen(
            [self.ffmpeg, "-ss", f"{self.current:.3f}", "-i", str(self.video), "-an", "-vf", f"fps={PREVIEW_FPS},scale={self.width}:{PREVIEW_HEIGHT}:force_original_aspect_ratio=decrease,pad={self.width}:{PREVIEW_HEIGHT}:(ow-iw)/2:(oh-ih)/2", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=NO_CONSOLE,
        )
        threading.Thread(target=self._read_frames, args=(self.current, session), daemon=True).start()
        self.label.after(20, lambda: self._poll_frames(session))
        return True

    def _read_frames(self, start: float, session: int) -> None:
        if self.process is None or self.process.stdout is None:
            return
        frame_size, index = self.width * PREVIEW_HEIGHT * 3, 0
        while self.playing and session == self.play_session:
            data = self.process.stdout.read(frame_size)
            if len(data) != frame_size:
                break
            try:
                self.frames.put((data, start + index / PREVIEW_FPS), timeout=0.5)
            except Exception:
                break
            index += 1
        if session == self.play_session:
            try:
                self.frames.put_nowait((None, min(self.duration, start + index / PREVIEW_FPS)))
            except Exception:
                pass

    def _poll_frames(self, session: int) -> None:
        if not self.playing or session != self.play_session:
            return
        # FFmpeg writes raw frames as fast as it can.  Consume them only when
        # their timestamp is due, otherwise the visual preview races ahead of
        # the MCI audio stream and pause feels unreliable.
        target = min(
            self.duration,
            self.playback_start_position + max(0.0, time.monotonic() - self.playback_started_at),
        )
        latest: tuple[bytes | None, float] | None = None
        while True:
            item = self.pending_frame
            if item is None:
                try:
                    item = self.frames.get_nowait()
                except Empty:
                    break
            self.pending_frame = None
            data, timestamp = item
            if timestamp > target + 0.002:
                self.pending_frame = item
                break
            latest = item
            if data is None:
                break
        if latest is not None and latest[0] is not None:
            image = Image.frombytes("RGB", (self.width, PREVIEW_HEIGHT), latest[0])
            self._show_image(image)
        self.current = target
        self.on_time(self.current)
        if target >= self.duration:
            self.stop()
            self.on_time(self.current)
            return
        if self.playing and session == self.play_session:
            self.label.after(20, lambda: self._poll_frames(session))

    def _show_png(self, data: bytes) -> None:
        self._show_image(Image.open(io.BytesIO(data)).convert("RGB"))

    def _show_image(self, image: Image.Image) -> None:
        self.base_image = image.copy()
        self.refresh_overlay()

    def refresh_overlay(self) -> None:
        if self.base_image is None:
            return
        subtitle, annotation = self.overlay_at(self.current)
        style = self.overlay_style()
        frame=self._draw_overlay(self.base_image,subtitle,annotation,*style)
        width,height=self.label.winfo_width(),self.label.winfo_height()
        if width>1 and height>1:
            scale=min(width/frame.width,height/frame.height)
            frame=frame.resize((max(1,round(frame.width*scale)),max(1,round(frame.height*scale))),Image.Resampling.BILINEAR)
        self.photo = ImageTk.PhotoImage(frame)
        self.label.configure(image=self.photo, text="")

    @staticmethod
    def _draw_overlay(
        image: Image.Image,
        subtitle: str,
        annotation: str,
        subtitle_size: int = 42,
        annotation_size: int = 30,
        subtitle_position: tuple[float, float] = (0.5, 0.92),
        backdrop: bool = True,
    ) -> Image.Image:
        if not subtitle and not annotation:
            return image
        canvas = image.convert("RGBA")
        layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)
        try:
            subtitle_font = ImageFont.truetype(r"C:\Windows\Fonts\msyh.ttc", max(16, round(subtitle_size * 0.58)))
            note_font = ImageFont.truetype(r"C:\Windows\Fonts\msyh.ttc", max(13, round(annotation_size * 0.58)))
        except OSError:
            subtitle_font = note_font = ImageFont.load_default()

        def block(
            text: str,
            font: ImageFont.ImageFont,
            y: int,
            *,
            centered: bool,
            fill: tuple[int, int, int, int],
            anchor_x: float = 0.5,
        ) -> None:
            if not text:
                return
            max_width = canvas.width - 56
            lines: list[str] = []
            for paragraph in text.split("\n"):
                current = ""
                for char in paragraph:
                    candidate = current + char
                    if draw.textbbox((0, 0), candidate, font=font)[2] > max_width and current:
                        lines.append(current)
                        current = char
                    else:
                        current = candidate
                if current:
                    lines.append(current)
            heights = [draw.textbbox((0, 0), line, font=font)[3] for line in lines]
            total_height = sum(heights) + max(0, len(lines) - 1) * 6
            if centered:
                y -= total_height
            width = max(draw.textbbox((0, 0), line, font=font)[2] for line in lines)
            x = round(canvas.width * anchor_x - width / 2) if centered else 20
            x = max(12, min(canvas.width - width - 12, x))
            if backdrop or not centered:
                draw.rounded_rectangle((x - 12, y - 8, x + width + 12, y + total_height + 8), radius=8, fill=(0, 0, 0, 150))
            cursor = y
            for line, height in zip(lines, heights):
                line_width = draw.textbbox((0, 0), line, font=font)[2]
                line_x = (canvas.width - line_width) // 2 if centered else x
                draw.text((line_x, cursor), line, font=font, fill=fill, stroke_width=1, stroke_fill=(0, 0, 0, 240))
                cursor += height + 6

        block(annotation, note_font, 18, centered=False, fill=(230, 255, 255, 255))
        block(
            subtitle,
            subtitle_font,
            round(max(0.1, min(0.96, subtitle_position[1])) * canvas.height),
            centered=True,
            fill=(255, 255, 255, 255),
            anchor_x=max(0.04, min(0.96, subtitle_position[0])),
        )
        return Image.alpha_composite(canvas, layer).convert("RGB")


class StudioButton(RoundedButton):
    """Keep the supplied button drawing and support the editor's icons and state changes."""
    def __init__(self, parent, *, image=None, stacked=False, **kwargs):
        self.stacked = stacked
        self.image = image
        super().__init__(parent, **kwargs)
        self.bind("<Configure>", self._resize)
        self.configure(takefocus=True)
        self.bind("<Return>", self._activate)
        self.bind("<space>", self._activate)

    def _activate(self, event):
        self._on_click(event)
        return "break"

    def _resize(self, event):
        self.w, self.h = event.width, event.height
        self._draw()

    def _draw(self):
        super()._draw()
        label = self.find_all()[-1]
        if str(self.cget("state")) == "disabled":
            self.itemconfigure(label, fill=COLORS["text_dim"])
        if self.image and self.stacked:
            self.coords(label, self.w/2, self.h/2+12)
            self.create_image(self.w/2, self.h/2-8, image=self.image)
        elif self.image:
            span = tkfont.Font(font=self.font).measure(self.text)
            self.coords(label,self.w/2+10,self.h/2)
            self.create_image(self.w/2-(span+4)/2 if span else self.w/2,self.h/2,image=self.image)

    def configure(self, cnf=None, **kwargs):
        if not kwargs:
            return super().configure(cnf)
        if "text" in kwargs:
            self.text = kwargs.pop("text")
        if "image" in kwargs:
            self.image = kwargs.pop("image")
        result = super().configure(cnf, **kwargs) if cnf or kwargs else None
        self._draw()
        return result

    def _on_click(self, event):
        if str(self.cget("state")) != "disabled":
            super()._on_click(event)


class App(TkinterDnD.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("声画 · 视频配音工具")
        # Start large enough to show the complete player and editor.  On Windows
        # it opens maximized, while the responsive canvas still handles resizing.
        self.geometry("1600x960")
        self.minsize(1120, 700)
        self.iconbitmap(default=str(resource_path("assets/app.ico")))
        self.jobs: Queue[tuple[str, object]] = Queue()
        self.cues: list[Cue] = []
        self.selected_cue_indices: set[int] = set()
        self.active_cue_index: int | None = None
        self.visual_caption_generation = 0
        self.video_path = tk.StringVar()
        self.output_path = tk.StringVar()
        self.output_directory = tk.StringVar()
        self.output_filename = tk.StringVar()
        self.background_music_path = tk.StringVar()
        self.background_volume = tk.DoubleVar(value=0.20)
        self.background_volume_text = tk.StringVar(value="20%")
        self.project_name = tk.StringVar(value="未命名项目")
        self.project_status = tk.StringVar(value="编辑中")
        self.project_file: Path | None = None
        self.tts_provider = tk.StringVar(value=TTS_PROVIDER_AUTO)
        self.tts_api_key = tk.StringVar(value="")
        self._tts_keys_by_provider: dict[str, str] = {}
        self._active_tts_provider = TTS_PROVIDER_AUTO
        self._tts_voice_by_provider: dict[str, str] = {
            TTS_PROVIDER_EDGE: MALE_VOICE,
            TTS_PROVIDER_QWEN: "Ethan",
            TTS_PROVIDER_OPENAI: "cedar",
        }
        self.edge_voice_choices: dict[str, str] = {}
        self.voice_id = tk.StringVar(value=MALE_VOICE)
        self.voice_display = tk.StringVar(value="正在加载全部在线音色…")
        self.tts_rate = tk.StringVar(value="+10%")
        self.tts_volume = tk.StringVar(value="+0%")
        self.tts_pitch = tk.StringVar(value="+0Hz")
        self.ai_provider = tk.StringVar(value="本地离线")
        self.ai_model = tk.StringVar(value="")
        self.ai_base_url = tk.StringVar(value="")
        self.ai_api_key = tk.StringVar(value="")
        self._ai_keys_by_provider: dict[str, str] = {}
        self._active_ai_provider = "本地离线"
        self.generate_voiceover = tk.BooleanVar(value=True)
        self.voice_choices: dict[str, str] = {}
        self.burn_subtitles = tk.BooleanVar(value=True)
        # A dubbing project should not export the source speech beneath AI
        # narration. Users can explicitly turn this off when they need room
        # tone or original dialogue mixed in.
        self.mute_original_audio = tk.BooleanVar(value=True)
        self.subtitle_size = tk.IntVar(value=42)
        self.annotation_size = tk.IntVar(value=30)
        self.start_var, self.end_var = tk.StringVar(value="00:00:00.000"), tk.StringVar(value="00:00:04.000")
        self.cue_voice = tk.StringVar()
        self.spoken_var, self.role_var = tk.StringVar(), tk.StringVar(value="自然")
        self.text_var, self.note_var = tk.StringVar(), tk.StringVar()
        self.time_label = tk.StringVar(value="00:00:00.000 / 00:00:00.000")
        self.status = tk.StringVar(value="等待生成")
        self.render_percent = tk.DoubleVar(value=0)
        self.render_percent_text = tk.StringVar(value="生成进度 0%")
        self.progress_dialog: tk.Toplevel | None = None
        self.background_preview_generation = 0
        self._volume_apply_timer: str | None = None
        self.render_target: Path | None = None
        self.render_background_music: Path | None = None
        self.render_tts_providers: list[TTSProviderConfig] = []
        self.render_cancel_event = threading.Event()
        self.render_active = False
        self.close_after_render = False
        self._icon_cache: dict[tuple[str, str, int], ImageTk.PhotoImage] = {}
        self.slider_var = tk.DoubleVar(value=0)
        self.subtitle_position = (0.5, 0.92)
        self.dragging_subtitle = False
        self.user_scrubbing = False
        self.snap = tk.BooleanVar(value=True)
        self.zoom = tk.DoubleVar(value=1)
        self.natural = tk.BooleanVar(value=False)
        self.backdrop = tk.BooleanVar(value=True)
        self.duck = tk.BooleanVar(value=False)
        self.resolution = tk.StringVar(value="原始")
        self.container = tk.StringVar(value="MP4")
        self.clone_file = tts_cache_root().parent / "voices.json"
        try:
            self.clones = json.loads(self.clone_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.clones = {}
        self.history = []
        self.future = []
        self.nav_buttons = {}
        self._set_surface()
        self.media_scripts = {}
        self._layout()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after_idle(self._open_maximized)
        self.after(20000,self._autosave)
        self.after(100, self._poll_jobs)
        threading.Thread(target=self._load_online_voices, daemon=True).start()

    def _open_maximized(self) -> None:
        try:
            self.state("zoomed")
        except tk.TclError:
            # Keep the larger geometry on platforms that do not support zoomed.
            pass

    def _set_surface(self) -> None:
        """Build a dark, card-based video editing workstation surface."""
        self.configure(bg=COLORS["bg_base"])
        self._configure_theme()
        self.content = tk.Frame(self, bg=COLORS["bg_base"])
        self.content.pack(fill="both", expand=True)

    def _configure_theme(self) -> None:
        ShenghuaApp._setup_ttk_styles(self)
        style = ttk.Style(self)
        # The reference uses navy for selection. Use its neutral hover token here.
        style.map("Studio.Treeview", background=[("selected", COLORS["bg_hover"])])
        for name in ("TCheckbutton", "TRadiobutton", "TLabel"):
            style.configure(name, background=COLORS["bg_panel"], foreground=COLORS["text_sub"])
            style.map(name, background=[("active", COLORS["bg_hover"])])
        style.configure("TEntry", fieldbackground=COLORS["bg_card"], foreground=COLORS["text_main"])
        style.configure("Horizontal.TProgressbar", background=COLORS["accent"], troughcolor=COLORS["bg_card"])

    @staticmethod
    def _card(parent: tk.Widget, bg: str = COLORS["bg_panel"]) -> tk.Frame:
        return tk.Frame(parent, bg=bg, highlightbackground=COLORS["border"], highlightthickness=1, bd=0)

    def _icon(self, name: str, tone: str = "muted", size: int = 18) -> ImageTk.PhotoImage:
        """Load a cached, DPI-friendly PNG from the bundled Lucide set."""
        key = (name, tone, size)
        cached = self._icon_cache.get(key)
        if cached is not None:
            return cached
        path = resource_path(f"assets/icons/{name}-{tone}.png")
        image = Image.open(path).convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
        photo = ImageTk.PhotoImage(image)
        self._icon_cache[key] = photo
        return photo

    def _button(
        self,
        parent: tk.Widget,
        text: str,
        command: Callable[[], None],
        *,
        kind: str = "secondary",
        icon: str | None = None,
        icon_tone: str | None = None,
        font_size: int = 9,
        bold: bool = False,
        padx: int = 12,
        pady: int = 7,
    ) -> StudioButton:
        primary = kind == "primary"
        font = (FONT_NAME, font_size, "bold" if bold else "normal")
        image = self._icon(icon, icon_tone or ("primary" if primary else "muted"), 17) if icon else None
        hints = {"maximize-2": "全屏预览", "skip-forward": "跳至片尾", "skip-back": "跳至片头"}
        return StudioButton(
            parent, text=text, command=command, image=image, font=font,
            width=max(28, tkfont.Font(font=font).measure(text) + 2*padx + (21 if image else 0)),
            height=max(26, 16 + 2*pady), tooltip=hints.get(icon) or text,
            bg_color=COLORS["accent" if primary else "bg_panel" if kind=="ghost" else "bg_card"],
            hover_color=COLORS["accent_hover" if primary else "bg_hover"],
            fg_color=COLORS["rose" if kind=="danger" else "text_main"],
        )

    def _switch_control(self, parent, text, variable, row):
        holder = tk.Frame(parent, bg=parent.cget("bg"))
        holder.grid(row=row, column=0, columnspan=4, sticky="ew", padx=12, pady=(1,8))
        tk.Label(holder, text=text, bg=holder.cget("bg"), fg=COLORS["text_sub"], font=(FONT_NAME,9)).pack(side="left")
        self._bound_switch(holder, variable).pack(side="right")

    def _bound_switch(self, holder, variable):
        def change(enabled):
            variable.set(enabled)
            self._mark_project_dirty()
        switch = ToggleSwitch(holder, initial=variable.get(), command=change)
        def sync(*_):
            switch.state = bool(variable.get())
            switch._draw()
        variable.trace_add("write", sync)
        return switch

    def _nav_button(self, parent: tk.Widget, icon: str, label: str, active: bool = False) -> StudioButton:
        image = self._icon(icon, "primary" if active else "muted", 20)
        button = StudioButton(parent, text=label, image=image, stacked=True, width=54, height=50,
                              bg_color=COLORS["accent" if active else "bg_panel"],
                              command=lambda: self._navigate(label), tooltip=label)
        self.nav_buttons[label]=button
        return button

    def _navigate(self,label):
        for name, button in self.nav_buttons.items():
            button.set_colors(COLORS["accent" if name==label else "bg_panel"], COLORS["accent_hover" if name==label else "bg_hover"])
        if label == "媒体":
            self._choose_video()
        elif label == "导出":
            self._export_dialog()
        elif label == "帮助":
            messagebox.showinfo("声画","导入视频后，在 AI 引擎中配置视觉模型，点击 AI 生成内容字幕。双击片段可调整时间、台词和读法。")
        else:
            self.inspector_tabs.select({"配音":0,"字幕":1,"设置":2}[label])
            if label=="字幕":
                self.table.focus_set()

    def _scrollable_panel(self, parent: tk.Widget) -> tuple[tk.Frame, tk.Frame]:
        shell = tk.Frame(parent, bg=COLORS["bg_panel"])
        canvas = tk.Canvas(shell, bg=COLORS["bg_panel"], highlightthickness=0, bd=0)
        scrollbar = ttk.Scrollbar(shell, orient="vertical", command=canvas.yview, style="Studio.Vertical.TScrollbar")
        inner = tk.Frame(canvas, bg=COLORS["bg_panel"])
        window = canvas.create_window((0, 0), window=inner, anchor="nw")
        def sync_scrollbar(_event: object = None) -> None:
            canvas.configure(scrollregion=canvas.bbox("all"))
            if inner.winfo_reqheight() > canvas.winfo_height() + 2:
                if not scrollbar.winfo_ismapped():
                    scrollbar.pack(side="right", fill="y")
            elif scrollbar.winfo_ismapped():
                scrollbar.pack_forget()
        inner.bind("<Configure>", sync_scrollbar)
        canvas.bind("<Configure>", lambda event: (canvas.itemconfigure(window, width=event.width), sync_scrollbar()))
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        return shell, inner

    def _layout(self) -> None:
        header = tk.Frame(self.content, bg=COLORS["bg_panel"], height=64, highlightbackground=COLORS["border"], highlightthickness=1)
        header.pack(fill="x", padx=12, pady=(10, 10))
        header.pack_propagate(False)
        brand = tk.Frame(header, bg=COLORS["bg_panel"])
        brand.pack(side="left", padx=16, pady=8)
        tk.Label(brand, text="声画", font=(FONT_NAME, 18, "bold"), fg=COLORS["text_main"], bg=COLORS["bg_panel"]).pack(anchor="w")
        tk.Label(brand, text="AI 视频配音工作台", font=(FONT_NAME, 8), fg=COLORS["text_dim"], bg=COLORS["bg_panel"]).pack(anchor="w")
        for text, command, kind, icon in [("导出视频", self._export_dialog, "primary", "upload"), ("打开项目", self._open_project, "secondary", "folder-open"), ("新建项目", self._new_project, "secondary", "file-plus"), ("保存项目", self._save_project, "secondary", "save")]:
            self._button(header, text, command, kind=kind, icon=icon, bold=kind == "primary", padx=13, pady=8).pack(side="right", padx=(0, 8), pady=11)

        workspace = tk.Frame(self.content, bg=COLORS["bg_base"])
        workspace.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        # 70 / 311 / 886 / 355 visible-card widths on the 1672 px reference
        # canvas.  The 10 px grid gutters are accounted for by card padding.
        workspace.grid_columnconfigure(0, minsize=80)
        workspace.grid_columnconfigure(1, minsize=205)
        workspace.grid_columnconfigure(2, weight=1, minsize=420)
        workspace.grid_columnconfigure(3, minsize=355)
        workspace.grid_rowconfigure(0, weight=3, minsize=350)
        workspace.grid_rowconfigure(1, weight=2, minsize=165)

        nav = self._card(workspace, COLORS["bg_panel"])
        nav.grid(row=0, column=0, rowspan=2, sticky="nsew", padx=(0, 10))
        for icon, label, active in [("video", "媒体", True), ("captions", "字幕", False), ("audio-lines", "配音", False), ("upload", "导出", False)]:
            self._nav_button(nav, icon, label, active).pack(fill="x", padx=7, pady=(18 if active else 8, 3))
        nav_bottom = tk.Frame(nav, bg=COLORS["bg_panel"])
        nav_bottom.pack(side="bottom", fill="x", padx=7, pady=10)
        self._nav_button(nav_bottom, "settings-2", "设置").pack(fill="x", pady=2)
        self._nav_button(nav_bottom, "circle-question-mark", "帮助").pack(fill="x", pady=2)

        media = self._card(workspace)
        media.grid(row=0, column=1, rowspan=2, sticky="nsew", padx=(0, 12), pady=(0, 10))
        media.configure(height=552)
        media.grid_propagate(False)
        media.pack_propagate(False)
        media_header = tk.Frame(media, bg=COLORS["bg_panel"])
        media_header.pack(fill="x", padx=16, pady=(16, 14))
        tk.Label(media_header, text="媒体库", fg=COLORS["text_main"], bg=COLORS["bg_panel"], font=(FONT_NAME, 12, "bold")).pack(side="left")
        tk.Label(media_header, text="视频素材", fg=COLORS["text_dim"], bg=COLORS["bg_panel"], font=(FONT_NAME, 8)).pack(side="right")
        self._button(media, "导入视频", self._choose_video, kind="primary", icon="file-video-camera", font_size=10, bold=True, pady=7).pack(fill="x", padx=16)
        drop_icon = self._icon("cloud-upload", "accent", 28)
        self.media_drop_label = tk.Label(media, image=drop_icon, compound="top", text="拖拽视频到这里\nMP4 · MOV · MKV · AVI", justify="center", fg=COLORS["text_sub"], bg=COLORS["bg_card"], font=(FONT_NAME, 9), cursor="hand2", relief="flat", pady=22, highlightthickness=1, highlightbackground=COLORS["border"])
        self.media_drop_label.pack(fill="x", padx=14, pady=14)
        self.media_drop_label.bind("<Button-1>", lambda _event: self._choose_video())
        self.media_drop_label.drop_target_register(DND_FILES)
        self.media_drop_label.dnd_bind("<<Drop>>", self._drop_video)
        tk.Frame(media, height=1, bg=COLORS["border"]).pack(fill="x", padx=14, pady=(0, 10))
        tk.Label(media, text="素材列表", fg=COLORS["text_main"], bg=COLORS["bg_panel"], font=(FONT_NAME, 10, "bold")).pack(anchor="w", padx=16, pady=(0, 7))
        self.media_thumb_label = tk.Label(media, text="尚未导入视频", justify="left", fg=COLORS["text_sub"], bg=COLORS["bg_card"], compound="left", font=(FONT_NAME, 9), padx=10, pady=10)
        self.media_thumb_label.pack(fill="x", padx=14)
        self.media_list=tk.Listbox(media,bg=COLORS["bg_panel"],fg=COLORS["text_sub"],selectbackground=COLORS["bg_hover"],borderwidth=0,highlightthickness=0,exportselection=False)
        self.media_list.pack(fill="both",expand=True,padx=12,pady=10)
        self.media_list.bind("<Double-1>",self._activate_media)

        top = self._card(workspace)
        top.grid(row=0, column=2, sticky="nsew", padx=(0, 12), pady=(0, 10))
        top.configure(height=552)
        top.grid_propagate(False)
        top.pack_propagate(False)
        self.preview_placeholder = ImageTk.PhotoImage(Image.new("RGB", (PREVIEW_WIDTH, PREVIEW_HEIGHT), COLORS["bg_base"]))
        self.preview_label = tk.Label(top, image=self.preview_placeholder, compound="center", text="导入视频后开始编辑\n也可直接拖拽至媒体库", fg=COLORS["text_main"], bg=COLORS["bg_base"], font=(FONT_NAME, 15), justify="center", cursor="hand2")
        self.preview_label.pack(padx=12, pady=(12, 0))
        self.preview_label.bind("<ButtonPress-1>", self._preview_pointer_down)
        self.preview_label.bind("<B1-Motion>", self._preview_pointer_move)
        self.preview_label.bind("<ButtonRelease-1>", self._preview_pointer_up)
        self.preview_label.drop_target_register(DND_FILES)
        self.preview_label.dnd_bind("<<Drop>>", self._drop_video)
        self.preview = VideoPreview(
            self.preview_label,
            self._on_preview_time,
            self._active_preview_overlay,
            self._preview_style,
            lambda message: self.jobs.put(("preview_audio_status", message)),
        )
        self.mute_original_audio.trace_add("write", self._preview_source_mute_changed)
        controls = tk.Frame(top, bg=COLORS["bg_panel"])
        controls.pack(fill="x", padx=14, pady=0)
        tk.Label(controls, textvariable=self.time_label, fg=COLORS["text_main"], bg=COLORS["bg_panel"], font=(FONT_NAME, 9, "bold")).pack(side="left")
        self.aspect_button=self._button(controls,"16:9",self._toggle_aspect,kind="ghost",padx=4)
        self.aspect_button.pack(side="left")
        self.compare_button=self._button(controls,"A/B · 配音",self._compare_audio,kind="ghost",padx=4)
        self.compare_button.pack(side="left")
        self._button(controls, "", self._toggle_fullscreen, kind="ghost", icon="maximize-2", padx=8, pady=6).pack(side="right", padx=2)
        self._button(controls, "", lambda: self.preview.seek(self.preview.duration) if self.preview.video else None, kind="ghost", icon="skip-forward", padx=8, pady=6).pack(side="right", padx=2)
        self.play_button = self._button(controls, "播放", self._toggle_play, kind="primary", icon="play", bold=True, padx=11, pady=6)
        self.play_button.pack(side="right", padx=4)
        self._button(controls, "", lambda: self.preview.seek(0) if self.preview.video else None, kind="ghost", icon="skip-back", padx=8, pady=6).pack(side="right", padx=2)
        self.timeline_preview_button = self._button(controls, "试听配音", self._preview_timeline_voiceover, kind="secondary", icon="volume-2", padx=9, pady=6)
        self.timeline_preview_button.pack(side="right", padx=8)
        self.import_music_button = self._button(controls, "背景音乐", self._choose_background_music, kind="secondary", icon="music-2", padx=9, pady=6)
        self.import_music_button.pack(side="right", padx=2)
        timeline_tools = tk.Frame(top,bg=COLORS["bg_panel"])
        timeline_tools.pack(fill="x",padx=14)
        tk.Label(timeline_tools,text="吸附边界",bg=COLORS["bg_panel"],fg=COLORS["text_sub"]).pack(side="left")
        snap_switch = self._bound_switch(timeline_tools, self.snap)
        snap_switch.pack(side="left", padx=4)
        tk.Label(timeline_tools,text="时间轴缩放",fg=COLORS["text_sub"],bg=COLORS["bg_panel"]).pack(side="left",padx=8)
        def change_zoom(value):
            self.zoom.set(value)
            self._render_edit_timeline()
        zoom_slider = ModernSlider(timeline_tools,1,8,self.zoom.get(),width=100,command=change_zoom)
        zoom_slider.pack(side="left")
        self.zoom.trace_add("write",lambda *_:zoom_slider.set(self.zoom.get()))
        def scrub(milliseconds):
            self.slider_var.set(milliseconds/1000)
            self._slide(str(milliseconds/1000))
        self.timeline = ModernSlider(top,0,1000,0,command=scrub)
        self.slider_var.trace_add("write",lambda *_:self.timeline.set(self.slider_var.get()*1000))
        self.timeline.pack(fill="x", padx=14, pady=0)
        self.timeline.bind("<ButtonRelease-1>", self._scrub_end)
        self.timeline.bind("<ButtonPress-1>", self._scrub_begin, add="+")
        self.timeline_canvas = tk.Canvas(top, height=154, bg=COLORS["bg_panel"], highlightthickness=0, bd=0)
        self.timeline_canvas.pack(fill="x", padx=14, pady=0)
        self.preview_label.pack_forget()
        for widget in (self.timeline_canvas,self.timeline,timeline_tools,controls):
            widget.pack_forget()
            widget.pack(side="bottom",fill="x",padx=12)
        self.preview_label.pack(fill="both",expand=True,padx=12,pady=(8,0))
        self.preview_label.bind("<Configure>",lambda _:self.preview.refresh_overlay())
        self.timeline_canvas.bind("<Configure>", lambda _event: self._render_edit_timeline())
        self.timeline_canvas.bind("<Button-1>", self._timeline_canvas_seek)

        editor = self._card(workspace)
        editor.grid(row=1, column=2, sticky="nsew", padx=(0, 12))
        self._cue_editor(editor)

        inspector = self._card(workspace)
        inspector.grid(row=0, column=3, rowspan=2, sticky="nsew")
        inspector.configure(width=355)
        inspector.grid_propagate(False)
        inspector.grid_rowconfigure(0, weight=1)
        inspector.grid_columnconfigure(0, weight=1)
        scroll_shell, settings = self._scrollable_panel(inspector)
        scroll_shell.grid(row=0, column=0, sticky="nsew")
        self._settings_panel(settings)
        self._button(header,"恢复草稿",lambda:self._open_project(tts_cache_root().parent/"自动保存.shenghua.json"),kind="ghost").pack(side="left",padx=2)
        for title, callback in (("撤销", lambda: self._history_move(False)), ("重做", lambda: self._history_move(True))):
            self._button(header, title, callback, kind="ghost").pack(side="left", padx=2)
        tk.Label(header,textvariable=self.project_name,bg=COLORS["bg_panel"],fg=COLORS["text_sub"]).pack(side="left",padx=8)
        for key, redo in (("<Control-z>", False), ("<Control-y>", True)):
            self.bind(key, lambda event, r=redo: self._history_move(r) if event.widget.winfo_class() not in ("Entry","TEntry","Text") else None)
        self.bind("<space>", lambda e: self._toggle_play() if e.widget.winfo_class() not in ("Entry","Text","TEntry","TCombobox","Button") else None)
        tk.Label(header,textvariable=self.status,bg=COLORS["bg_panel"],fg=COLORS["text_dim"],wraplength=280).pack(side="left",padx=8)
        self._last_snapshot = self._snapshot()

    def _snapshot(self):
        return (self.video_path.get(), tuple(self.cues), tuple(sorted(getattr(self, "_notes", {}).items())))

    def _history_move(self, redo):
        source, dest = (self.future,self.history) if redo else (self.history,self.future)
        if source:
            self.active_cue_index = None
            dest.append(self._snapshot())
            self._last_snapshot = source.pop()
            _, cues, notes = self._last_snapshot
            self.cues, self._notes = list(cues), dict(notes)
            self.selected_cue_indices.clear()
            self._refresh_table()
            self._refresh_preview_overlay()
            self._mark_project_dirty()

    def _jump_preview(self, delta: float) -> None:
        if self.preview.video is None:
            return
        self.preview.seek(self.preview.current + delta)

    def _toggle_fullscreen(self) -> None:
        self.attributes("-fullscreen", not bool(self.attributes("-fullscreen")))

    def _timeline_canvas_seek(self, event: tk.Event) -> None:
        if self.preview.duration <= 0:
            return
        start, span = self._timeline_window()
        width = max(self.timeline_canvas.winfo_width()-117,1)
        if event.x < 105:
            if 40 < event.y < 95:
                if event.x < 40:
                    self.preview.voice_muted=not self.preview.voice_muted
                    self.preview._request_mixed_audio()
                else:
                    self.preview.solo_voice=not self.preview.solo_voice
                    self.preview.voice_muted=False
                    self.preview.compare_original=False
                    self.compare_button.configure(text="A/B · 配音")
                    self.preview._request_mixed_audio()
            elif event.y >105:
                self.hide_subs=not getattr(self,"hide_subs",False)
                self._refresh_preview_overlay()
            self._render_edit_timeline()
            return
        t = start + max(0,min(1,(event.x-105)/width))*span
        edges = [p for c in self.cues for p in (c.start,c.end)]
        if self.snap.get() and edges:
            closest = min(edges,key=lambda p:abs(p-t))
            if abs(closest-t)<=span*8/width:
                t=closest
        self.preview.seek(t)

    def _toggle_aspect(self):
        self.preview.stop()
        portrait = self.preview.width == PREVIEW_WIDTH
        self.preview.width = 174 if portrait else PREVIEW_WIDTH
        self.aspect_button.configure(text="9:16" if portrait else "16:9")
        if self.preview.video:
            self.preview.seek(self.preview.current)
        else:
            self.preview_placeholder=ImageTk.PhotoImage(Image.new("RGB",(self.preview.width,PREVIEW_HEIGHT),COLORS["bg_base"]))
            self.preview_label.configure(image=self.preview_placeholder)

    def _compare_audio(self):
        self.preview.compare_original = not self.preview.compare_original
        self.compare_button.configure(text="A/B · 原声" if self.preview.compare_original else "A/B · 配音")
        self.preview.restart_audio_layers()

    def _timeline_window(self):
        duration=max(self.preview.duration,1)
        span=duration/max(1,self.zoom.get())
        return min(int(self.preview.current/span)*span,duration-span),span

    def _render_edit_timeline(self) -> None:
        if not hasattr(self, "timeline_canvas"):
            return
        canvas = self.timeline_canvas
        canvas.delete("all")
        width, height = max(canvas.winfo_width(), 1), max(canvas.winfo_height(), 1)
        start, duration = self._timeline_window()
        canvas.create_rectangle(0, 0, width, height, fill=COLORS["bg_base"], outline="")
        label_width, right_pad = 95, 12
        track_left, track_right = label_width + 10, width - right_pad
        usable_width = max(track_right - track_left, 1)
        canvas.create_line(0, 32, width, 32, fill=COLORS["border"])
        major_step = max(1, math.ceil(duration / max(2, usable_width // 80)))
        minor_step = major_step / 5
        tick = 0.0
        while tick <= duration + minor_step:
            x = track_left + min(tick / duration, 1) * usable_width
            is_major = abs(tick % major_step) < 0.001
            canvas.create_line(x, 25 if is_major else 29, x, 32, fill=COLORS["text_dim"] if is_major else COLORS["border"])
            if is_major:
                minutes, seconds = divmod(int(tick + start), 60)
                canvas.create_text(x + 2, 14, text=f"{minutes:02d}:{seconds:02d}", anchor="w", fill=COLORS["text_main"], font=(FONT_NAME, 8, "bold"))
            tick += minor_step
        canvas.create_text(10, 55, text="配音轨道", anchor="w", fill=COLORS["text_sub"], font=(FONT_NAME, 9, "bold"))
        canvas.create_text(16, 79, text="静音✓" if self.preview.voice_muted else "静音", anchor="w", fill=COLORS["text_sub"], font=(FONT_NAME, 9, "bold"))
        canvas.create_text(47, 79, text="独奏✓" if self.preview.solo_voice else "独奏", anchor="w", fill=COLORS["text_sub"], font=(FONT_NAME, 9, "bold"))
        canvas.create_rectangle(track_left, 43, track_right, 93, fill=COLORS["bg_card"], outline=COLORS["accent"], width=1)
        for x in range(int(track_left), int(track_right), 3):
            local = (x - track_left) / usable_width
            peaks=getattr(self,"audio_peaks",())
            if not peaks or not self.preview.voiceover_audio_file:
                break
            idx=int((start+local*duration)/max(1,self.preview.duration)*len(peaks))
            amplitude=peaks[min(len(peaks)-1,idx)]*21
            canvas.create_line(x, 68 - amplitude, x, 68 + amplitude, fill=COLORS["accent"])
        canvas.create_text(track_left + 10, 49, text=self.voice_id.get(), anchor="w", fill=COLORS["text_main"], font=(FONT_NAME, 8, "bold"))
        canvas.create_text(10, 119, text="字幕轨道", anchor="w", fill=COLORS["text_sub"], font=(FONT_NAME, 9, "bold"))
        canvas.create_text(16, 144, text="显示" if getattr(self,"hide_subs",False) else "隐藏", anchor="w", fill=COLORS["text_sub"], font=(FONT_NAME, 9, "bold"))
        canvas.create_text(47, 144, text="", anchor="w", fill=COLORS["text_sub"], font=(FONT_NAME, 9, "bold"))
        canvas.create_line(track_left, 103, track_right, 103, fill=COLORS["border"])
        for index, cue in enumerate(self.cues):
            if cue.end < start or cue.start > start + duration:
                continue
            left = max(track_left, track_left + (cue.start-start) / duration * usable_width)
            right = max(left + 30, min(track_right, track_left + (cue.end-start) / duration * usable_width))
            selected = index in self.selected_cue_indices or index == self.active_cue_index
            canvas.create_rectangle(left, 111, right, height - 12, fill=COLORS["accent"] if selected else COLORS["indigo"], outline=COLORS["accent"] if selected else COLORS["indigo"], width=2 if selected else 1)
            text = cue.text.replace("\n", " ")[:12]
            canvas.create_text(left + 8, (111 + height - 12) // 2, text=text, anchor="w", fill=COLORS["text_main"], font=(FONT_NAME, 9, "bold"))
        playhead = track_left + (self.preview.current-start) / duration * usable_width
        canvas.create_line(playhead, 0, playhead, height, fill=COLORS["rose"], width=2)
        canvas.create_polygon(playhead - 6, 0, playhead + 6, 0, playhead, 11, fill=COLORS["rose"], outline="")

    def _refresh_media_card(self) -> None:
        self.media_list.delete(0,"end")
        for path in self.media_scripts:
            self.media_list.insert("end",Path(path).name)
        if not self.video_path.get():
            return
        path = Path(self.video_path.get())
        text = f"{path.name}\n{seconds_to_time(self.preview.duration)}"
        if self.preview.base_image is not None:
            image = self.preview.base_image.copy()
            image.thumbnail((114, 64))
            self.media_thumb = ImageTk.PhotoImage(image)
            self.media_thumb_label.configure(image=self.media_thumb, text=text, compound="left")
        else:
            self.media_thumb_label.configure(text=text)

    def _mark_project_dirty(self) -> None:
        self.project_status.set("编辑中")

    def _new_project(self) -> None:
        if self.project_status.get() == "编辑中" and (self.video_path.get() or self.cues):
            if not messagebox.askyesno("新建项目", "当前项目尚未保存，确定要新建项目吗？"):
                return
        self.visual_caption_generation += 1
        self.background_preview_generation += 1
        self.preview.unload()
        self.media_scripts.clear()
        self.cues = []
        self._notes = {}
        self.selected_cue_indices.clear()
        self.active_cue_index = None
        self.video_path.set("")
        self.background_music_path.set("")
        self.output_directory.set("")
        self.output_filename.set("")
        self.output_path.set("")
        self.voice_id.set(MALE_VOICE)
        self.tts_provider.set(TTS_PROVIDER_AUTO)
        self._on_tts_provider_changed(force=True)
        for key,default in dict(resolution="原始",container="MP4",natural=False,duck=False,snap=True,zoom=1,backdrop=True).items():
            getattr(self,key).set(default)
        self.tts_rate.set("+10%")
        self.tts_volume.set("+0%")
        self.tts_pitch.set("+0Hz")
        self.ai_provider.set("本地离线")
        self._on_ai_provider_changed(force=True)
        self.generate_voiceover.set(True)
        self.burn_subtitles.set(True)
        self.mute_original_audio.set(True)
        self.background_volume.set(0.20)
        self.background_volume_text.set("20%")
        self.subtitle_size.set(42)
        self.annotation_size.set(30)
        self.subtitle_position = (0.5, 0.92)
        self.project_file = None
        self.project_name.set("未命名项目")
        self.project_status.set("编辑中")
        self.timeline.max_val = max(1,round(1000*(0)))
        self.slider_var.set(0)
        if hasattr(self, "table"):
            self._refresh_table()
        if hasattr(self, "media_thumb_label"):
            self.media_thumb_label.configure(image="", text="尚未导入视频")
        self.status.set("已新建项目。")

    def _serialize_cues(self):
        return [{**asdict(cue),"note":getattr(self,"_notes",{}).get(i,"")} for i,cue in enumerate(self.cues)]

    def _restore_cues(self,entries):
        cues=[]
        for item in entries:
            start,end=float(item["start"]),float(item["end"])
            text=str(item["text"]).strip()
            if not math.isfinite(start) or not math.isfinite(end) or start<0 or end<=start or not text:
                raise ValueError("项目中存在无效字幕。")
            cues.append(Cue(start,end,text,str(item.get("translation","")),str(item.get("spoken","")),str(item.get("role","自然")),str(item.get("voice","")),str(item.get("voice_provider",""))))
        self.cues=cues
        self._notes={i:str(item.get("note","")) for i,item in enumerate(entries)}

    def _save_project(self, draft=False) -> None:
        value = tts_cache_root().parent / "自动保存.shenghua.json" if draft else filedialog.asksaveasfilename(
            defaultextension=".shenghua.json",
            filetypes=[("声画项目", "*.shenghua.json")],
            initialfile=self.project_file.name if self.project_file else None,
        )
        if not value:
            return
        try:
            data = {
                "schema_version": PROJECT_SCHEMA_VERSION,
                "studio": {key:getattr(self,key).get() for key in ("resolution","container","natural","duck","snap","zoom","backdrop")},
                "video": self.video_path.get(),
                "background_music": self.background_music_path.get(),
                "output_directory": self.output_directory.get(),
                "output_filename": self.output_filename.get(),
                "voice_id": self.voice_id.get(),
                "tts": {
                    "provider": self.tts_provider.get(),
                    "voice": self.voice_id.get(),
                    "rate": self.tts_rate.get(),
                    "volume": self.tts_volume.get(),
                    "pitch": self.tts_pitch.get(),
                },
                "ai": {
                    "provider": self.ai_provider.get(),
                    "model": self.ai_model.get(),
                    "base_url": self.ai_base_url.get(),
                },
                "audio": {
                    "generate_voiceover": bool(self.generate_voiceover.get()),
                    "mute_original": bool(self.mute_original_audio.get()),
                    "background_volume": float(self.background_volume.get()),
                },
                "subtitles": {
                    "burn": bool(self.burn_subtitles.get()),
                    "size": int(self.subtitle_size.get()),
                    "annotation_size": int(self.annotation_size.get()),
                    "position": [float(self.subtitle_position[0]), float(self.subtitle_position[1])],
                },
                "cues": self._serialize_cues(),
                "media": {p:(None if p==self.video_path.get() else saved) for p,saved in self.media_scripts.items()},
            }
            target = Path(value)
            if draft and data == getattr(self,"_saved_draft",None):
                return
            temporary = target.with_name(f"{target.name}.tmp")
            temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temporary, target)
        except Exception as error:
            if draft:
                self.status.set("草稿保存失败："+str(error))
                return
            messagebox.showerror("保存项目失败", str(error))
            return
        if draft:
            self._saved_draft=data
            return
        self.project_file = Path(value)
        self.project_name.set(self.project_file.stem)
        self.project_status.set("已保存")
        self.status.set("项目已安全保存。")

    def _autosave(self):
        if self.video_path.get() or self.cues:
            self._save_project(True)
        self.after(20000,self._autosave)

    def _open_project(self, value=None) -> None:
        value = value or filedialog.askopenfilename(filetypes=[("声画项目", "*.shenghua.json"), ("所有文件", "*.*")])
        if not value:
            return
        try:
            data = json.loads(Path(value).read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("项目文件根节点必须是对象。")
            schema_version = int(data.get("schema_version", 1))
            if schema_version > PROJECT_SCHEMA_VERSION:
                raise ValueError(f"项目文件版本 {schema_version} 高于当前软件支持的版本 {PROJECT_SCHEMA_VERSION}。")
            for key, default in dict(resolution="原始",container="MP4",natural=False,duck=False,snap=True,zoom=1,backdrop=True).items():
                getattr(self,key).set(data.get("studio",{}).get(key,default))
            self.background_music_path.set(data.get("background_music", ""))
            self.output_directory.set(data.get("output_directory", ""))
            self.output_filename.set(data.get("output_filename", ""))
            entries = data.get("cues", [])
            if not isinstance(entries, list):
                raise ValueError("项目字幕数据格式无效。")
            self._restore_cues(entries)
            self.media_scripts=dict(data.get("media",{}))
            if data.get("video"):
                self.media_scripts.setdefault(data["video"],None)
            self.visual_caption_generation+=1
            self.voice_id.set(str(data.get("voice_id", MALE_VOICE)))
            tts = data.get("tts", {}) if isinstance(data.get("tts", {}), dict) else {}
            tts_provider = str(tts.get("provider", TTS_PROVIDER_AUTO))
            self.tts_provider.set(tts_provider if tts_provider in TTS_PROVIDER_DEFAULTS else TTS_PROVIDER_AUTO)
            self._on_tts_provider_changed(force=True)
            saved_voice = str(tts.get("voice", data.get("voice_id", self.voice_id.get())))
            self.voice_id.set(saved_voice)
            effective_provider = TTS_PROVIDER_EDGE if self.tts_provider.get() == TTS_PROVIDER_AUTO else self.tts_provider.get()
            self._tts_voice_by_provider[effective_provider] = saved_voice
            self._on_tts_provider_changed(force=True)
            self.tts_rate.set(str(tts.get("rate", "+10%")))
            self.tts_volume.set(str(tts.get("volume", "+0%")))
            self.tts_pitch.set(str(tts.get("pitch", "+0Hz")))
            ai = data.get("ai", {}) if isinstance(data.get("ai", {}), dict) else {}
            provider = str(ai.get("provider", "本地离线"))
            self.ai_provider.set(provider if provider in AI_PROVIDER_DEFAULTS else "本地离线")
            self._on_ai_provider_changed(force=True)
            defaults = AI_PROVIDER_DEFAULTS[self.ai_provider.get()]
            self.ai_model.set(str(ai.get("model", defaults["model"])))
            self.ai_base_url.set(str(ai.get("base_url", defaults["base_url"])))
            audio = data.get("audio", {}) if isinstance(data.get("audio", {}), dict) else {}
            self.generate_voiceover.set(bool(audio.get("generate_voiceover", True)))
            self.mute_original_audio.set(bool(audio.get("mute_original", True)))
            background_volume = max(0.0, min(1.0, float(audio.get("background_volume", 0.20))))
            self.background_volume.set(background_volume)
            self.background_volume_text.set(f"{round(background_volume * 100)}%")
            subtitles = data.get("subtitles", {}) if isinstance(data.get("subtitles", {}), dict) else {}
            self.burn_subtitles.set(bool(subtitles.get("burn", True)))
            self.subtitle_size.set(int(subtitles.get("size", 42)))
            self.annotation_size.set(int(subtitles.get("annotation_size", 30)))
            position = subtitles.get("position", [0.5, 0.92])
            if isinstance(position, list) and len(position) == 2:
                self.subtitle_position = (max(0.04, min(0.96, float(position[0]))), max(0.10, min(0.96, float(position[1]))))
            self.selected_cue_indices.clear()
            self._refresh_table()
            self._render_edit_timeline()
            self.project_file = Path(value)
            self.project_name.set(self.project_file.stem)
            self.project_status.set("已保存")
            video = Path(data.get("video", ""))
            if video.is_file():
                self.preview.load(video)
                self.video_path.set(str(video))
                self.timeline.max_val = max(1,round(1000*(self.preview.duration)))
                self._refresh_media_card()
            else:
                self.preview.unload()
                self.video_path.set("")
            self.history.clear()
            self.future.clear()
            self._last_snapshot=self._snapshot()
            self._refresh_media_card()
            selected_label = next((label for label, voice in self.voice_choices.items() if voice == self.voice_id.get()), "")
            if selected_label:
                self.voice_display.set(selected_label)
            music = Path(self.background_music_path.get()) if self.background_music_path.get() else None
            if music is not None and music.is_file():
                self._prepare_background_music_preview(music)
            self.status.set("项目已打开。")
        except Exception as error:
            messagebox.showerror("打开项目失败", str(error))

    def _path_row(self, parent: tk.Widget, title: str, variable: tk.StringVar, command: Callable[[], None]) -> None:
        row = tk.Frame(parent, bg=COLORS["bg_card"])
        row.pack(fill="x", pady=3)
        tk.Label(row, text=title, fg=COLORS["text_sub"], bg=COLORS["bg_card"], width=8, anchor="w", font=(FONT_NAME, 9)).pack(side="left")
        tk.Entry(row, textvariable=variable, font=(FONT_NAME, 9), bg=COLORS["bg_card"], fg=COLORS["text_main"], insertbackground="white", relief="flat").pack(side="left", fill="x", expand=True, padx=(0, 6), ipady=4)
        self._button(row, "浏览", command, kind="secondary", icon="folder", padx=9, pady=5).pack(side="left")

    def _ai_config(self) -> AIProviderConfig:
        provider = self.ai_provider.get().strip() or "本地离线"
        self._ai_keys_by_provider[provider] = self.ai_api_key.get().strip()
        return AIProviderConfig(provider, self.ai_api_key.get().strip() or ("local" if provider=="本地视觉模型" else ""), self.ai_base_url.get().strip(), self.ai_model.get().strip())

    def _on_ai_provider_changed(self, _event: object = None, *, force: bool = False) -> None:
        previous = self._active_ai_provider
        self._ai_keys_by_provider[previous] = self.ai_api_key.get().strip()
        provider = self.ai_provider.get()
        if provider not in AI_PROVIDER_DEFAULTS:
            provider = "本地离线"
            self.ai_provider.set(provider)
        old_defaults = AI_PROVIDER_DEFAULTS.get(previous, {})
        defaults = AI_PROVIDER_DEFAULTS[provider]
        if force or not self.ai_model.get().strip() or self.ai_model.get().strip() == old_defaults.get("model", ""):
            self.ai_model.set(defaults["model"])
        if force or not self.ai_base_url.get().strip() or self.ai_base_url.get().strip() == old_defaults.get("base_url", ""):
            self.ai_base_url.set(defaults["base_url"])
        env_name = defaults.get("env", "")
        self.ai_api_key.set(self._ai_keys_by_provider.get(provider) or (os.environ.get(env_name, "") if env_name else ""))
        self._active_ai_provider = provider
        enabled = provider != "本地离线"
        state = "normal" if enabled else "disabled"
        for widget_name in ("ai_model_entry", "ai_base_url_entry", "ai_key_entry"):
            widget = getattr(self, widget_name, None)
            if widget is not None:
                widget.configure(state=state)
        if hasattr(self, "ai_test_button"):
            self.ai_test_button.configure(state="normal" if enabled else "disabled")
        self._mark_project_dirty()

    def _test_ai_connection(self) -> None:
        config = self._ai_config()
        if not config.enabled:
            self.status.set("当前未启用云端视觉模型，请先选择一个 API。")
            return
        self.ai_test_button.configure(state="disabled", text="测试中…")
        self.status.set(f"正在测试 {config.provider}…")
        threading.Thread(target=self._test_ai_connection_worker, args=(config,), daemon=True).start()

    def _test_ai_connection_worker(self, config: AIProviderConfig) -> None:
        try:
            reply = api_chat_completion(
                config,
                [
                    {"role": "system", "content": "你是接口连通性测试助手。"},
                    {"role": "user", "content": "只回复 OK"},
                ],
                timeout=30,
            )
        except Exception as error:
            self.jobs.put(("ai_connection_error", str(error)))
        else:
            self.jobs.put(("ai_connection_ok", (config.provider, reply[:80])))

    def _tts_key_for(self, provider: str) -> str:
        if self.tts_provider.get() == provider and self.tts_api_key.get().strip():
            return self.tts_api_key.get().strip()
        stored = self._tts_keys_by_provider.get(provider, "").strip()
        if stored:
            return stored
        ai_provider = "Qwen API" if provider == TTS_PROVIDER_QWEN else "OpenAI API"
        if self.ai_provider.get() == ai_provider and self.ai_api_key.get().strip():
            return self.ai_api_key.get().strip()
        stored_ai = self._ai_keys_by_provider.get(ai_provider, "").strip()
        if stored_ai:
            return stored_ai
        env_name = TTS_PROVIDER_DEFAULTS.get(provider, {}).get("env", "")
        return os.environ.get(env_name, "").strip() if env_name else ""

    def _tts_configurations(self) -> list[TTSProviderConfig]:
        selected = self.tts_provider.get()
        if selected in {TTS_PROVIDER_QWEN, TTS_PROVIDER_OPENAI}:
            self._tts_keys_by_provider[selected] = self.tts_api_key.get().strip()
        if selected == TTS_PROVIDER_AUTO:
            configs = [TTSProviderConfig(TTS_PROVIDER_EDGE, self.voice_id.get() or MALE_VOICE, model="edge-tts")]
            for provider in (TTS_PROVIDER_QWEN, TTS_PROVIDER_OPENAI):
                key = self._tts_key_for(provider)
                if not key:
                    continue
                defaults = TTS_PROVIDER_DEFAULTS[provider]
                configs.append(
                    TTSProviderConfig(
                        provider,
                        self._tts_voice_by_provider.get(provider, "Ethan" if provider == TTS_PROVIDER_QWEN else "cedar"),
                        key,
                        defaults["base_url"],
                        defaults["model"],
                    )
                )
            return configs
        defaults = TTS_PROVIDER_DEFAULTS[selected]
        return [
            TTSProviderConfig(
                selected,
                self.voice_id.get(),
                self._tts_key_for(selected),
                self.clones.get(self.voice_id.get(),{}).get("base",defaults["base_url"]),
                self.clones.get(self.voice_id.get(),{}).get("model", defaults["model"]),
            )
        ]

    def _on_tts_provider_changed(self, _event: object = None, *, force: bool = False) -> None:
        previous = self._active_tts_provider
        if previous in {TTS_PROVIDER_QWEN, TTS_PROVIDER_OPENAI}:
            self._tts_keys_by_provider[previous] = self.tts_api_key.get().strip()
        previous_voice_provider = TTS_PROVIDER_EDGE if previous == TTS_PROVIDER_AUTO else previous
        if self.voice_id.get().strip():
            self._tts_voice_by_provider[previous_voice_provider] = self.voice_id.get().strip()
        provider = self.tts_provider.get()
        if provider not in TTS_PROVIDER_DEFAULTS:
            provider = TTS_PROVIDER_AUTO
            self.tts_provider.set(provider)
        effective = TTS_PROVIDER_EDGE if provider == TTS_PROVIDER_AUTO else provider
        if effective == TTS_PROVIDER_QWEN:
            choices = {**QWEN_TTS_VOICES, **{v["name"]:k for k,v in self.clones.items()}}
            default_voice = "Ethan"
        elif effective == TTS_PROVIDER_OPENAI:
            choices = dict(OPENAI_TTS_VOICES)
            default_voice = "cedar"
        else:
            choices = dict(self.edge_voice_choices)
            default_voice = MALE_VOICE
        self.voice_choices = choices
        voice = self._tts_voice_by_provider.get(effective, default_voice)
        label = next((name for name, value in choices.items() if value == voice), "")
        if not label and choices:
            label, voice = next(iter(choices.items()))
        self.voice_id.set(voice)
        self.voice_display.set(label or ("正在加载 Edge 在线音色…" if effective == TTS_PROVIDER_EDGE else voice))
        if hasattr(self, "voice_combo"):
            self.voice_combo.configure(values=list(choices), state="readonly" if choices else "disabled")
        key_enabled = provider in {TTS_PROVIDER_QWEN, TTS_PROVIDER_OPENAI}
        if key_enabled:
            env_name = TTS_PROVIDER_DEFAULTS[provider]["env"]
            self.tts_api_key.set(self._tts_keys_by_provider.get(provider) or os.environ.get(env_name, ""))
        else:
            self.tts_api_key.set("")
        if hasattr(self, "tts_key_entry"):
            self.tts_key_entry.configure(state="normal" if key_enabled else "disabled")
        self._active_tts_provider = provider
        if not force:
            self._mark_project_dirty()

    def _clone_voice(self):
        key = self._tts_key_for(TTS_PROVIDER_QWEN)
        if not key:
            messagebox.showinfo("阿里云声音克隆","请先选择阿里云百炼 TTS 并填写 API Key。")
            return
        sample = filedialog.askopenfilename(title="选择要上传至阿里云的参考人声",filetypes=[("参考人声","*.wav *.mp3 *.m4a *.flac")])
        if not sample:
            return
        origin=urllib.parse.urlsplit(os.environ.get("DASHSCOPE_BASE_URL","") or (self.ai_base_url.get() if self.ai_provider.get()=="Qwen API" else "") or TTS_PROVIDER_DEFAULTS[TTS_PROVIDER_QWEN]["base_url"])
        if origin.scheme!="https" or not (origin.hostname or "").endswith((".aliyuncs.com",".aliyun.com")):
            messagebox.showerror("阿里云地址无效","请填写阿里云官方工作空间地址。")
            return
        base="https://"+origin.netloc
        name = simpledialog.askstring("声音克隆","为新音色命名")
        if not name or not name.strip():
            return
        def worker():
            try:
                with tempfile.TemporaryDirectory() as folder:
                    wav = Path(folder)/"sample.wav"
                    run([imageio_ffmpeg.get_ffmpeg_exe(),"-i",sample,"-t","30","-ac","1","-ar","24000",str(wav)])
                    audio = "data:audio/wav;base64,"+base64.b64encode(wav.read_bytes()).decode("ascii")
                model = "qwen-audio-3.1-tts-plus"
                payload = {"model":"voice-enrollment","input":{"action":"create_voice","target_model":model,"prefix":"shenghua","audio":audio}}
                url = base+"/api/v1/services/audio/tts/customization"
                req = urllib.request.Request(url,data=json.dumps(payload).encode(),headers={"Content-Type":"application/json","Authorization":"Bearer "+key})
                with urllib.request.urlopen(req,timeout=120) as res:
                    voice = json.load(res)["output"]["voice_id"]
                self.jobs.put(("clone_ready",(voice,name.strip(),model,base)))
            except Exception as error:
                self.jobs.put(("script_error",str(error)))
        threading.Thread(target=worker,daemon=True).start()
        self.status.set("正在向阿里云提交参考人声…")

    def _separate_music(self):
        video=self.video_path.get()
        executable=shutil.which("demucs")
        if not video or not executable:
            messagebox.showinfo("人声分离","请先导入视频并安装 Demucs 命令行工具（pip install demucs）。")
            return
        target=filedialog.asksaveasfilename(title="保存提取的伴奏",defaultextension=".wav",filetypes=[("WAV","*.wav")])
        if not target:
            return
        def worker():
            try:
                with tempfile.TemporaryDirectory() as folder:
                    wav=Path(folder)/"source.wav"
                    run([imageio_ffmpeg.get_ffmpeg_exe(),"-i",video,"-vn","-ac","2","-ar","44100",str(wav)])
                    run([executable,"--two-stems","vocals","-n","htdemucs","-o",folder,str(wav)])
                    shutil.copyfile(Path(folder)/"htdemucs"/"source"/"no_vocals.wav",target)
                self.jobs.put(("separated",(video,target)))
            except Exception as error:
                self.jobs.put(("script_error",str(error)))
        threading.Thread(target=worker,daemon=True).start()
        self.status.set("正在分离原声并提取伴奏…")

    def _voice_controls(self, parent: tk.Widget) -> None:
        box = self._card(parent, COLORS["bg_card"])
        box.pack(fill="x", padx=14, pady=(5, 0))
        tk.Label(box, text="选择音色", fg=COLORS["text_main"], bg=COLORS["bg_card"], anchor="w", font=(FONT_NAME, 10, "bold")).pack(fill="x", padx=12, pady=(12, 6))
        provider_row = tk.Frame(box, bg=COLORS["bg_card"])
        provider_row.pack(fill="x", padx=12, pady=(0, 6))
        tk.Label(provider_row, text="配音服务", fg=COLORS["text_sub"], bg=COLORS["bg_card"], width=8, anchor="w", font=(FONT_NAME, 9)).pack(side="left")
        self.tts_provider_combo = ttk.Combobox(provider_row, style="Studio.TCombobox",
            textvariable=self.tts_provider,
            values=tuple(TTS_PROVIDER_DEFAULTS),
            state="readonly",
            font=(FONT_NAME, 9),
        )
        self.tts_provider_combo.pack(side="left", fill="x", expand=True)
        self.tts_provider_combo.bind("<<ComboboxSelected>>", self._on_tts_provider_changed)
        key_row = tk.Frame(box, bg=COLORS["bg_card"])
        key_row.pack(fill="x", padx=12, pady=(0, 7))
        tk.Label(key_row, text="云端密钥", fg=COLORS["text_sub"], bg=COLORS["bg_card"], width=8, anchor="w", font=(FONT_NAME, 9)).pack(side="left")
        self.tts_key_entry = tk.Entry(
            key_row,
            textvariable=self.tts_api_key,
            show="•",
            bg=COLORS["bg_card"],
            fg=COLORS["text_main"],
            disabledbackground=COLORS["bg_panel"],
            disabledforeground=COLORS["text_dim"],
            insertbackground="white",
            relief="flat",
            font=(FONT_NAME, 9),
        )
        self.tts_key_entry.pack(side="left", fill="x", expand=True, ipady=4)
        voice_row = tk.Frame(box, bg=COLORS["bg_card"])
        voice_row.pack(fill="x", padx=12, pady=(0, 12))
        tk.Label(voice_row, image=self._icon("headphones", "accent", 18), bg=COLORS["bg_card"]).pack(side="left", padx=(9, 3), pady=8)
        self.preview_button = self._button(voice_row, "试听", self._preview_selected_voice, kind="primary", icon="play", padx=10, pady=5)
        self.preview_button.pack(side="right")
        self.voice_combo = ttk.Combobox(voice_row, style="Studio.TCombobox", textvariable=self.voice_display, state="readonly", font=(FONT_NAME, 9))
        self.voice_combo.pack(side="left", fill="x", expand=True, padx=(2, 7), pady=6)
        self.voice_combo.bind("<<ComboboxSelected>>", self._voice_selected)

        parameter_row = tk.Frame(box, bg=COLORS["bg_card"])
        parameter_row.pack(fill="x", padx=12, pady=(2, 8))
        for title, variable, unit in (("语速",self.tts_rate,"%"), ("音量",self.tts_volume,"%"), ("音调",self.tts_pitch,"Hz")):
            row = tk.Frame(parameter_row, bg=parameter_row.cget("bg"))
            row.pack(fill="x")
            tk.Label(row, text=title, bg=row.cget("bg"), fg=COLORS["text_sub"]).pack(side="left")
            tk.Label(row, textvariable=variable, width=6, bg=row.cget("bg"), fg=COLORS["text_main"]).pack(side="right")
            def change(value, var=variable, suffix=unit):
                var.set(f"{value:+d}{suffix}")
                self._mark_project_dirty()
            slider = ModernSlider(row, -50, 50, int(variable.get().removesuffix(unit)), width=100, command=change)
            slider.pack(side="left",fill="x",expand=True)
            variable.trace_add("write",lambda *_, w=slider, v=variable, u=unit: w.set(int(v.get().removesuffix(u))))
        tk.Label(
            box,
            text="自动模式在 Edge 失败时使用已有的阿里云或 OpenAI 密钥回退。",
            fg=COLORS["text_dim"],
            bg=COLORS["bg_card"],
            justify="left",
            wraplength=290,
            font=(FONT_NAME, 8),
        ).pack(fill="x", padx=12, pady=(0, 11))
        self._on_tts_provider_changed(force=True)


    def _settings_panel(self, parent: tk.Widget, footer: tk.Widget | None = None) -> None:
        title = tk.Frame(parent, bg=COLORS["bg_panel"])
        title.pack(fill="x", padx=14, pady=(16, 4))
        tk.Label(title, text="属性检查器", bg=COLORS["bg_panel"], fg=COLORS["text_main"], font=(FONT_NAME, 13, "bold")).pack(side="left")
        tk.Label(title, image=self._icon("info", "muted", 15), bg=COLORS["bg_panel"]).pack(side="left", padx=6)

        body = tk.Frame(parent, bg=COLORS["bg_panel"])
        panels = [tk.Frame(body, bg=COLORS["bg_panel"]) for _ in range(3)]
        def show_panel(index):
            for panel in panels:
                panel.pack_forget()
            panels[index].pack(fill="x")
        self.inspector_tabs = SegmentedTabs(parent, list(enumerate(("配音音色","字幕样式","AI 引擎"))), show_panel)
        self.inspector_tabs.pack(fill="x", padx=10, pady=5)
        body.pack(fill="x")
        voice_tab, style_tab, engine_tab = panels
        self.inspector_tabs.select(0)
        ai_box = self._card(engine_tab, COLORS["bg_card"])
        ai_box.pack(fill="x", padx=14, pady=(5, 8))
        tk.Label(ai_box, text="视频内容理解", fg=COLORS["text_main"], bg=COLORS["bg_card"], anchor="w", font=(FONT_NAME, 10, "bold")).grid(row=0, column=0, columnspan=3, sticky="ew", padx=12, pady=(11, 7))
        tk.Label(ai_box, text="服务", fg=COLORS["text_sub"], bg=COLORS["bg_card"], font=(FONT_NAME, 9)).grid(row=1, column=0, sticky="w", padx=(12, 6), pady=3)
        self.ai_provider_combo = ttk.Combobox(ai_box, style="Studio.TCombobox", textvariable=self.ai_provider, values=tuple(AI_PROVIDER_DEFAULTS), state="readonly", width=18)
        self.ai_provider_combo.grid(row=1, column=1, columnspan=2, sticky="ew", padx=(0, 12), pady=3)
        self.ai_provider_combo.bind("<<ComboboxSelected>>", self._on_ai_provider_changed)
        tk.Label(ai_box, text="模型", fg=COLORS["text_sub"], bg=COLORS["bg_card"], font=(FONT_NAME, 9)).grid(row=2, column=0, sticky="w", padx=(12, 6), pady=3)
        self.ai_model_entry = tk.Entry(ai_box, textvariable=self.ai_model, bg=COLORS["bg_card"], fg=COLORS["text_main"], disabledbackground=COLORS["bg_panel"], disabledforeground=COLORS["text_dim"], insertbackground="white", relief="flat", font=(FONT_NAME, 9))
        self.ai_model_entry.grid(row=2, column=1, columnspan=2, sticky="ew", padx=(0, 12), pady=3, ipady=4)
        tk.Label(ai_box, text="地址", fg=COLORS["text_sub"], bg=COLORS["bg_card"], font=(FONT_NAME, 9)).grid(row=3, column=0, sticky="w", padx=(12, 6), pady=3)
        self.ai_base_url_entry = tk.Entry(ai_box, textvariable=self.ai_base_url, bg=COLORS["bg_card"], fg=COLORS["text_main"], disabledbackground=COLORS["bg_panel"], disabledforeground=COLORS["text_dim"], insertbackground="white", relief="flat", font=(FONT_NAME, 8))
        self.ai_base_url_entry.grid(row=3, column=1, columnspan=2, sticky="ew", padx=(0, 12), pady=3, ipady=4)
        tk.Label(ai_box, text="密钥", fg=COLORS["text_sub"], bg=COLORS["bg_card"], font=(FONT_NAME, 9)).grid(row=4, column=0, sticky="w", padx=(12, 6), pady=3)
        self.ai_key_entry = tk.Entry(ai_box, textvariable=self.ai_api_key, show="•", bg=COLORS["bg_card"], fg=COLORS["text_main"], disabledbackground=COLORS["bg_panel"], disabledforeground=COLORS["text_dim"], insertbackground="white", relief="flat", font=(FONT_NAME, 9))
        self.ai_key_entry.grid(row=4, column=1, sticky="ew", pady=3, ipady=4)
        self.ai_test_button = self._button(ai_box, "测试", self._test_ai_connection, kind="secondary", padx=8, pady=4)
        self.ai_test_button.grid(row=4, column=2, sticky="e", padx=(6, 12), pady=3)
        tk.Label(ai_box, text="本地抽取压缩关键帧，由视觉模型生成内容字幕；不依赖原视频声音。", fg=COLORS["text_dim"], bg=COLORS["bg_card"], justify="left", wraplength=290, font=(FONT_NAME, 8)).grid(row=5, column=0, columnspan=3, sticky="w", padx=12, pady=(5, 10))
        ai_box.grid_columnconfigure(1, weight=1)
        self._on_ai_provider_changed(force=True)
        self._voice_controls(voice_tab)
        self._button(voice_tab,"克隆专属音色",self._clone_voice,kind="secondary").pack(fill="x",padx=14,pady=3)
        self._button(voice_tab,"分离原声，提取伴奏",self._separate_music,kind="secondary").pack(fill="x",padx=14,pady=3)
        self._button(voice_tab,"重置语速、音量和音调",lambda:[v.set(x) for v,x in ((self.tts_rate,"+0%"),(self.tts_volume,"+0%"),(self.tts_pitch,"+0Hz"))],kind="ghost").pack(fill="x",padx=14)
        self._button(voice_tab,"合成并试听全片配音",self._preview_timeline_voiceover,kind="primary").pack(fill="x",padx=14,pady=6)
        style_box = self._card(style_tab, COLORS["bg_card"])
        style_box.pack(fill="x", padx=14, pady=(13, 0))
        self.style_box = style_box
        tk.Label(style_box, text="字幕与配音", fg=COLORS["text_main"], bg=COLORS["bg_card"], font=(FONT_NAME, 10, "bold")).grid(row=0, column=0, columnspan=4, sticky="w", padx=12, pady=(11, 8))
        tk.Label(style_box, text="对齐方式", fg=COLORS["text_sub"], bg=COLORS["bg_card"], font=(FONT_NAME, 9)).grid(row=1, column=0, sticky="w", padx=12, pady=(0, 7))
        alignment = SegmentedTabs(style_box, [(False,"字幕时长"), (True,"自然语速")], self.natural.set)
        alignment.grid(row=1,column=1,columnspan=3,sticky="ew",pady=(0,7))
        alignment.select(self.natural.get(), trigger=False)
        self.natural.trace_add("write",lambda *_:alignment.select(self.natural.get(), trigger=False))
        tk.Label(style_box, text="字幕字号", fg=COLORS["text_sub"], bg=COLORS["bg_card"], font=(FONT_NAME, 9)).grid(row=2, column=0, sticky="w", padx=12, pady=(0, 9))
        subtitle_sizes = ttk.Combobox(style_box, style="Studio.TCombobox", textvariable=self.subtitle_size, values=(28, 34, 42, 50, 58, 66), state="readonly", width=5)
        subtitle_sizes.grid(row=2, column=1, padx=(5, 10), sticky="w", pady=(0, 9))
        tk.Label(style_box, text="注释字号", fg=COLORS["text_sub"], bg=COLORS["bg_card"], font=(FONT_NAME, 9)).grid(row=2, column=2, sticky="w", pady=(0, 9))
        annotation_sizes = ttk.Combobox(style_box, style="Studio.TCombobox", textvariable=self.annotation_size, values=(18, 24, 30, 36, 42, 48), state="readonly", width=5)
        annotation_sizes.grid(row=2, column=3, padx=(5, 6), sticky="w", pady=(0, 9))
        def style_changed(_event: object) -> None:
            self._mark_project_dirty()
            self._preview_style_changed()
        subtitle_sizes.bind("<<ComboboxSelected>>", style_changed)
        annotation_sizes.bind("<<ComboboxSelected>>", style_changed)
        self._switch_control(style_box,"字幕背景",self.backdrop,8)
        self.backdrop.trace_add("write",lambda *_:self._preview_style_changed())
        self._switch_control(style_box, "背景音乐智能闪避", self.duck, 7)
        def refresh_duck(*_):
            self.preview.duck_music=self.duck.get()
            self.preview._request_mixed_audio()
        self.duck.trace_add("write",refresh_duck)
        self._switch_control(style_box, "烧录字幕", self.burn_subtitles, 3)
        self._switch_control(style_box, "生成 AI 配音", self.generate_voiceover, 4)
        self._switch_control(style_box, "配音时移除原视频声音", self.mute_original_audio, 5)
        style_box.grid_rowconfigure(6, minsize=10)
        output_parent = footer or parent
        advanced_box = self._card(output_parent, COLORS["bg_card"])
        advanced_box.pack(fill="x", padx=14, pady=(13, 0))
        tk.Label(advanced_box, text="高级设置", fg=COLORS["text_main"], bg=COLORS["bg_card"], font=(FONT_NAME, 10, "bold")).pack(anchor="w", padx=12, pady=(11, 6))
        music_status = tk.Frame(advanced_box, bg=COLORS["bg_card"])
        music_status.pack(fill="x", padx=12, pady=(0, 3))
        tk.Label(music_status, text="背景音乐", fg=COLORS["text_sub"], bg=COLORS["bg_card"], width=8, anchor="w", font=(FONT_NAME, 9)).pack(side="left")
        self._button(music_status, "选择", self._choose_background_music, kind="secondary", icon="music-2", padx=9, pady=5).pack(side="right")
        tk.Label(music_status, textvariable=self.background_music_path, fg=COLORS["text_dim"], bg=COLORS["bg_card"], anchor="w", font=(FONT_NAME, 8)).pack(side="left", fill="x", expand=True)
        volume_row = tk.Frame(advanced_box, bg=COLORS["bg_card"])
        volume_row.pack(fill="x", padx=12, pady=(4, 12))
        tk.Label(volume_row, text="音量", fg=COLORS["text_sub"], bg=COLORS["bg_card"], width=8, anchor="w", font=(FONT_NAME, 9)).pack(side="left")
        def change_volume(percent):
            self.background_volume.set(percent/100)
            self._set_background_volume(str(percent/100))
        self.background_volume_scale = ModernSlider(volume_row, 0, 100, self.background_volume.get()*100, width=100, command=change_volume)
        self.background_volume.trace_add("write",lambda *_: self.background_volume_scale.set(self.background_volume.get()*100))
        self.background_volume_scale.pack(side="left", fill="x", expand=True, padx=(2, 8))
        self.background_volume_scale.bind("<ButtonRelease-1>", self._commit_background_volume_now)
        tk.Label(volume_row, textvariable=self.background_volume_text, fg=COLORS["text_main"], bg=COLORS["bg_card"], width=4, anchor="e", font=(FONT_NAME, 9)).pack(side="right")

        output_box = self._card(output_parent, COLORS["bg_card"])
        output_box.pack(fill="x", padx=14, pady=(10, 14))
        self.output_box = output_box
        tk.Label(output_box, text="输出设置", fg=COLORS["text_main"], bg=COLORS["bg_card"], font=(FONT_NAME, 10, "bold")).pack(anchor="w", padx=12, pady=(10, 4))
        format_row = tk.Frame(output_box, bg=COLORS["bg_card"])
        format_row.pack(fill="x", padx=12, pady=(0, 4))
        tk.Label(format_row, text="输出格式", fg=COLORS["text_sub"], bg=COLORS["bg_card"], font=(FONT_NAME, 9)).pack(side="left")
        ttk.Combobox(format_row, style="Studio.TCombobox",textvariable=self.container,values=("MP4","MOV"),state="readonly",width=5).pack(side="left", padx=(7, 10))
        ttk.Combobox(format_row, style="Studio.TCombobox",textvariable=self.resolution,values=("原始","720p","1080p","2160p"),state="readonly",width=7).pack(side="left")
        self._path_row(output_box, "输出目录", self.output_directory, self._choose_output_directory)
        filename_row = tk.Frame(output_box, bg=COLORS["bg_card"])
        filename_row.pack(fill="x", pady=3)
        tk.Label(filename_row, text="文件名", fg=COLORS["text_sub"], bg=COLORS["bg_card"], width=8, anchor="w", font=(FONT_NAME, 9)).pack(side="left")
        tk.Entry(filename_row, textvariable=self.output_filename, font=(FONT_NAME, 9), bg=COLORS["bg_card"], fg=COLORS["text_main"], insertbackground="white", relief="flat").pack(side="left", fill="x", expand=True, ipady=4)
        tk.Label(filename_row, textvariable=self.container, fg=COLORS["text_sub"], bg=COLORS["bg_card"], font=(FONT_NAME, 9)).pack(side="left", padx=(6, 0))
        self.render_button = self._button(output_box, "生成并导出视频", self._start_render, kind="primary", icon="sparkles", font_size=11, bold=True, pady=11)
        self.render_button.pack(fill="x", padx=12, pady=(9, 12))

    def _transform_script(self, translate):
        config = self._ai_config()
        if not self.cues or not config.enabled:
            messagebox.showinfo("AI 脚本助手","请添加字幕，并在 AI 引擎中选择服务。")
            return
        snapshot = self._snapshot()
        self.status.set("正在翻译字幕…" if translate else "正在按片段时长润色…")
        def worker():
            try:
                output = []
                cues = snapshot[1]
                for start in range(0, len(cues), 24):
                    batch = cues[start:start+24]
                    prompt = "逐句翻译成自然英文" if translate else "按每段可用时长润色中文旁白，使语句简洁、适合朗读，保持原意"
                    reply = api_chat_completion(config, [
                        {"role":"system","content":prompt+"。按输入顺序返回 JSON 对象，items 为字符串数组，一句对应一项。"},
                        {"role":"user","content":json.dumps([{"seconds":round(c.end-c.start,2),"text":c.text} for c in batch],ensure_ascii=False)}
                    ],json_output=True)
                    items = json.loads(reply)["items"]
                    if not isinstance(items,list) or len(items)!=len(batch) or not all(isinstance(x,str) and x.strip() for x in items):
                        raise ValueError("模型返回的句数或文本格式错误，原脚本已保留。")
                    for cue, line in zip(batch,items):
                        output.append(replace(cue,translation=line.strip()) if translate else replace(cue,text=line.strip(),translation="",spoken=""))
                self.jobs.put(("script_result",(snapshot,output)))
            except Exception as error:
                self.jobs.put(("script_error",str(error)))
        threading.Thread(target=worker,daemon=True).start()

    def _cue_editor(self, parent: tk.Widget) -> None:
        header = tk.Frame(parent, bg=COLORS["bg_panel"])
        header.pack(fill="x", padx=14, pady=(12, 10))
        tk.Label(header, text="配音脚本", bg=COLORS["bg_panel"], fg=COLORS["text_main"], font=(FONT_NAME, 13, "bold")).pack(side="left")
        self.cue_count_label = tk.Label(header, text="0 条", bg=COLORS["bg_card"], fg=COLORS["accent"], font=(FONT_NAME, 9))
        self.cue_count_label.pack(side="left", padx=8)
        buttons = tk.Frame(header, bg=COLORS["bg_panel"])
        buttons.pack(side="right")
        self._button(buttons, "添加字幕", lambda: self._show_cue_dialog(False), kind="primary", icon="file-plus", bold=True, padx=10, pady=6).pack(side="left", padx=3)
        self.recognize_button = self._button(buttons, "AI 生成内容字幕", self._start_manual_visual_caption, kind="secondary", icon="sparkles", padx=10, pady=6)
        self.recognize_button.pack(side="left", padx=3)
        self._button(buttons, "导入字幕", self._import_srt, kind="secondary", icon="file-up", padx=10, pady=6).pack(side="left", padx=3)
        self._button(buttons, "删除", self._delete_selected, kind="danger", icon="trash", padx=10, pady=6).pack(side="left", padx=3)
        tools_row = tk.Frame(parent,bg=COLORS["bg_panel"])
        tools_row.pack(fill="x",padx=14,pady=(0,6))
        for title, action in (("AI 润色",lambda:self._transform_script(False)),("中英双语",lambda:self._transform_script(True)),("试听本句",self._preview_selected_voice),("导出 SRT",self._export_srt)):
            self._button(tools_row,title,action,kind="secondary",pady=3).pack(side="left",padx=(0,4))
        columns = ("selected", "index", "start", "end", "text", "chars", "action")
        self.table = ttk.Treeview(parent, style="Studio.Treeview", columns=columns, show="headings", height=7, selectmode="browse")
        for key, label, width in [("selected", "", 34), ("index", "#", 38), ("start", "开始", 86), ("end", "结束", 86), ("text", "脚本台词", 175), ("chars", "字数", 42), ("action", "操作", 66)]:
            self.table.heading(key, text=label)
            self.table.column(key, width=width, minwidth=30, stretch=key=="text", anchor="center" if key in {"selected", "index", "chars", "action"} else "w")
        self.table.pack(fill="both", expand=True, padx=14, pady=(0, 12))
        self.table.tag_configure("alternate",background=COLORS["bg_card"])
        self.table.bind("<<TreeviewSelect>>", self._load_selected)
        self.table.bind("<Button-1>", self._toggle_cue_circle, add="+")
        self.table.bind("<Button-1>", self._table_action, add="+")
        self.table.bind("<Double-1>", self._edit_cell)

    def _edit_cell(self,event):
        item=self.table.identify_row(event.y)
        column=self.table.identify_column(event.x)
        if not item:
            return
        if column!="#5":
            self._show_cue_dialog(True)
            return "break"
        index=int(item)
        cue=self.cues[index]
        x,y,w,h=self.table.bbox(item,"text")
        field=tk.Entry(self.table,bg=COLORS["bg_card"],fg=COLORS["text_main"],insertbackground="white",relief="flat",font=(FONT_NAME,10))
        field.insert(0,cue.text)
        field.place(x=x,y=y,width=w,height=h)
        field.focus_set()
        def commit(_=None):
            if not field.winfo_exists():
                return
            value=field.get().strip()
            field.destroy()
            if value and value!=cue.text and index<len(self.cues) and self.cues[index]==cue:
                self.cues[index]=replace(cue,text=value,translation="",spoken="")
                self._refresh_table()
                self._refresh_preview_overlay()
                self._mark_project_dirty()
        field.bind("<Return>",commit)
        field.bind("<FocusOut>",commit)
        field.bind("<Escape>",lambda _:field.destroy())
        return "break"

    def _entry(self, parent: tk.Widget, label: str, variable: tk.StringVar, row: int, wide: bool = False) -> None:
        tk.Label(parent, text=label, bg=COLORS["bg_panel"], fg=COLORS["text_sub"], width=13, anchor="w", font=(FONT_NAME, 9)).grid(row=row, column=0, sticky="w", pady=3)
        tk.Entry(parent, textvariable=variable, font=(FONT_NAME, 9), bg=COLORS["bg_card"], fg=COLORS["text_main"], insertbackground="white", relief="flat").grid(row=row, column=1, sticky="ew", pady=3)
        parent.grid_columnconfigure(1, weight=1)

    def _show_cue_dialog(self, editing: bool) -> None:
        selected = self.table.selection()
        if editing and not selected:
            messagebox.showinfo("请选择字幕", "请先在字幕表中选择一条字幕，再进行编辑。")
            return
        if not editing:
            self.table.selection_remove(self.table.selection())
            current = self.preview.current
            self.start_var.set(seconds_to_time(current))
            self.end_var.set(seconds_to_time(min(self.preview.duration or current + 4, current + 4)))
            self.text_var.set("")
            self.note_var.set("")
        cue = self.cues[int(selected[0])] if editing else None
        if cue:
            self.start_var.set(seconds_to_time(cue.start))
            self.end_var.set(seconds_to_time(cue.end))
            self.text_var.set(cue.text)
            self.note_var.set(getattr(self,"_notes",{}).get(int(selected[0]),""))
        self.cue_voice.set(cue.voice if cue and cue.voice else "跟随全局")
        self.spoken_var.set(cue.spoken if cue else "")
        self.role_var.set(cue.role if cue else "自然")
        dialog = tk.Toplevel(self)
        dialog.title("编辑字幕" if editing else "添加字幕")
        dialog.configure(bg=COLORS["bg_panel"])
        dialog.transient(self)
        dialog.grab_set()
        dialog.resizable(False, False)
        tk.Label(dialog, text="编辑字幕片段", bg=COLORS["bg_panel"], fg=COLORS["text_main"], font=(FONT_NAME, 14, "bold")).grid(row=0, column=0, columnspan=2, sticky="w", padx=22, pady=(18, 12))
        rows = [("开始时间", self.start_var), ("结束时间", self.end_var), ("字幕内容", self.text_var), ("画面注释（可选）", self.note_var), ("发音替换文本（可选）", self.spoken_var)]
        for row, (label, variable) in enumerate(rows, start=1):
            tk.Label(dialog, text=label, bg=COLORS["bg_panel"], fg=COLORS["text_sub"], font=(FONT_NAME, 9)).grid(row=row, column=0, sticky="w", padx=(22, 12), pady=5)
            entry = tk.Entry(dialog, textvariable=variable, bg=COLORS["bg_card"], fg=COLORS["text_main"], insertbackground="white", relief="flat", font=(FONT_NAME, 10), width=42)
            entry.grid(row=row, column=1, sticky="ew", padx=(0, 22), pady=5, ipady=6)
            if row == 3:
                entry.focus_set()
        actions = tk.Frame(dialog, bg=COLORS["bg_panel"])
        ttk.Combobox(dialog, style="Studio.TCombobox", textvariable=self.role_var, values=("自然","激动","温柔","严肃"),state="readonly").grid(row=6,column=1,sticky="w")
        tk.Label(dialog,text="语气",bg=COLORS["bg_panel"],fg=COLORS["text_main"]).grid(row=6,column=0)
        def insert_pause():
            self.spoken_var.set((self.spoken_var.get() or self.text_var.get())+"[停顿]")
        self._button(dialog,"添加 0.5 秒停顿",insert_pause).grid(row=7,column=1,sticky="w")
        ttk.Label(dialog,text="本句音色").grid(row=8,column=0)
        ttk.Combobox(dialog, style="Studio.TCombobox",textvariable=self.cue_voice,values=("跟随全局",*self.voice_choices.values()),state="readonly").grid(row=8,column=1,sticky="ew",padx=(0,22))
        actions.grid(row=9, column=0, columnspan=2, sticky="e", padx=22, pady=(16, 20))
        def save() -> None:
            self._cue_saved=False
            self._add_or_update()
            if self._cue_saved:
                dialog.destroy()
        self._button(actions,"取消",dialog.destroy).pack(side="right", padx=(8, 0))
        self._button(actions,"保存字幕",save,kind="primary").pack(side="right")
        dialog.bind("<Escape>", lambda _event: dialog.destroy())

    def _activate_media(self,_event):
        selected=self.media_list.curselection()
        if selected:
            path=list(self.media_scripts)[selected[0]]
            if path != self.video_path.get():
                self._load_video(Path(path))

    def _choose_video(self) -> None:
        value = filedialog.askopenfilenames(filetypes=[("视频文件", "*.mp4 *.mov *.mkv *.avi *.webm"), ("所有文件", "*.*")])
        if not value:
            return
        for path in value:
            self.media_scripts.setdefault(str(Path(path)),None)
        self._load_video(Path(value[0]))

    def _drop_video(self, event: object) -> str:
        paths = self.tk.splitlist(getattr(event, "data", ""))
        if not paths:
            return "break"
        path = Path(paths[0])
        if path.suffix.lower() not in {".mp4", ".mov", ".mkv", ".avi", ".webm"}:
            messagebox.showwarning("不支持的文件", "请拖入 MP4、MOV、MKV、AVI 或 WEBM 视频文件。")
            return "break"
        for name in paths:
            if Path(name).suffix.lower() in {".mp4",".mov",".mkv",".avi",".webm"}:
                self.media_scripts.setdefault(str(Path(name)),None)
        self._load_video(path)
        return "break"

    def _load_video(self, path: Path) -> None:
        try:
            previous=self.video_path.get()
            if previous:
                self.media_scripts[previous]=self._serialize_cues()
            duration = self.preview.load(path)
            self.visual_caption_generation+=1
            self.recognize_button.configure(state="normal",text="AI 生成内容字幕")
            saved=self.media_scripts.setdefault(str(path),None)
            self.video_path.set(str(path))
            self.project_name.set(path.stem)
            self.project_status.set("编辑中")
            self.timeline.max_val = max(1,round(1000*(duration)))
            self.slider_var.set(0)
            if not self.output_filename.get():
                self._set_output_target(path.with_name(f"{path.stem}_配音字幕版.mp4"))
            self.cues = []
            self._notes = {}
            self.selected_cue_indices.clear()
            self._refresh_table()
            self._refresh_preview_overlay()
            if saved is not None:
                self._restore_cues(saved)
                self._refresh_table()
                self._refresh_preview_overlay()
            self._refresh_media_card()
            self._render_edit_timeline()
            config = self._ai_config()
            if saved is None and config.enabled and config.api_key.strip():
                self._start_auto_visual_caption(path)
            else:
                self.visual_caption_generation += 1
                self.recognize_button.configure(state="normal", text="AI 生成内容字幕")
                self.status.set("视频已加载；请选择视觉 API 并填写密钥，然后点击“AI 生成内容字幕”。")
        except Exception as error:
            messagebox.showerror("加载视频失败", str(error))

    def _set_output_target(self, target: Path) -> None:
        self.output_directory.set(str(target.parent))
        self.output_filename.set(target.stem)
        self.output_path.set(str(target.with_suffix(".mp4")))

    def _choose_output_directory(self) -> None:
        initial = self.output_directory.get().strip() or str(Path.cwd())
        value = filedialog.askdirectory(initialdir=initial, title="选择 MP4 输出目录")
        if value:
            self.output_directory.set(value)

    def _resolved_output_path(self) -> Path:
        directory = self.output_directory.get().strip()
        filename = self.output_filename.get().strip()
        if not directory:
            raise ValueError("请选择输出目录。")
        if not filename:
            raise ValueError("请输入输出文件名。")
        if Path(filename).name != filename:
            raise ValueError("文件名不能包含路径，请在“输出目录”中选择保存位置。")
        target = Path(directory) / filename
        target = target.with_suffix("." + self.container.get().lower())
        self.output_path.set(str(target))
        return target

    def _choose_background_music(self) -> None:
        value = filedialog.askopenfilename(
            title="选择背景音乐",
            filetypes=[("音频文件", "*.mp3 *.wav *.m4a *.aac *.flac *.ogg *.wma"), ("所有文件", "*.*")],
        )
        if value:
            music = Path(value)
            self.background_music_path.set(str(music))
            self._prepare_background_music_preview(music)
            self._mark_project_dirty()

    def _clear_background_music(self) -> None:
        self.background_preview_generation += 1
        if self._volume_apply_timer is not None:
            self.after_cancel(self._volume_apply_timer)
            self._volume_apply_timer = None
        self.background_music_path.set("")
        self.preview.clear_background_audio()
        self._mark_project_dirty()
        self.status.set("已清除背景音乐。")

    def _set_background_volume(self, value: str) -> None:
        volume = float(value)
        self.background_volume_text.set(f"{round(volume * 100)}%")
        self._mark_project_dirty()
        # ttk.Scale calls this continuously while dragging.  Rebuilding a WAV
        # mix for every pixel creates competing audio workers and duplicates.
        if self._volume_apply_timer is not None:
            self.after_cancel(self._volume_apply_timer)
        self._volume_apply_timer = self.after(350, self._commit_background_volume)

    def _commit_background_volume(self) -> None:
        self._volume_apply_timer = None
        if hasattr(self, "preview"):
            volume = float(self.background_volume.get())
            self.preview.set_background_volume(volume)
            if self.preview.background_audio_file is not None:
                self.status.set(f"正在应用背景音乐音量：{round(volume * 100)}%…")

    def _commit_background_volume_now(self, _event: tk.Event | None = None) -> None:
        if self._volume_apply_timer is not None:
            self.after_cancel(self._volume_apply_timer)
        self._commit_background_volume()

    def _prepare_background_music_preview(self, music: Path) -> None:
        """Decode music once so MCI can seek and loop it with the video preview."""
        self.background_preview_generation += 1
        generation = self.background_preview_generation
        handle, target_name = tempfile.mkstemp(prefix="shenghua_background_preview_", suffix=".wav")
        os.close(handle)
        target = Path(target_name)
        self.status.set(f"正在准备背景音乐实时预览：{music.name}…")
        threading.Thread(
            target=self._background_music_preview_worker,
            args=(music, target, generation),
            daemon=True,
        ).start()

    def _background_music_preview_worker(self, music: Path, target: Path, generation: int) -> None:
        try:
            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
            duration = media_duration(ffmpeg, music)
            run([
                ffmpeg, "-y", "-i", str(music), "-vn", "-ac", "2", "-ar", "48000",
                "-c:a", "pcm_s16le", str(target),
            ])
            if not target.is_file() or target.stat().st_size <= 4096:
                raise RuntimeError("背景音乐无法解码为实时预览音频。")
        except Exception as error:
            target.unlink(missing_ok=True)
            self.jobs.put(("background_preview_error", (generation, str(error))))
        else:
            self.jobs.put(("background_preview_ready", (generation, target, duration, music.name)))

    def _remove_source_subtitles(self) -> None:
        if not self.video_path.get():
            messagebox.showwarning("未选择视频", "请先导入视频，再删除原视频字幕。")
            return
        source = Path(self.video_path.get())
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        if not media_has_subtitle_stream(ffmpeg, source):
            messagebox.showinfo(
                "未发现可删除字幕",
                "当前视频没有可分离的字幕轨。若画面中仍有字幕，它属于烧录字幕，无法无损自动删除。",
            )
            return
        target = source.with_name(f"{source.stem}_去除字幕{source.suffix}")
        counter = 2
        while target.exists():
            target = source.with_name(f"{source.stem}_去除字幕_{counter}{source.suffix}")
            counter += 1
        self.status.set("正在生成不含原视频字幕轨的新副本…")
        threading.Thread(target=self._subtitle_remove_worker, args=(source, target), daemon=True).start()

    def _subtitle_remove_worker(self, source: Path, target: Path) -> None:
        try:
            strip_subtitle_streams(imageio_ffmpeg.get_ffmpeg_exe(), source, target)
        except Exception as error:
            self.jobs.put(("subtitle_remove_error", str(error)))
        else:
            self.jobs.put(("subtitle_removed", target))

    def _load_online_voices(self) -> None:
        try:
            manager = asyncio.run(edge_tts.VoicesManager.create())
            voices = manager.voices
            choices: dict[str, str] = {}
            for voice in sorted(
                voices,
                key=lambda item: (item.get("Locale") != "zh-CN", item.get("Locale", ""), item.get("ShortName", "")),
            ):
                voice_id = voice.get("ShortName", "")
                if not voice_id:
                    continue
                display = voice_display_name(voice)
                # Keep a stable, unambiguous choice if a provider ever returns
                # two voices that share the same localized display name.
                if display in choices:
                    display = f"{display} · {voice_id}"
                choices[display] = voice_id
            self.jobs.put(("voices", choices))
        except Exception as error:
            self.jobs.put(("voices_error", str(error)))

    def _voice_selected(self, _event: tk.Event | None = None) -> None:
        voice_id = self.voice_choices.get(self.voice_display.get())
        if voice_id:
            self.voice_id.set(voice_id)
            effective = TTS_PROVIDER_EDGE if self.tts_provider.get() == TTS_PROVIDER_AUTO else self.tts_provider.get()
            self._tts_voice_by_provider[effective] = voice_id
            self._mark_project_dirty()
            self._preview_selected_voice()

    def _preview_selected_voice(self) -> None:
        voice_id = self.voice_id.get()
        if not voice_id:
            messagebox.showwarning("音色尚未就绪", "请等待在线音色加载完成后再试听。")
            return
        providers = self._tts_configurations()
        self.preview_button.configure(state="disabled")
        self.status.set(f"正在试听 {voice_id}…")
        threading.Thread(
            target=self._voice_preview_worker,
            args=(voice_id, self.tts_rate.get(), self.tts_volume.get(), self.tts_pitch.get(), providers, self.cues[int(self.table.selection()[0])] if self.table.selection() else Cue(0,60,"你好，这是一段在线音色试听。")),
            daemon=True,
        ).start()

    def _voice_preview_worker(
        self,
        voice_id: str,
        rate: str,
        volume: str,
        pitch: str,
        providers: list[TTSProviderConfig],
        cue: Cue,
    ) -> None:
        try:
            with tempfile.TemporaryDirectory(prefix="shenghua_preview_") as temp_name:
                temp = Path(temp_name)
                wav = temp / "preview.wav"
                ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
                files = asyncio.run(
                    synthesize_cues(
                        [cue],
                        voice_id,
                        temp,
                        ffmpeg,
                        allow_overflow=True,
                        rate=rate,
                        volume=volume,
                        pitch=pitch,
                        providers=providers,
                    )
                )
                run([ffmpeg, "-y", "-i", str(files[0]), str(wav)])
                winsound.PlaySound(str(wav), winsound.SND_FILENAME)
            self.jobs.put(("voice_preview_done", voice_id))
        except Exception as error:
            self.jobs.put(("voice_preview_error", str(error)))

    def _preview_timeline_voiceover(self) -> None:
        if not self.generate_voiceover.get():
            messagebox.showinfo("AI 配音已关闭", "请先在右侧“字幕与配音”中开启“生成 AI 配音”。")
            return
        if not self.cues:
            messagebox.showerror("没有时间轴内容", "请至少添加一条字幕与旁白后再试听。")
            return
        if str(self.timeline_preview_button.cget("state"))=="disabled":
            return
        self._synth_snapshot=self._snapshot()
        self.timeline_preview_button.configure(state="disabled", text="正在生成试听…")
        self.status.set("正在生成完整配音试听…")
        video = Path(self.video_path.get()) if self.video_path.get() else None
        providers = self._tts_configurations()
        threading.Thread(
            target=self._timeline_preview_worker,
            args=(list(self.cues), video, self.voice_id.get(), self.tts_rate.get(), self.tts_volume.get(), self.tts_pitch.get(), not self.natural.get(), providers),
            daemon=True,
        ).start()

    def _timeline_preview_worker(
        self,
        cues: list[Cue],
        video: Path | None,
        voice_id: str,
        rate: str,
        volume: str,
        pitch: str,
        burn_subtitles: bool,
        providers: list[TTSProviderConfig],
    ) -> None:
        try:
            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
            duration = media_duration(ffmpeg, video) if video and video.is_file() else max(cue.end for cue in cues)
            with tempfile.TemporaryDirectory(prefix="shenghua_timeline_preview_") as temp_name:
                temp = Path(temp_name)
                files = asyncio.run(
                    synthesize_cues(
                        cues,
                        voice_id,
                        temp,
                        ffmpeg,
                        allow_overflow=not burn_subtitles,
                        rate=rate,
                        volume=volume,
                        pitch=pitch,
                        progress=lambda message: self.jobs.put(("progress", message)),
                        providers=providers,
                    )
                )
                mp3 = temp / "voiceover.mp3"
                build_tts_audio(ffmpeg, duration, cues, files, mp3, sequentialize=not burn_subtitles)
                handle, wav_name = tempfile.mkstemp(prefix="shenghua_voiceover_preview_", suffix=".wav")
                os.close(handle)
                wav = Path(wav_name)
                run([ffmpeg, "-y", "-i", str(mp3), "-ac", "2", "-ar", "48000", str(wav)])
            import array
            peaks=[]
            with wave.open(str(wav),"rb") as stream:
                block=max(1,math.ceil(stream.getnframes()/1200))
                while data:=stream.readframes(block):
                    samples=array.array("h",data)
                    peaks.append(max(abs(v) for v in samples[::max(1,len(samples)//256)])/32768)
            self.jobs.put(("timeline_preview_ready", (wav,peaks)))
        except Exception as error:
            self.jobs.put(("timeline_preview_error", str(error)))

    def _play_timeline_voiceover(self, wav: Path) -> None:
        self.preview.set_voiceover_audio(wav)
        self.preview.set_source_audio_muted(bool(self.mute_original_audio.get()))
        self.timeline_preview_button.configure(state="normal", text="试听配音")
        if self.preview.video is None:
            self.status.set("完整配音试听已就绪；导入视频后可与画面同步播放。")
            return
        if self.preview.current >= self.preview.duration:
            self.preview.seek(0.0)
        if not self.preview.playing:
            self.preview.toggle()
            self._set_play_button_state(True)
        else:
            self.preview.restart_audio_layers()
        self.status.set("正在随视频同步试听配音；背景音乐也会实时混音播放。")

    def _on_close(self) -> None:
        if self.render_active:
            if not messagebox.askyesno("取消生成并退出", "视频仍在生成。确定要取消任务并在清理完成后退出吗？"):
                return
            self.close_after_render = True
            self._cancel_render()
            return
        if self.project_status.get() == "编辑中" and (self.video_path.get() or self.cues):
            if not messagebox.askyesno("退出声画", "当前项目尚未保存，确定要退出吗？"):
                return
        self._finish_close()

    def _finish_close(self) -> None:
        winsound.PlaySound(None, 0)
        self.preview.close()
        self.destroy()

    def _toggle_play(self) -> None:
        # Pause must be immediate.  Do not rebuild the background-music mix on
        # a pause click, otherwise an asynchronous mix job can contend with the
        # active preview process.
        if self.preview.playing:
            self.preview.stop()
            self._set_play_button_state(False)
            self.status.set("预览已暂停。")
            return
        self.preview.set_source_audio_muted(bool(self.mute_original_audio.get()))
        if self.preview.toggle():
            self._set_play_button_state(True)
        else:
            self._set_play_button_state(False)

    def _set_play_button_state(self, playing: bool) -> None:
        self.play_button.configure(
            text="暂停" if playing else "播放",
            image=self._icon("pause" if playing else "play", "primary", 17),
        )

    def _preview_source_mute_changed(self, *_args: object) -> None:
        if hasattr(self, "preview"):
            self.preview.set_source_audio_muted(bool(self.mute_original_audio.get()))

    def _slide(self, _value: str) -> None:
        current = self.slider_var.get()
        self.time_label.set(f"{seconds_to_time(current)} / {seconds_to_time(self.preview.duration)}")
        if self.user_scrubbing:
            self._sync_editor_to_time(current)

    def _scrub_begin(self, _event: tk.Event) -> None:
        self.user_scrubbing = True
        self.preview.stop()

    def _scrub_end(self, _event: tk.Event) -> None:
        self.user_scrubbing = False
        self.preview.seek(self.slider_var.get())
        self._sync_editor_to_time(self.slider_var.get())

    def _on_preview_time(self, current: float) -> None:
        self.slider_var.set(current)
        self.time_label.set(f"{seconds_to_time(current)} / {seconds_to_time(self.preview.duration)}")
        self._render_edit_timeline()
        if not self.preview.playing:
            self._set_play_button_state(False)

    def _use_current_time(self) -> None:
        self._sync_editor_to_time(self.preview.current)
        self.status.set("已写入当前时间；可修改结束时间并填写字幕与旁白。")

    def _sync_editor_to_time(self, timestamp: float) -> None:
        """Keep the editor armed at the time selected with the video time slider."""
        try:
            existing_length = time_to_seconds(self.end_var.get()) - time_to_seconds(self.start_var.get())
        except ValueError:
            existing_length = 4.0
        length = max(0.5, existing_length)
        self.start_var.set(seconds_to_time(timestamp))
        self.end_var.set(seconds_to_time(min(self.preview.duration, timestamp + length)))

    def _preview_style(self) -> tuple[int, int, tuple[float, float], bool]:
        return int(self.subtitle_size.get()), int(self.annotation_size.get()), self.subtitle_position, self.backdrop.get()

    def _preview_style_changed(self) -> None:
        self.preview.refresh_overlay()

    def _preview_pointer_down(self, event: tk.Event) -> None:
        if not self.video_path.get():
            self._choose_video()
            return
        subtitle, _annotation = self._active_preview_overlay(self.preview.current)
        self.dragging_subtitle = bool(subtitle)
        if self.dragging_subtitle:
            self._move_subtitle_to_pointer(event)

    def _preview_pointer_move(self, event: tk.Event) -> None:
        if self.dragging_subtitle:
            self._move_subtitle_to_pointer(event)

    def _preview_pointer_up(self, _event: tk.Event) -> None:
        if self.dragging_subtitle:
            self.dragging_subtitle = False
            self.status.set("字幕位置已更新；预览和最终导出将使用此位置。")

    def _move_subtitle_to_pointer(self, event: tk.Event) -> None:
        width = max(self.preview_label.winfo_width(), 1)
        height = max(self.preview_label.winfo_height(), 1)
        photo=self.preview.photo
        w,h=(photo.width(),photo.height()) if photo else (width,height)
        self.subtitle_position = (
            max(0.04, min(0.96, (event.x-(width-w)/2) / w)),
            max(0.10, min(0.96, (event.y-(height-h)/2) / h)),
        )
        self._mark_project_dirty()
        self.preview.refresh_overlay()

    def _active_preview_overlay(self, timestamp: float) -> tuple[str, str]:
        active_subtitles = [cue.caption for cue in self.cues if not getattr(self,"hide_subs",False) and self.burn_subtitles.get() and cue.start <= timestamp <= cue.end]
        notes = getattr(self, "_notes", {})
        active_notes = [notes.get(index, "") for index, cue in enumerate(self.cues) if cue.start <= timestamp <= cue.end and notes.get(index, "")]
        return "\n".join(active_subtitles), "\n".join(active_notes)

    def _refresh_preview_overlay(self) -> None:
        # During playback, incoming frames pick up the new overlay automatically.
        # When paused, redraw the current frame immediately.
        if self.video_path.get():
            self.preview.refresh_overlay()

    def _add_or_update(self) -> None:
        try:
            start, end = time_to_seconds(self.start_var.get()), time_to_seconds(self.end_var.get())
            text, note = self.text_var.get().strip(), self.note_var.get().strip()
            if not text:
                raise ValueError("请填写字幕与旁白文字。")
            if end <= start:
                raise ValueError("结束时间必须晚于开始时间。")
            selected = self.table.selection()
            translation = self.cues[int(selected[0])].translation if selected and self.cues[int(selected[0])].text == text else ""
            new_cue = Cue(start, end, text, translation, self.spoken_var.get().strip(), self.role_var.get(), "" if self.cue_voice.get()=="跟随全局" else self.cue_voice.get(), (TTS_PROVIDER_EDGE if self.tts_provider.get()==TTS_PROVIDER_AUTO else self.tts_provider.get()))
            if selected:
                index = int(selected[0])
                self.cues[index] = new_cue
                setattr(self, "_notes", getattr(self, "_notes", {}))
                self._notes[index] = note
            else:
                self.cues.append(new_cue)
                setattr(self, "_notes", getattr(self, "_notes", {}))
                self._notes[len(self.cues) - 1] = note
            self._normalise_cues()
            self._mark_project_dirty()
            self._refresh_table()
            self._refresh_preview_overlay()
            self.text_var.set("")
            self.note_var.set("")
            self._cue_saved=True
            self.status.set("已加入时间轴。")
        except Exception as error:
            messagebox.showerror("无法添加", str(error))

    def _normalise_cues(self) -> None:
        notes = getattr(self, "_notes", {})
        paired = sorted([(cue, notes.get(index, "")) for index, cue in enumerate(self.cues)], key=lambda item: item[0].start)
        self.cues = [item[0] for item in paired]
        self._notes = {index: item[1] for index, item in enumerate(paired)}
        self.selected_cue_indices.clear()
        self._mark_project_dirty()

    def _refresh_table(self) -> None:
        current = self._snapshot()
        previous = getattr(self, "_last_snapshot", current)
        if current[0] != previous[0]:
            self.history.clear()
            self.future.clear()
        elif current != previous:
            self.history.append(previous)
            self.history = self.history[-50:]
            self.future.clear()
        self._last_snapshot = current
        for item in self.table.get_children():
            self.table.delete(item)
        for index, cue in enumerate(self.cues):
            circle = "●" if index in self.selected_cue_indices else "○"
            text = cue.caption
            self.table.insert("", "end", iid=str(index), tags=("alternate",) if index%2 else (), values=(circle, f"{index+1:02}", seconds_to_time(cue.start), seconds_to_time(cue.end), text, len(text), "编辑  删除"))
        if hasattr(self, "cue_count_label"):
            self.cue_count_label.configure(text=f"{len(self.cues)} 条")
        self._render_edit_timeline()

    def _toggle_cue_circle(self, event: tk.Event) -> str | None:
        if self.table.identify_region(event.x, event.y) != "cell" or self.table.identify_column(event.x) != "#1":
            return None
        item = self.table.identify_row(event.y)
        if not item:
            return "break"
        index = int(item)
        if index in self.selected_cue_indices:
            self.selected_cue_indices.remove(index)
        else:
            self.selected_cue_indices.add(index)
        self._refresh_table()
        return "break"

    def _table_action(self, event: tk.Event) -> str | None:
        """Route clicks on the compact edit/delete action cell."""
        if self.table.identify_region(event.x, event.y) != "cell" or self.table.identify_column(event.x) != "#7":
            return None
        item = self.table.identify_row(event.y)
        if not item:
            return "break"
        self.table.selection_set(item)
        bbox = self.table.bbox(item, "action")
        if bbox and event.x >= bbox[0] + bbox[2] / 2:
            self.selected_cue_indices = {int(item)}
            self._delete_selected()
        else:
            self._show_cue_dialog(True)
        return "break"

    def _load_selected(self, _event: object = None) -> None:
        selected = self.table.selection()
        if not selected:
            return
        index = int(selected[0])
        self.active_cue_index = index
        cue = self.cues[index]
        self.start_var.set(seconds_to_time(cue.start))
        self.end_var.set(seconds_to_time(cue.end))
        self.text_var.set(cue.text)
        self.note_var.set(getattr(self, "_notes", {}).get(index, ""))
        self.preview.seek(cue.start)
        self._render_edit_timeline()

    def _delete_selected(self) -> None:
        selected_indices = set(self.selected_cue_indices)
        if not selected_indices:
            selected_indices = {int(item) for item in self.table.selection()}
        if not selected_indices:
            return
        notes = getattr(self, "_notes", {})
        kept = [(cue, notes.get(index, "")) for index, cue in enumerate(self.cues) if index not in selected_indices]
        self.cues = [item[0] for item in kept]
        self._notes = {index: item[1] for index, item in enumerate(kept)}
        self.selected_cue_indices.clear()
        self._mark_project_dirty()
        self._refresh_table()
        self._refresh_preview_overlay()
        self.status.set(f"已删除 {len(selected_indices)} 条时间轴。")

    def _import_srt(self) -> None:
        value = filedialog.askopenfilename(filetypes=[("SRT / ASS 字幕", "*.srt *.ass"), ("所有文件", "*.*")])
        if not value:
            return
        try:
            if Path(value).suffix.lower()==".ass":
                with tempfile.TemporaryDirectory() as folder:
                    converted = Path(folder)/"converted.srt"
                    run([imageio_ffmpeg.get_ffmpeg_exe(),"-i",value,str(converted)])
                    self.cues = parse_srt(converted)
            else:
                self.cues = parse_srt(Path(value))
            self._notes = {}
            self.selected_cue_indices.clear()
            self._mark_project_dirty()
            self._refresh_table()
            self._refresh_preview_overlay()
            self.status.set(f"已导入 {len(self.cues)} 条字幕。")
        except Exception as error:
            messagebox.showerror("导入失败", str(error))

    def _export_srt(self) -> None:
        if not self.cues:
            messagebox.showwarning("没有字幕", "请先添加时间轴字幕。")
            return
        value = filedialog.asksaveasfilename(defaultextension=".srt", filetypes=[("SRT 字幕", "*.srt")])
        if value:
            write_srt(self.cues, Path(value))
            self.status.set("已导出 SRT。")

    def _start_auto_visual_caption(self, video: Path) -> None:
        self.visual_caption_generation += 1
        generation = self.visual_caption_generation
        config = self._ai_config()
        if not config.enabled:
            self.status.set("请选择 Qwen API、DeepSeek API 或 OpenAI API 视觉模型。")
            return
        if not config.api_key.strip():
            env_name = AI_PROVIDER_DEFAULTS.get(config.provider, {}).get("env", "")
            hint = f"（也可设置 {env_name}）" if env_name else ""
            self.status.set(f"请填写 {config.provider} 的 API Key{hint}。")
            return
        self.recognize_button.configure(state="disabled", text="正在分析…")
        self.status.set("正在抽取视频关键画面，随后由视觉模型生成内容字幕…")
        threading.Thread(target=self._visual_caption_worker, args=(video, generation, config), daemon=True).start()

    def _start_manual_visual_caption(self) -> None:
        value = self.video_path.get().strip()
        if not value or not Path(value).is_file():
            messagebox.showwarning("尚未导入视频", "请先导入视频，再生成内容字幕。")
            return
        config = self._ai_config()
        if not config.enabled:
            messagebox.showwarning("未选择视觉模型", "请在右侧选择 Qwen API、DeepSeek API 或 OpenAI API。")
            return
        if not config.api_key.strip():
            messagebox.showwarning("缺少 API Key", f"请填写 {config.provider} 的 API Key。")
            return
        if self.cues and not messagebox.askyesno("重新生成内容字幕", "重新生成会替换当前字幕时间轴，是否继续？"):
            return
        self._start_auto_visual_caption(Path(value))

    def _visual_caption_worker(self, video: Path, generation: int, config: AIProviderConfig) -> None:
        try:
            cues = generate_visual_caption_cues(
                video,
                config,
                lambda message: self.jobs.put(("visual_caption_progress", (generation, message))),
            )
        except Exception as error:
            self.jobs.put(("visual_caption_error", (generation, str(error))))
            return
        self.jobs.put(("timeline", (generation, cues, "visual", config.provider, "")))

    def _show_render_progress(self) -> None:
        if self.progress_dialog is not None and self.progress_dialog.winfo_exists():
            self.progress_dialog.lift()
            return
        dialog = tk.Toplevel(self)
        dialog.title("正在生成视频")
        dialog.transient(self)
        dialog.resizable(False, False)
        dialog.configure(bg=COLORS["bg_card"])
        dialog.protocol("WM_DELETE_WINDOW", lambda: None)
        tk.Label(dialog, text="正在生成视频", bg=COLORS["bg_card"], fg=COLORS["text_main"], font=(FONT_NAME, 13, "bold")).pack(anchor="w", padx=22, pady=(18, 6))
        tk.Label(dialog, textvariable=self.status, bg=COLORS["bg_card"], fg=COLORS["text_main"], font=(FONT_NAME, 10), width=46, anchor="w").pack(fill="x", padx=22)
        tk.Label(dialog, textvariable=self.render_percent_text, bg=COLORS["bg_card"], fg=COLORS["accent"], font=(FONT_NAME, 10), anchor="w").pack(fill="x", padx=22, pady=(12, 3))
        ttk.Progressbar(dialog, variable=self.render_percent, maximum=100, length=380).pack(fill="x", padx=22, pady=(0, 20))
        self.cancel_render_button = self._button(dialog,"取消生成",self._cancel_render,kind="danger")
        self.cancel_render_button.pack(anchor="e", padx=22, pady=(0, 18))
        dialog.update_idletasks()
        dialog.geometry(f"+{self.winfo_rootx() + 100}+{self.winfo_rooty() + 100}")
        self.progress_dialog = dialog

    def _close_render_progress(self) -> None:
        if self.progress_dialog is not None and self.progress_dialog.winfo_exists():
            self.progress_dialog.destroy()
        self.progress_dialog = None

    def _cancel_render(self) -> None:
        if not self.render_active:
            return
        self.render_cancel_event.set()
        self.status.set("正在取消并清理临时文件…")
        if hasattr(self, "cancel_render_button"):
            self.cancel_render_button.configure(state="disabled", text="正在取消…")

    def _export_dialog(self):
        dialog=tk.Toplevel(self)
        dialog.configure(bg=COLORS["bg_panel"])
        dialog.title("导出视频")
        dialog.transient(self)
        dialog.grab_set()
        for row,(title,var,choices) in enumerate((("分辨率",self.resolution,("原始","720p","1080p","2160p")),("封装与编码",self.container,("MP4","MOV")))):
            ttk.Label(dialog,text=title).grid(row=row,column=0,padx=12,pady=8)
            ttk.Combobox(dialog, style="Studio.TCombobox",textvariable=var,values=choices,state="readonly").grid(row=row,column=1,padx=12)
        ttk.Label(dialog,text="MP4 · H.264     MOV · ProRes 422 HQ").grid(row=2,columnspan=2,pady=5)
        ttk.Entry(dialog,textvariable=self.output_filename).grid(row=3,column=1)
        ttk.Label(dialog,text="文件名").grid(row=3,column=0)
        self._button(dialog,"选择目录",self._choose_output_directory).grid(row=4,column=0,padx=10,pady=8)
        ttk.Label(dialog,textvariable=self.output_directory,wraplength=260).grid(row=4,column=1)
        def submit():
            dialog.destroy()
            self._start_render()
        self._button(dialog,"开始渲染导出",submit).grid(row=5,columnspan=2,pady=12)

    def _start_render(self) -> None:
        if self.render_active:
            return
        if not self.video_path.get():
            messagebox.showerror("信息不完整", "请先选择视频。")
            return
        if not self.cues:
            messagebox.showerror("没有时间轴内容", "请至少添加一条字幕与旁白。")
            return
        try:
            self.render_target = self._resolved_output_path()
            music = self.background_music_path.get().strip()
            self.render_background_music = Path(music) if music else None
        except Exception as error:
            messagebox.showerror("输出设置无效", str(error))
            return
        if self.render_target.resolve()==Path(self.video_path.get()).resolve():
            messagebox.showerror("输出路径无效","请为导出文件选择与源视频不同的名称。")
            return
        if self.render_target.exists() and not messagebox.askyesno(
            "覆盖已有文件",
            f"输出文件已存在：\n{self.render_target}\n\n确定要在生成成功后替换它吗？",
        ):
            return
        self.render_cancel_event.clear()
        self.render_tts_providers = self._tts_configurations()
        self.render_active = True
        self.render_button.configure(state="disabled")
        self.status.set("正在准备生成…")
        self.render_percent.set(0)
        self.render_percent_text.set("生成进度 0%")
        self._show_render_progress()
        annotations = [Cue(cue.start, cue.end, getattr(self, "_notes", {}).get(index, "")) for index, cue in enumerate(self.cues) if getattr(self, "_notes", {}).get(index, "")]
        options = dict(
                video=Path(self.video_path.get()),
                subtitles=list(self.cues),
                annotations=annotations,
                output=self.render_target,
                progress=lambda message: self.jobs.put(("progress", message)),
                subtitle_size=int(self.subtitle_size.get()),
                annotation_size=int(self.annotation_size.get()),
                subtitle_position=self.subtitle_position,
                burn_subtitles=bool(self.burn_subtitles.get()),
                mute_original_audio=bool(self.mute_original_audio.get()),
                background_music=self.render_background_music,
                background_volume=float(self.background_volume.get()),
                progress_percent=lambda value: self.jobs.put(("percent", f"{value * 100:.0f}")),
                voice_id=self.voice_id.get(),
                tts_rate=self.tts_rate.get(),
                tts_volume=self.tts_volume.get(),
                tts_pitch=self.tts_pitch.get(),
                tts_providers=self.render_tts_providers,
                backdrop=self.backdrop.get(), resolution=self.resolution.get(), natural=self.natural.get(), duck=self.duck.get(),
                generate_voiceover=bool(self.generate_voiceover.get()),
                cancelled=self.render_cancel_event.is_set,
            )
        threading.Thread(target=self._worker,args=(options,),daemon=True).start()

    def _worker(self,options):
        try:
            output=render(**options)
        except RenderCancelled:
            self.jobs.put(("cancelled", None))
        except Exception as error:
            self.jobs.put(("error", str(error)))
        else:
            self.jobs.put(("done", str(output)))

    def _poll_jobs(self) -> None:
        try:
            while True:
                kind, value = self.jobs.get_nowait()
                if kind == "clone_ready":
                    voice,name,model,base=value
                    self.clones[voice]={"name":name+" · "+voice[-6:],"model":model,"base":base}
                    tmp=self.clone_file.with_suffix(".tmp")
                    tmp.write_text(json.dumps(self.clones,ensure_ascii=False),encoding="utf-8")
                    os.replace(tmp,self.clone_file)
                    self.tts_provider.set(TTS_PROVIDER_QWEN)
                    self._on_tts_provider_changed()
                    self.voice_display.set(self.clones[voice]["name"])
                    self._voice_selected()
                    self.status.set("克隆音色已加入音色库。")
                elif kind=="separated":
                    video,target=value
                    if video==self.video_path.get():
                        self.background_music_path.set(target)
                        self.mute_original_audio.set(True)
                        self._prepare_background_music_preview(Path(target))
                    self.status.set("伴奏已保存至 "+target)
                elif kind == "script_result":
                    snapshot, cues = value
                    if self._snapshot() == snapshot:
                        self.cues = cues
                        self._refresh_table()
                        self._refresh_preview_overlay()
                        self._mark_project_dirty()
                        self.status.set("脚本已更新，可使用撤销恢复。")
                    else:
                        self.status.set("脚本已变更，已跳过过期的 AI 结果。")
                elif kind == "script_error":
                    messagebox.showerror("AI 脚本助手",value)
                elif kind == "progress":
                    self.status.set(str(value))
                elif kind == "visual_caption_progress":
                    generation, message = value
                    if generation == self.visual_caption_generation:
                        self.status.set(str(message))
                elif kind == "preview_audio_status":
                    self.status.set(str(value))
                elif kind == "background_preview_ready":
                    generation, target, duration, name = value
                    if generation == self.background_preview_generation:
                        self.preview.set_background_audio(Path(target), float(duration), float(self.background_volume.get()))
                        self.status.set(f"背景音乐已就绪：{name}。播放视频时将实时循环混音。")
                    else:
                        Path(target).unlink(missing_ok=True)
                elif kind == "background_preview_error":
                    generation, message = value
                    if generation == self.background_preview_generation:
                        self.status.set("背景音乐实时预览准备失败；导出时仍会尝试使用该音乐。")
                        messagebox.showwarning("背景音乐预览失败", str(message))
                elif kind == "percent":
                    percent = max(0, min(100, int(float(value))))
                    self.render_percent.set(percent)
                    self.render_percent_text.set(f"生成进度 {percent}%")
                elif kind == "voices":
                    self.edge_voice_choices = value if isinstance(value, dict) else {}
                    effective = TTS_PROVIDER_EDGE if self.tts_provider.get() == TTS_PROVIDER_AUTO else self.tts_provider.get()
                    if effective == TTS_PROVIDER_EDGE:
                        self._on_tts_provider_changed(force=True)
                    self.status.set(f"已加载 {len(self.edge_voice_choices)} 个 Edge 在线音色。")
                elif kind == "voices_error":
                    self.status.set("Edge 音色列表加载失败；仍可使用阿里云或 OpenAI 配音。")
                elif kind == "ai_connection_ok":
                    provider, reply = value
                    self.ai_test_button.configure(state="normal", text="测试")
                    self.status.set(f"{provider} 连接成功：{reply}")
                elif kind == "ai_connection_error":
                    self.ai_test_button.configure(state="normal", text="测试")
                    self.status.set("API 连接测试失败。")
                    messagebox.showerror("API 连接失败", str(value))
                elif kind == "voice_preview_done":
                    self.preview_button.configure(state="normal")
                    self.status.set(f"已试听 {value}。")
                elif kind == "voice_preview_error":
                    self.preview_button.configure(state="normal")
                    self.status.set("音色试听失败，请检查配音服务、密钥或网络。")
                    messagebox.showerror("配音试听失败", str(value))
                elif kind == "timeline_preview_ready":
                    wav,self.audio_peaks=value
                    if self._synth_snapshot==self._snapshot():
                        self._play_timeline_voiceover(Path(wav))
                    else:
                        Path(wav).unlink(missing_ok=True)
                        self.timeline_preview_button.configure(state="normal",text="试听配音")
                elif kind == "timeline_preview_error":
                    self.timeline_preview_button.configure(state="normal", text="试听配音")
                    self.status.set("完整配音试听失败，请检查网络和时间轴设置。")
                    messagebox.showerror("配音试听失败", str(value))
                elif kind == "timeline":
                    generation, cues, source, provider, warning = value
                    if generation == self.visual_caption_generation:
                        self.recognize_button.configure(state="normal", text="AI 生成内容字幕")
                        self.cues = cues if isinstance(cues, list) else []
                        self._notes = {}
                        self.selected_cue_indices.clear()
                        self._refresh_table()
                        self._refresh_preview_overlay()
                        self.status.set(f"{provider} 已根据视频画面生成 {len(self.cues)} 条内容字幕，可编辑后配音或导出。")
                elif kind == "visual_caption_error":
                    generation, message = value
                    if generation == self.visual_caption_generation:
                        self.recognize_button.configure(state="normal", text="AI 生成内容字幕")
                        self.status.set("AI 内容字幕未生成；请检查视觉模型、密钥或网络后重试。")
                        messagebox.showwarning("AI 内容字幕未生成", str(message))
                elif kind == "subtitle_removed":
                    self.status.set("已生成去除软字幕轨的新视频，正在重新导入。")
                    self._load_video(Path(value))
                elif kind == "subtitle_remove_error":
                    self.status.set("删除原视频字幕失败。")
                    messagebox.showerror("删除原视频字幕失败", str(value))
                elif kind == "error":
                    self.render_active = False
                    self.render_button.configure(state="normal")
                    self.status.set("生成失败")
                    self._close_render_progress()
                    messagebox.showerror("生成失败", value)
                    if self.close_after_render:
                        self.after(0, self._finish_close)
                elif kind == "cancelled":
                    self.render_active = False
                    self.render_button.configure(state="normal")
                    self.status.set("已取消生成，临时文件已清理。")
                    self._close_render_progress()
                    if self.close_after_render:
                        self.after(0, self._finish_close)
                elif kind == "done":
                    self.render_active = False
                    self.render_button.configure(state="normal")
                    self.render_percent.set(100)
                    self.render_percent_text.set("生成进度 100%")
                    self.status.set("视频已生成。")
                    self._close_render_progress()
                    if self.close_after_render:
                        self.after(0, self._finish_close)
                    else:
                        messagebox.showinfo("完成", f"已生成：\n{value}")
        except Empty:
            pass
        self.after(100, self._poll_jobs)


if __name__ == "__main__":
    App().mainloop()
