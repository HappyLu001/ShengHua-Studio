"""In-process Chinese/English MeloTTS inference on CPU."""
from pathlib import Path
import os
import shutil
import tempfile
import sys
import threading
import wave

_lock = threading.Lock()
_engine = None


def _load_engine():
    import sherpa_onnx

    root = (Path(sys._MEIPASS) / "melo-zh-en" if getattr(sys, "frozen", False)
            else Path(__file__).resolve().parent / "build" / "melo-zh-en")
    if not (root / "model.int8.onnx").is_file():
        raise ValueError("缺少离线配音模型。源码版请运行 python tools/prepare_tts_model.py；桌面版请重新解压完整发布包。")
    vits = sherpa_onnx.OfflineTtsVitsModelConfig(
        model=str(root / "model.int8.onnx"), tokens=str(root / "tokens.txt"),
        lexicon=str(root / "lexicon.txt"))
    model = sherpa_onnx.OfflineTtsModelConfig(vits=vits, num_threads=2, provider="cpu")
    files = [root / name for name in ("date.fst", "number.fst", "phone.fst")]
    # OpenFst on Windows uses narrow filenames. Prefer relative ASCII paths,
    # otherwise stage just the three small rule files during engine creation.
    def load(paths):
        return sherpa_onnx.OfflineTts(sherpa_onnx.OfflineTtsConfig(
            model=model, rule_fsts=",".join(map(str, paths))))

    if sys.platform != "win32" or all(str(p).isascii() and "," not in str(p) for p in files):
        return load(files)
    try:
        relative = [os.path.relpath(p) for p in files]
    except ValueError:  # Working directory is on a different drive.
        relative = []
    if relative and all(p.isascii() and "," not in p for p in relative):
        return load(relative)
    with tempfile.TemporaryDirectory(prefix="shenghua_fst_") as folder:
        import ctypes
        from ctypes import wintypes
        short_path = ctypes.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
        short_path.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
        short_path.restype = wintypes.DWORD
        prefix = folder
        if not prefix.isascii() or "," in prefix:
            buf = ctypes.create_unicode_buffer(32768)
            if 0 < short_path(folder, buf, len(buf)) < len(buf):
                prefix = buf.value
        if not prefix.isascii() or "," in prefix:
            raise ValueError("离线语音规则需要英文临时目录，请将 TEMP 设置为英文路径后重启。")
        for p in files:
            shutil.copyfile(p, Path(folder) / p.name)
        return load([Path(prefix) / p.name for p in files])



def prepare():
    global _engine
    with _lock:
        if _engine is None:
            _engine = _load_engine()


def synthesize(text, target):
    import numpy as np

    prepare()
    with _lock:
        audio = _engine.generate(text, sid=0, speed=1.0)
    samples = np.asarray(audio.samples, dtype=np.float32)
    if not samples.size or not np.any(samples):
        raise ValueError("本地模型没有生成有效语音，请检查台词或设置单句读音。")
    with wave.open(str(target), "wb") as stream:
        stream.setparams((1, 2, audio.sample_rate, 0, "NONE", "not compressed"))
        stream.writeframes((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())
