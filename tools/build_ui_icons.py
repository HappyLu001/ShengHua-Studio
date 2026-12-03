"""Download and rasterize the pinned Lucide icons used by the desktop UI.

The application ships PNGs so it has no SVG renderer at runtime.  This helper
is intentionally build-time only and uses an installed Chromium browser to
preserve the original vector geometry and transparent background.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ICON_DIR = ROOT / "assets" / "icons"
LICENSE_DIR = ROOT / "packaging" / "licenses"
LUCIDE_COMMIT = "66d8f9fc394b8530377e5f6112f0b8908ba01280"
RAW_ROOT = f"https://raw.githubusercontent.com/lucide-icons/lucide/{LUCIDE_COMMIT}"

ICONS = (
    "audio-lines",
    "captions",
    "circle-question-mark",
    "cloud-upload",
    "file-plus",
    "file-up",
    "file-video-camera",
    "folder",
    "folder-open",
    "headphones",
    "info",
    "maximize-2",
    "mic",
    "music-2",
    "pause",
    "play",
    "save",
    "settings-2",
    "skip-back",
    "skip-forward",
    "sparkles",
    "trash",
    "upload",
    "video",
    "volume-2",
)

TONES = {
    "primary": "#F8FBFF",
    "muted": "#9EB3C7",
    "accent": "#59B2FF",
    "danger": "#FFB4C3",
}


def _browser() -> Path:
    candidates = (
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise RuntimeError("未找到可用于生成 PNG 图标的 Chrome 或 Edge。")


def _download(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "ShengHua-icon-builder"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read().decode("utf-8")


def main() -> None:
    browser = _browser()
    ICON_DIR.mkdir(parents=True, exist_ok=True)
    LICENSE_DIR.mkdir(parents=True, exist_ok=True)

    license_text = _download(f"{RAW_ROOT}/LICENSE")
    (LICENSE_DIR / "lucide-LICENSE.txt").write_text(license_text, encoding="utf-8")

    cells: list[tuple[str, str, str]] = []
    for name in ICONS:
        source = _download(f"{RAW_ROOT}/icons/{name}.svg")
        source = re.sub(r'width="24"', 'width="64"', source, count=1)
        source = re.sub(r'height="24"', 'height="64"', source, count=1)
        for tone, color in TONES.items():
            cells.append((name, tone, source.replace("currentColor", color)))

    with tempfile.TemporaryDirectory(prefix="shenghua-icons-") as temp_value:
        temp_dir = Path(temp_value)
        profile_dir = temp_dir / "browser-profile"
        html_path = temp_dir / "icons.html"
        sprite_path = temp_dir / "icons.png"
        html = (
            "<!doctype html><style>html,body{margin:0;background:transparent;}"
            "body{display:grid;grid-template-columns:repeat(4,64px);width:256px;}"
            ".cell{width:64px;height:64px;overflow:hidden}</style>"
            + "".join(f'<div class="cell">{svg}</div>' for _, _, svg in cells)
        )
        html_path.write_text(html, encoding="utf-8")
        command = [
            str(browser),
            "--headless=new",
            "--disable-gpu",
            "--hide-scrollbars",
            "--default-background-color=00000000",
            f"--window-size=256,{len(ICONS) * 64}",
            f"--user-data-dir={profile_dir}",
            f"--screenshot={sprite_path}",
            html_path.as_uri(),
        ]
        result = subprocess.run(command, capture_output=True, text=True, timeout=45)
        if result.returncode != 0 or not sprite_path.is_file():
            raise RuntimeError(f"生成图标精灵图失败：{result.stderr.strip()}")

        from PIL import Image

        sprite = Image.open(sprite_path).convert("RGBA")
        for index, (name, tone, _) in enumerate(cells):
            column, row = index % 4, index // 4
            icon = sprite.crop((column * 64, row * 64, column * 64 + 64, row * 64 + 64))
            icon.save(ICON_DIR / f"{name}-{tone}.png", optimize=True)

    print(f"已生成 {len(ICONS) * len(TONES)} 个图标：{ICON_DIR}")


if __name__ == "__main__":
    main()
