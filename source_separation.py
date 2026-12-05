"""Separate the background stem using the bundled two-stem Spleeter model."""
from pathlib import Path
import wave


def extract_accompaniment(source, target, progress):
    import numpy as np
    import sherpa_onnx as sherpa

    models = Path(__file__).resolve().parent / "assets" / "spleeter"
    config = sherpa.OfflineSourceSeparationConfig(
        model=sherpa.OfflineSourceSeparationModelConfig(
            spleeter=sherpa.OfflineSourceSeparationSpleeterModelConfig(
                vocals=str(models / "vocals.fp16.onnx"),
                accompaniment=str(models / "accompaniment.fp16.onnx"),
            ),
            num_threads=2,
        )
    )
    progress("正在加载本地人声分离模型", 0)
    if not config.validate():
        raise ValueError("人声分离模型缺失或损坏，请重新安装画外声。")
    engine = sherpa.OfflineSourceSeparation(config)
    with wave.open(str(source), "rb") as reader, wave.open(str(target), "wb") as writer:
        rate = reader.getframerate()
        total = reader.getnframes()
        writer.setparams(reader.getparams())
        # Include context on either side of each block, then keep only its centre.
        for start in range(0, total, rate * 15):
            end = min(total, start + rate * 15)
            left = max(0, start - rate)
            right = min(total, end + rate)
            reader.setpos(left)
            data = reader.readframes(right - left)
            samples = np.frombuffer(data, dtype="<i2").reshape(-1, 2).T.astype("float32") / 32768
            if right == total:
                # Spleeter rounds down to its analysis hop. Protect the last frame.
                samples = np.pad(samples, ((0, 0), (0, rate)))
            output = engine.process(rate, np.ascontiguousarray(samples))
            stem = output.stems[1].data[:, start-left:end-left]
            if stem.shape != (2, end-start):
                raise ValueError("分离音轨长度异常，请重试。")
            pcm = np.clip(stem.T * 32768, -32768, 32767).astype("<i2")
            writer.writeframes(pcm.tobytes())
            progress("正在分离人声与背景音", 100 * end / total)
