"""Prepare pinned MeloTTS model assets for source runs and Windows packaging."""
import hashlib
import os
from pathlib import Path
import shutil
import tempfile
from urllib.request import urlopen

MODEL_URL = "https://huggingface.co/csukuangfj/vits-melo-tts-zh_en/resolve/a0d5c6a264c0ef92d70d8661d8cc502d79627cd6/"
FILES = {
    "date.fst": "eb8aa079ae3cb81d8f4404992f39d61a0cb990947512b5b8d1e54d1f6980e718",
    "lexicon.txt": "7236884b02435ac5d10cf69b4be40a61b45aa676b5300f0e412f185748fee528",
    "LICENSE": "88a50e5a02bbc2a5c2f084dc19da751aa97b1690f5fda76cd8005c8634d1ca70",
    "model.int8.onnx": "f085f5079e05f039b800aeb542f5253c26a303211b0c6465d0d9387977855a63",
    "number.fst": "743f402181fcfebf76cc2f0546b71fa26476e626fbe4e460fb7b4c3a7a8bd5bd",
    "phone.fst": "1ac2b6fa56b1442320c4de7db08353bab8963a2b57f365eebcdd3a2d3562f8d7",
    "tokens.txt": "d18664a7e12bd7ea1022ddaf951e534e136815016c5a809d6b64156bffb4369d",
}


def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def prepare():
    directory = Path(__file__).resolve().parents[1] / "build" / "melo-zh-en"
    directory.mkdir(parents=True, exist_ok=True)
    for name, digest in FILES.items():
        dest = directory / name
        if dest.is_file() and checksum(dest) == digest:
            continue
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
            temp = Path(stream.name)
        try:
            with urlopen(MODEL_URL + name, timeout=90) as source, temp.open("wb") as target:
                shutil.copyfileobj(source, target)
            if checksum(temp) != digest:
                raise ValueError(f"Checksum mismatch: {name}")
            os.replace(temp, dest)
        finally:
            temp.unlink(missing_ok=True)


if __name__ == "__main__":
    prepare()
