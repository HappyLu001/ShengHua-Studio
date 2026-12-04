"""In-process Chinese/English MeloTTS inference on CPU."""
from pathlib import Path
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
    rules = ",".join(str(root / name) for name in ("date.fst", "number.fst", "phone.fst"))
    return sherpa_onnx.OfflineTts(sherpa_onnx.OfflineTtsConfig(model=model, rule_fsts=rules))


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
