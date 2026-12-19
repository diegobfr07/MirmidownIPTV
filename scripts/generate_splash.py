"""Gera assets/splash_mirmidown.png (480x340 RGB opaco) na identidade Roxo & Preto para o Splash nativo PyInstaller."""

from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
LOGO_PATH = ASSETS / "logo_mirmidown.png"
SPLASH_PATH = ASSETS / "splash_mirmidown.png"

SPLASH_SIZE = (480, 340)


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        [
            "C:/Windows/Fonts/segoeuib.ttf",
            "C:/Windows/Fonts/segoeui.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
        ]
        if bold
        else [
            "C:/Windows/Fonts/segoeui.ttf",
            "C:/Windows/Fonts/arial.ttf",
        ]
    )
    for path in candidates:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                pass
    return ImageFont.load_default()


def generate_splash(logo_path: Path = LOGO_PATH, output_path: Path = SPLASH_PATH) -> Path:
    w, h = SPLASH_SIZE
    canvas = Image.new("RGBA", (w, h), (7, 5, 10, 255))
    draw = ImageDraw.Draw(canvas)

    # Halo radial roxo/violeta suave no centro
    cx, cy = w // 2, 128
    for r in range(185, 0, -4):
        ratio = 1.0 - (r / 185.0)
        alpha = int(38 * (ratio ** 1.8))
        if alpha <= 0:
            continue
        halo = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        hd = ImageDraw.Draw(halo)
        hd.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(124, 58, 237, alpha))
        canvas = Image.alpha_composite(canvas, halo)
    draw = ImageDraw.Draw(canvas)

    # Borda dupla elegante Roxo (#A855F7) e Violeta (#6D28D9)
    draw.rectangle((0, 0, w - 1, h - 1), outline=(168, 85, 247, 255), width=2)
    draw.rectangle((5, 5, w - 6, h - 6), outline=(109, 40, 217, 220), width=2)

    # Logotipo original centralizado mantendo cores originais
    if logo_path.exists():
        with Image.open(logo_path) as logo_raw:
            logo = logo_raw.convert("RGBA")
            bbox = logo.getbbox()
            if bbox:
                logo = logo.crop(bbox)
            logo.thumbnail((196, 188), Image.Resampling.LANCZOS)
            lx = (w - logo.width) // 2
            ly = 24 + (188 - logo.height) // 2
            canvas.alpha_composite(logo, (lx, ly))

    # Linha divisoria roxa
    draw.line((32, 236, w - 32, 236), fill=(168, 85, 247, 175), width=2)

    # Texto superior da barra de progresso
    font_title = _load_font(13, bold=True)
    font_sub = _load_font(11, bold=False)
    draw.text((32, 248), "MIRMIDOWN IPTV 2.0", fill=(233, 213, 255, 255), font=font_title)
    draw.text((32, 268), "Preparando ambiente portátil...", fill=(196, 181, 217, 255), font=font_sub)

    # Trilha da barra de progresso em degrade roxo
    bar_x1, bar_y1, bar_x2, bar_y2 = 32, 294, w - 32, 306
    draw.rectangle((bar_x1, bar_y1, bar_x2, bar_y2), fill=(18, 12, 28, 255), outline=(168, 85, 247, 160), width=1)
    fill_w = int((bar_x2 - bar_x1 - 4) * 0.28)
    for dx in range(fill_w):
        t = dx / max(1, fill_w - 1)
        r_c = int(91 + (168 - 91) * t)
        g_c = int(33 + (85 - 33) * t)
        b_c = int(182 + (247 - 182) * t)
        draw.line((bar_x1 + 2 + dx, bar_y1 + 2, bar_x1 + 2 + dx, bar_y2 - 2), fill=(r_c, g_c, b_c, 255))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(output_path, format="PNG", optimize=True)
    return output_path


if __name__ == "__main__":
    out = generate_splash()
    print(f"Splash gerado em: {out}")
