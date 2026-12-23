"""구글 드라이브 로고(2026 아이콘)를 터미널 픽셀(반 칸 블록)로 그린다.

assets/drive.png는 ~/rclone/gdrive_2026.ico의 256px 이미지를 여백 없이 잘라 둔 것이다.
"""

from __future__ import annotations

from functools import lru_cache
from importlib.resources import files

from PIL import Image
from rich_pixels import HalfcellRenderer, Pixels


def render_image(width: int) -> Image.Image:
    """가로 width 픽셀짜리 로고 이미지 (투명 배경)."""
    with files("rcm").joinpath("assets/drive.png").open("rb") as f:
        src = Image.open(f).convert("RGBA")
    height = round(width * src.height / src.width)
    # 투명한 테두리 색이 번지지 않게 알파를 곱한 상태(RGBa)로 줄인다.
    small = src.convert("RGBa").resize((width, height), Image.Resampling.LANCZOS).convert("RGBA")
    # 터미널 블록은 반투명을 못 그리므로 절반쯤 찬 픽셀만 남긴다.
    small.putalpha(small.getchannel("A").point(lambda a: 255 if a >= 110 else 0))
    return small


@lru_cache(maxsize=4)
def drive_logo(width: int = 26) -> Pixels:
    """가로 width 칸, 세로 약 width/2 줄짜리 로고."""
    return Pixels.from_image(render_image(width), renderer=HalfcellRenderer())
