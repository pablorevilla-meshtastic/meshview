"""Site colour themes from config.ini.

Meshview's look comes from the --mesh-* custom properties in templates/theme-styles.html,
each with a light and a dark value. A site owner can recolour the whole modern frontend
with one setting:

    [theme]
    brand = #c5410d

Every other colour is derived from the brand colour: the header and buttons use it, links
use a shade of it that stays readable on the page background, and the page, panel,
border and highlight tints lean slightly towards it. Any single variable can be pinned
instead of derived, by its name without the --mesh- prefix, in [theme] for light mode and
[theme_dark] for dark mode:

    [theme_dark]
    brand = #e2531f
    page = #1e2129

Values must be hex colours (#rgb or #rrggbb). Anything else is ignored with a warning, so
a setting can never inject CSS. Without a [theme] brand and with no pinned variables, the
stock palette is used unchanged.
"""

import logging
import re
from collections.abc import Mapping

logger = logging.getLogger(__name__)

HEX_RE = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})")

# The variables theme-styles.html defines, in its order; --mesh-primary-rgb follows primary.
VARIABLES = (
    "primary",
    "primary-dark",
    "brand",
    "brand-deep",
    "surface",
    "text",
    "soft",
    "hover",
    "border",
    "page",
    "stripe",
    "muted",
    "chat-stripe",
    "pulse-soft",
    "pulse-peak",
    "pulse-mid",
)

# WCAG AA for normal text.
MIN_CONTRAST = 4.5

WHITE = (255, 255, 255)
BLACK = (0, 0, 0)

RGB = tuple[int, int, int]


def parse_hex(value: str) -> RGB | None:
    """Return (r, g, b) for #rgb or #rrggbb, or None for anything else."""
    value = value.strip()
    if not HEX_RE.fullmatch(value):
        return None
    digits = value[1:]
    if len(digits) == 3:
        digits = "".join(ch * 2 for ch in digits)
    return tuple(int(digits[i : i + 2], 16) for i in (0, 2, 4))


def to_hex(color: RGB) -> str:
    return "#{:02x}{:02x}{:02x}".format(*color)


def mix(color: RGB, other: RGB, amount: float) -> RGB:
    """`amount` of `color` and the rest of `other`, like CSS color-mix() in sRGB."""
    return tuple(round(c * amount + o * (1 - amount)) for c, o in zip(color, other, strict=True))


def luminance(color: RGB) -> float:
    """WCAG relative luminance."""

    def channel(value: int) -> float:
        c = value / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (channel(v) for v in color)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: RGB, b: RGB) -> float:
    """WCAG contrast ratio between two colours, 1 to 21."""
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def readable_on(color: RGB, background: RGB, toward: RGB) -> RGB:
    """Move `color` toward black or white just far enough to read on `background`."""
    for step in range(21):
        candidate = mix(color, toward, 1 - step / 20)
        if contrast(candidate, background) >= MIN_CONTRAST:
            return candidate
    return toward


def derive_light(brand: RGB) -> dict[str, RGB]:
    """Light-mode palette from one brand colour. Proportions follow the stock blue."""
    surface = WHITE
    primary = readable_on(brand, surface, BLACK)
    return {
        "primary": primary,
        "primary-dark": mix(primary, BLACK, 0.7),
        "brand": brand,
        "brand-deep": mix(brand, BLACK, 0.7),
        "surface": surface,
        "text": mix(brand, (0x22, 0x28, 0x31), 0.08),
        "soft": mix(brand, WHITE, 0.10),
        "hover": mix(brand, WHITE, 0.16),
        "border": mix(brand, (0xDF, 0xE3, 0xE8), 0.10),
        "page": mix(brand, WHITE, 0.04),
        "stripe": mix(brand, WHITE, 0.03),
        "muted": mix(brand, (0x55, 0x5D, 0x68), 0.10),
        "chat-stripe": mix(brand, WHITE, 0.07),
        "pulse-soft": mix(brand, WHITE, 0.07),
        "pulse-peak": mix(brand, WHITE, 0.25),
        "pulse-mid": mix(brand, WHITE, 0.14),
    }


def derive_dark(brand: RGB, header: RGB) -> dict[str, RGB]:
    """Dark-mode palette: near-neutral surfaces leaning to the brand, a light link shade."""
    base = (0x16, 0x1B, 0x22)
    surface = mix(brand, base, 0.10)
    primary = readable_on(mix(brand, WHITE, 0.55), surface, WHITE)
    return {
        "primary": primary,
        "primary-dark": mix(primary, WHITE, 0.6),
        "brand": header,
        "brand-deep": mix(header, BLACK, 0.7),
        "surface": surface,
        "text": mix(brand, (0xE8, 0xEB, 0xEF), 0.06),
        "soft": mix(brand, base, 0.22),
        "hover": mix(brand, base, 0.32),
        "border": mix(brand, (0x2A, 0x31, 0x3B), 0.18),
        "page": mix(brand, (0x0E, 0x12, 0x17), 0.07),
        "stripe": mix(brand, base, 0.16),
        "muted": mix(brand, (0xA7, 0xAF, 0xBA), 0.08),
        "chat-stripe": mix(brand, base, 0.18),
        "pulse-soft": mix(brand, base, 0.22),
        "pulse-peak": mix(brand, base, 0.45),
        "pulse-mid": mix(brand, base, 0.32),
    }


def _read_section(section: Mapping[str, str], name: str) -> dict[str, RGB]:
    """Valid colour settings of one config section; everything else is reported."""
    colors = {}
    for key, value in section.items():
        if key not in VARIABLES:
            logger.warning("Unknown [%s] key %r; this setting is ignored.", name, key)
            continue
        color = parse_hex(value)
        if color is None:
            logger.warning(
                "[%s] %s must be a hex colour such as #c5410d; this setting is ignored.",
                name,
                key,
            )
            continue
        colors[key] = color
    return colors


def _block(selector: str, palette: Mapping[str, RGB]) -> str:
    lines = [f"--mesh-{name}:{to_hex(palette[name])};" for name in VARIABLES]
    primary, hover = palette["primary"], palette["primary-dark"]
    lines += [
        "--mesh-primary-rgb:{},{},{};".format(*primary),
        # Bootstrap reads these directly; base.html sets them from the stock values.
        "--bs-link-color:var(--mesh-primary);",
        "--bs-link-color-rgb:var(--mesh-primary-rgb);",
        "--bs-link-hover-color:var(--mesh-primary-dark);",
        "--bs-link-hover-color-rgb:{},{},{};".format(*hover),
    ]
    return selector + " {\n    " + "\n    ".join(lines) + "\n}"


def theme_css(light_section: Mapping[str, str], dark_section: Mapping[str, str]) -> str:
    """CSS overriding the stock palette, or "" when the site keeps the stock colours."""
    light = _read_section(light_section, "theme")
    dark = _read_section(dark_section, "theme_dark")
    if not light and not dark:
        return ""
    if "brand" not in light:
        logger.warning(
            "[theme] has no brand colour; pinned colours apply over the stock blue (#245ea8)."
        )
    brand = light.get("brand", (0x24, 0x5E, 0xA8))
    header_dark = dark.get("brand", mix(brand, BLACK, 0.7))

    light_palette = derive_light(brand) | light
    dark_palette = derive_dark(brand, header_dark) | dark

    for mode, palette in (("light", light_palette), ("dark", dark_palette)):
        ratio = contrast(WHITE, palette["brand"])
        if ratio < MIN_CONTRAST:
            logger.warning(
                "Theme brand colour %s gives the white header text a contrast of %.1f:1 in "
                "%s mode (%.1f:1 or more is easier to read); consider a darker colour.",
                to_hex(palette["brand"]),
                ratio,
                mode,
                MIN_CONTRAST,
            )

    return "\n".join(
        [
            _block(":root", light_palette),
            _block('[data-bs-theme="dark"]', dark_palette),
        ]
    )
