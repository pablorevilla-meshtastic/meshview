"""Site colour themes: one brand colour recolours the modern frontend safely."""

import logging
import re

import pytest

from meshview import theme


def block(css, selector):
    match = re.search(re.escape(selector) + r" \{(.*?)\}", css, re.S)
    assert match, selector
    return dict(re.findall(r"(--[\w-]+):([^;]+);", match.group(1)))


def test_no_theme_keeps_stock_palette():
    assert theme.theme_css({}, {}) == ""


def test_brand_derives_every_variable_for_both_modes():
    css = theme.theme_css({"brand": "#c5410d"}, {})
    for selector in (":root", '[data-bs-theme="dark"]'):
        values = block(css, selector)
        for name in theme.VARIABLES:
            assert re.fullmatch(r"#[0-9a-f]{6}", values[f"--mesh-{name}"]), name
        assert re.fullmatch(r"\d+,\d+,\d+", values["--mesh-primary-rgb"])
    assert block(css, ":root")["--mesh-brand"] == "#c5410d"


@pytest.mark.parametrize("brand", ["#c5410d", "#ffd400", "#245ea8", "#0b6e4f", "#7a1fa2"])
def test_derived_links_are_readable_in_both_modes(brand):
    css = theme.theme_css({"brand": brand}, {})
    for selector in (":root", '[data-bs-theme="dark"]'):
        values = block(css, selector)
        primary = theme.parse_hex(values["--mesh-primary"])
        surface = theme.parse_hex(values["--mesh-surface"])
        assert theme.contrast(primary, surface) >= theme.MIN_CONTRAST, (brand, selector)


def test_pinned_variables_win_over_derived_ones():
    css = theme.theme_css({"brand": "#c5410d", "page": "#fff"}, {"page": "#1e2129"})
    assert block(css, ":root")["--mesh-page"] == "#ffffff"
    assert block(css, '[data-bs-theme="dark"]')["--mesh-page"] == "#1e2129"


def test_dark_brand_can_differ_from_light():
    css = theme.theme_css({"brand": "#c5410d"}, {"brand": "#e2531f"})
    assert block(css, '[data-bs-theme="dark"]')["--mesh-brand"] == "#e2531f"


@pytest.mark.parametrize(
    "value",
    [
        "red",
        "#c5410d;} body{display:none",
        "</style><script>alert(1)</script>",
        "url(https://example.com/x)",
        "#12345",
        "",
    ],
)
def test_values_other_than_hex_colours_are_ignored(caplog, value):
    with caplog.at_level(logging.WARNING, logger="meshview.theme"):
        css = theme.theme_css({"brand": "#c5410d", "page": value}, {})
    assert "--mesh-page:" in css
    for fragment in ("display", "script", "url(", "red", "}body", "#12345;"):
        assert fragment not in css.replace(" ", "")
    assert "page must be a hex colour" in caplog.text
    # The rejected value itself is not logged (short ones like "red" occur in plain words).
    assert len(value) < 6 or value not in caplog.text


def test_unknown_keys_warn(caplog):
    with caplog.at_level(logging.WARNING, logger="meshview.theme"):
        theme.theme_css({"brand": "#c5410d", "accent": "#ffaa00"}, {})
    assert "Unknown [theme] key 'accent'" in caplog.text


def test_light_brand_warns_about_header_contrast(caplog):
    with caplog.at_level(logging.WARNING, logger="meshview.theme"):
        theme.theme_css({"brand": "#ffd400"}, {})
    assert "contrast" in caplog.text
    assert "light mode" in caplog.text


def test_short_hex_is_expanded():
    assert theme.parse_hex("#c41") == (0xCC, 0x44, 0x11)
    assert theme.to_hex(theme.parse_hex("#C5410D")) == "#c5410d"
