"""Generate the minimal "画外声" application icon."""

from pathlib import Path

from PIL import Image, ImageDraw


SIZE = 256
canvas = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
draw = ImageDraw.Draw(canvas)

# Calm navy tile with a simple cyan sound-wave mark.
draw.rounded_rectangle((16, 16, 240, 240), radius=54, fill="#10233B")
draw.rounded_rectangle((24, 24, 232, 232), radius=46, outline="#285176", width=5)
for x, top, bottom in ((75, 95, 161), (111, 63, 193), (147, 82, 174)):
    draw.rounded_rectangle((x, top, x + 26, bottom), radius=13, fill="#46D5D0")
draw.ellipse((112, 207, 144, 239), fill="#F4C96B")

target = Path(__file__).resolve().parents[1] / "assets" / "app.ico"
target.parent.mkdir(parents=True, exist_ok=True)
canvas.save(target, format="ICO", sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)])
print(target)
