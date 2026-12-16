"""
Sixel graphics generation module for GUI demo.

Sixel encodes 6 vertical pixels per character. Each character value is 63 + bitmask,
where bit 0 = top pixel, bit 5 = bottom pixel.

Also supports the iTerm2 inline image protocol and the Kitty graphics protocol
(Kitty, Ghostty and Ghostty-based terminals such as Herdr), which are faster than sixel.

Provides GUI-oriented color palette and drawing primitives for interactive components.
"""

import base64
import io
import os
import zlib
from typing import List, Tuple, Dict, Optional
from pathlib import Path

try:
    from PIL import Image
    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False

# Detect if running in iTerm2 (check TERM_PROGRAM environment variable)
IS_ITERM2 = os.environ.get('TERM_PROGRAM', '').lower() == 'iterm.app'

# Kitty graphics protocol: Kitty, Ghostty, and terminals built on Ghostty (Herdr)
_TERM_PROGRAM = os.environ.get('TERM_PROGRAM', '').lower()
IS_KITTY = (
    not IS_ITERM2
    and (_TERM_PROGRAM in ('kitty', 'ghostty') or 'KITTY_WINDOW_ID' in os.environ)
)

# Native protocols are fast enough for 2x UI scaling and synchronous rendering
IS_NATIVE_IMAGE_PROTOCOL = IS_ITERM2 or IS_KITTY

# Kitty graphics escape sequences: ESC _ G <keys> ; <base64 payload> ESC \\
KITTY_IMAGE_START = "\x1b_G"
KITTY_IMAGE_END = "\x1b\\"
KITTY_CHUNK_SIZE = 4096  # Max base64 bytes per escape sequence, per the protocol

# Synchronized output (DEC mode 2026): the terminal holds repaints until the end marker
SYNC_BEGIN = "\x1b[?2026h"
SYNC_END = "\x1b[?2026l"

# iTerm2 inline image protocol escape sequences
# Format: ESC ] 1337 ; File = [args] : base64data BEL
ITERM2_IMAGE_START = "\x1b]1337;File=inline=1:"
ITERM2_IMAGE_END = "\x07"  # BEL character

# Sixel escape sequences
SIXEL_START = "\x1bPq"
SIXEL_END = "\x1b\\"
SIXEL_NEWLINE = "-"
SIXEL_CARRIAGE_RETURN = "$"

# GUI-focused color palette
COLORS = {
    # Base colors
    "background": (35, 35, 40),           # Dark background
    "window_bg": (50, 50, 55),            # Window background
    "window_border": (80, 80, 90),        # Window border
    "window_title_bg": (60, 60, 70),      # Title bar background
    "window_title_active": (70, 120, 180),  # Active window title

    # Text colors
    "text": (220, 220, 220),              # Primary text
    "text_dim": (140, 140, 150),          # Secondary text
    "text_disabled": (100, 100, 110),     # Disabled text
    "text_highlight": (255, 255, 255),    # Highlighted text

    # Interactive elements
    "button_bg": (70, 70, 80),            # Button background
    "button_hover": (90, 90, 100),        # Button hover state
    "button_pressed": (50, 50, 60),       # Button pressed state
    "button_border": (100, 100, 110),     # Button border

    # Accent colors
    "accent": (70, 130, 200),             # Primary accent (blue)
    "accent_hover": (90, 150, 220),       # Accent hover
    "accent_pressed": (50, 110, 180),     # Accent pressed

    # Checkbox/Radio
    "checkbox_bg": (60, 60, 70),          # Unchecked background
    "checkbox_checked": (70, 140, 210),   # Checked state
    "checkbox_border": (120, 120, 130),   # Checkbox border

    # Input fields
    "input_bg": (45, 45, 50),             # Input background
    "input_border": (90, 90, 100),        # Input border
    "input_focus": (70, 130, 200),        # Focused border
    "input_cursor": (255, 255, 255),      # Text cursor

    # Slider
    "slider_track": (60, 60, 70),         # Slider track
    "slider_fill": (70, 140, 210),        # Filled portion
    "slider_thumb": (180, 180, 190),      # Slider thumb
    "slider_thumb_hover": (210, 210, 220),

    # Progress bar
    "progress_bg": (50, 50, 60),          # Progress background
    "progress_fill": (70, 180, 120),      # Progress fill (green)
    "progress_fill_warning": (220, 160, 60),  # Warning (yellow)
    "progress_fill_error": (200, 70, 70),     # Error (red)

    # List/Dropdown
    "list_bg": (50, 50, 55),              # List background
    "list_item_hover": (70, 70, 80),      # Hovered item
    "list_item_selected": (60, 100, 150), # Selected item
    "list_border": (90, 90, 100),         # List border

    # Status colors
    "success": (70, 180, 120),            # Success green
    "warning": (220, 160, 60),            # Warning yellow
    "error": (200, 70, 70),               # Error red
    "info": (70, 140, 210),               # Info blue
}

COLOR_INDICES = {name: idx for idx, name in enumerate(COLORS.keys())}

# Dynamic image colors - maps RGB tuples to color indices
# These are colors extracted from loaded images that extend the palette
_IMAGE_COLORS: Dict[Tuple[int, int, int], int] = {}
_NEXT_IMAGE_COLOR_INDEX = len(COLORS)


def register_image_colors(colors: List[Tuple[int, int, int]]) -> Dict[Tuple[int, int, int], int]:
    """
    Register image colors in the dynamic palette.

    Args:
        colors: List of RGB tuples to register

    Returns:
        Dictionary mapping RGB tuples to their palette indices
    """
    global _NEXT_IMAGE_COLOR_INDEX, _ITERM2_COLOR_TABLE

    color_map = {}
    new_colors_added = False
    for rgb in colors:
        if rgb in _IMAGE_COLORS:
            color_map[rgb] = _IMAGE_COLORS[rgb]
        else:
            _IMAGE_COLORS[rgb] = _NEXT_IMAGE_COLOR_INDEX
            color_map[rgb] = _NEXT_IMAGE_COLOR_INDEX
            _NEXT_IMAGE_COLOR_INDEX += 1
            new_colors_added = True

    # Invalidate iTerm2 color cache if new colors were added
    if new_colors_added:
        _ITERM2_COLOR_TABLE = None

    return color_map


def get_image_color_index(rgb: Tuple[int, int, int]) -> Optional[int]:
    """Get the palette index for a registered image color."""
    return _IMAGE_COLORS.get(rgb)


def clear_image_colors() -> None:
    """Clear all registered image colors (useful for testing)."""
    global _NEXT_IMAGE_COLOR_INDEX
    _IMAGE_COLORS.clear()
    _NEXT_IMAGE_COLOR_INDEX = len(COLORS)


# Simple 5x7 bitmap font
FONT = {
    ' ': [0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b00000],
    '0': [0b01110, 0b10001, 0b10011, 0b10101, 0b11001, 0b10001, 0b01110],
    '1': [0b00100, 0b01100, 0b00100, 0b00100, 0b00100, 0b00100, 0b01110],
    '2': [0b01110, 0b10001, 0b00001, 0b00110, 0b01000, 0b10000, 0b11111],
    '3': [0b01110, 0b10001, 0b00001, 0b00110, 0b00001, 0b10001, 0b01110],
    '4': [0b00010, 0b00110, 0b01010, 0b10010, 0b11111, 0b00010, 0b00010],
    '5': [0b11111, 0b10000, 0b11110, 0b00001, 0b00001, 0b10001, 0b01110],
    '6': [0b00110, 0b01000, 0b10000, 0b11110, 0b10001, 0b10001, 0b01110],
    '7': [0b11111, 0b00001, 0b00010, 0b00100, 0b01000, 0b01000, 0b01000],
    '8': [0b01110, 0b10001, 0b10001, 0b01110, 0b10001, 0b10001, 0b01110],
    '9': [0b01110, 0b10001, 0b10001, 0b01111, 0b00001, 0b00010, 0b01100],
    'A': [0b01110, 0b10001, 0b10001, 0b11111, 0b10001, 0b10001, 0b10001],
    'B': [0b11110, 0b10001, 0b10001, 0b11110, 0b10001, 0b10001, 0b11110],
    'C': [0b01110, 0b10001, 0b10000, 0b10000, 0b10000, 0b10001, 0b01110],
    'D': [0b11110, 0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b11110],
    'E': [0b11111, 0b10000, 0b10000, 0b11110, 0b10000, 0b10000, 0b11111],
    'F': [0b11111, 0b10000, 0b10000, 0b11110, 0b10000, 0b10000, 0b10000],
    'G': [0b01110, 0b10001, 0b10000, 0b10111, 0b10001, 0b10001, 0b01110],
    'H': [0b10001, 0b10001, 0b10001, 0b11111, 0b10001, 0b10001, 0b10001],
    'I': [0b01110, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100, 0b01110],
    'J': [0b00111, 0b00010, 0b00010, 0b00010, 0b00010, 0b10010, 0b01100],
    'K': [0b10001, 0b10010, 0b10100, 0b11000, 0b10100, 0b10010, 0b10001],
    'L': [0b10000, 0b10000, 0b10000, 0b10000, 0b10000, 0b10000, 0b11111],
    'M': [0b10001, 0b11011, 0b10101, 0b10101, 0b10001, 0b10001, 0b10001],
    'N': [0b10001, 0b11001, 0b10101, 0b10011, 0b10001, 0b10001, 0b10001],
    'O': [0b01110, 0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b01110],
    'P': [0b11110, 0b10001, 0b10001, 0b11110, 0b10000, 0b10000, 0b10000],
    'Q': [0b01110, 0b10001, 0b10001, 0b10001, 0b10101, 0b10010, 0b01101],
    'R': [0b11110, 0b10001, 0b10001, 0b11110, 0b10100, 0b10010, 0b10001],
    'S': [0b01110, 0b10001, 0b10000, 0b01110, 0b00001, 0b10001, 0b01110],
    'T': [0b11111, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100],
    'U': [0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b01110],
    'V': [0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b01010, 0b00100],
    'W': [0b10001, 0b10001, 0b10001, 0b10101, 0b10101, 0b11011, 0b10001],
    'X': [0b10001, 0b10001, 0b01010, 0b00100, 0b01010, 0b10001, 0b10001],
    'Y': [0b10001, 0b10001, 0b01010, 0b00100, 0b00100, 0b00100, 0b00100],
    'Z': [0b11111, 0b00001, 0b00010, 0b00100, 0b01000, 0b10000, 0b11111],
    ':': [0b00000, 0b00100, 0b00100, 0b00000, 0b00100, 0b00100, 0b00000],
    '!': [0b00100, 0b00100, 0b00100, 0b00100, 0b00100, 0b00000, 0b00100],
    "'": [0b00100, 0b00100, 0b00000, 0b00000, 0b00000, 0b00000, 0b00000],
    ',': [0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b00100, 0b01000],
    '-': [0b00000, 0b00000, 0b00000, 0b11111, 0b00000, 0b00000, 0b00000],
    '.': [0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b00100],
    '/': [0b00001, 0b00010, 0b00010, 0b00100, 0b01000, 0b01000, 0b10000],
    '%': [0b11001, 0b11010, 0b00100, 0b00100, 0b01011, 0b10011, 0b00000],
    '(': [0b00010, 0b00100, 0b01000, 0b01000, 0b01000, 0b00100, 0b00010],
    ')': [0b01000, 0b00100, 0b00010, 0b00010, 0b00010, 0b00100, 0b01000],
    '[': [0b01110, 0b01000, 0b01000, 0b01000, 0b01000, 0b01000, 0b01110],
    ']': [0b01110, 0b00010, 0b00010, 0b00010, 0b00010, 0b00010, 0b01110],
    '<': [0b00010, 0b00100, 0b01000, 0b10000, 0b01000, 0b00100, 0b00010],
    '>': [0b01000, 0b00100, 0b00010, 0b00001, 0b00010, 0b00100, 0b01000],
    '=': [0b00000, 0b00000, 0b11111, 0b00000, 0b11111, 0b00000, 0b00000],
    '+': [0b00000, 0b00100, 0b00100, 0b11111, 0b00100, 0b00100, 0b00000],
    '_': [0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b11111],
    '|': [0b00100, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100],
}

FONT_WIDTH = 5
FONT_HEIGHT = 7


def rgb_to_sixel_color(r: int, g: int, b: int) -> Tuple[int, int, int]:
    """Convert 0-255 RGB to 0-100 sixel RGB."""
    return (r * 100 // 255, g * 100 // 255, b * 100 // 255)


# Cache the palette since UI colors never change (only invalidate when image colors added)
_CACHED_PALETTE: Optional[str] = None
_CACHED_PALETTE_IMAGE_COUNT: int = 0


def generate_palette() -> str:
    """Generate the sixel color palette definitions including dynamic image colors.

    Uses caching to avoid regenerating the palette string every frame.
    """
    global _CACHED_PALETTE, _CACHED_PALETTE_IMAGE_COUNT

    # Return cached palette if image colors haven't changed
    if _CACHED_PALETTE is not None and _CACHED_PALETTE_IMAGE_COUNT == len(_IMAGE_COLORS):
        return _CACHED_PALETTE

    palette = []
    # Add UI colors
    for name, (r, g, b) in COLORS.items():
        idx = COLOR_INDICES[name]
        sr, sg, sb = rgb_to_sixel_color(r, g, b)
        palette.append(f"#{idx};2;{sr};{sg};{sb}")

    # Add dynamic image colors
    for (r, g, b), idx in _IMAGE_COLORS.items():
        sr, sg, sb = rgb_to_sixel_color(r, g, b)
        palette.append(f"#{idx};2;{sr};{sg};{sb}")

    _CACHED_PALETTE = "".join(palette)
    _CACHED_PALETTE_IMAGE_COUNT = len(_IMAGE_COLORS)
    return _CACHED_PALETTE


def create_pixel_buffer(width: int, height: int, fill: int = 0) -> List[List[int]]:
    """Create a 2D pixel buffer filled with a color index."""
    return [[fill] * width for _ in range(height)]


def clear_pixel_buffer(pixels: List[List[int]], fill: int = 0) -> None:
    """Clear an existing pixel buffer (faster than creating new one).

    Uses slice assignment which is much faster than per-element assignment
    for large buffers (e.g., 2070x990 on macOS).
    """
    if not pixels:
        return
    width = len(pixels[0])
    fill_row = [fill] * width  # Create once, reuse for slice assignment
    for row in pixels:
        row[:] = fill_row  # Slice assignment is faster than per-element


def set_pixel(pixels: List[List[int]], x: int, y: int, color_idx: int) -> None:
    """Set a pixel in the buffer to a color index."""
    if 0 <= y < len(pixels) and 0 <= x < len(pixels[0]):
        pixels[y][x] = color_idx


def fill_rect(
    pixels: List[List[int]],
    x: int, y: int,
    w: int, h: int,
    color_idx: int
) -> None:
    """Fill a rectangle in the pixel buffer (Optimized)."""
    height = len(pixels)
    width = len(pixels[0]) if height > 0 else 0

    # Clip to buffer
    x1 = max(0, x)
    y1 = max(0, y)
    x2 = min(width, x + w)
    y2 = min(height, y + h)

    if x2 <= x1 or y2 <= y1:
        return

    # Optimization: Use slice assignment which is much faster in CPython
    row_segment = [color_idx] * (x2 - x1)
    for py in range(y1, y2):
        pixels[py][x1:x2] = row_segment


def draw_horizontal_line(
    pixels: List[List[int]],
    x: int, y: int,
    length: int,
    color_idx: int
) -> None:
    """Draw a horizontal line."""
    fill_rect(pixels, x, y, length, 1, color_idx)


def draw_vertical_line(
    pixels: List[List[int]],
    x: int, y: int,
    length: int,
    color_idx: int
) -> None:
    """Draw a vertical line."""
    fill_rect(pixels, x, y, 1, length, color_idx)


def draw_rect_border(
    pixels: List[List[int]],
    x: int, y: int,
    w: int, h: int,
    color_idx: int
) -> None:
    """Draw a rectangle border (not filled)."""
    draw_horizontal_line(pixels, x, y, w, color_idx)
    draw_horizontal_line(pixels, x, y + h - 1, w, color_idx)
    draw_vertical_line(pixels, x, y, h, color_idx)
    draw_vertical_line(pixels, x + w - 1, y, h, color_idx)


def draw_rounded_corner(
    pixels: List[List[int]],
    x: int, y: int,
    radius: int,
    color_idx: int,
    corner: str
) -> None:
    """
    Draw a rounded corner using Bresenham's circle algorithm.

    Args:
        corner: One of 'tl', 'tr', 'bl', 'br'
    """
    cx = radius
    cy = 0
    d = 1 - radius

    while cx >= cy:
        if corner == 'tl':
            set_pixel(pixels, x + radius - cx, y + radius - cy, color_idx)
            set_pixel(pixels, x + radius - cy, y + radius - cx, color_idx)
        elif corner == 'tr':
            set_pixel(pixels, x + cx, y + radius - cy, color_idx)
            set_pixel(pixels, x + cy, y + radius - cx, color_idx)
        elif corner == 'bl':
            set_pixel(pixels, x + radius - cx, y + cy, color_idx)
            set_pixel(pixels, x + radius - cy, y + cx, color_idx)
        elif corner == 'br':
            set_pixel(pixels, x + cx, y + cy, color_idx)
            set_pixel(pixels, x + cy, y + cx, color_idx)

        cy += 1
        if d < 0:
            d += 2 * cy + 1
        else:
            cx -= 1
            d += 2 * (cy - cx) + 1


def draw_rounded_rect_border(
    pixels: List[List[int]],
    x: int, y: int,
    w: int, h: int,
    radius: int,
    color_idx: int,
    corners: str = "tltrblbr"
) -> None:
    """Draw a rectangle border with rounded corners."""
    # Draw horizontal lines (excluding corners)
    draw_horizontal_line(pixels, x + radius, y, w - 2 * radius, color_idx)
    draw_horizontal_line(pixels, x + radius, y + h - 1, w - 2 * radius, color_idx)

    # Draw vertical lines (excluding corners)
    draw_vertical_line(pixels, x, y + radius, h - 2 * radius, color_idx)
    draw_vertical_line(pixels, x + w - 1, y + radius, h - 2 * radius, color_idx)

    # Draw corners
    if 'tl' in corners:
        draw_rounded_corner(pixels, x, y, radius, color_idx, 'tl')
    else:
        draw_horizontal_line(pixels, x, y, radius, color_idx)
        draw_vertical_line(pixels, x, y, radius, color_idx)

    if 'tr' in corners:
        draw_rounded_corner(pixels, x + w - 1 - radius, y, radius, color_idx, 'tr')
    else:
        draw_horizontal_line(pixels, x + w - radius, y, radius, color_idx)
        draw_vertical_line(pixels, x + w - 1, y, radius, color_idx)

    if 'bl' in corners:
        draw_rounded_corner(pixels, x, y + h - 1 - radius, radius, color_idx, 'bl')
    else:
        draw_horizontal_line(pixels, x, y + h - 1, radius, color_idx)
        draw_vertical_line(pixels, x, y + h - radius, radius, color_idx)

    if 'br' in corners:
        draw_rounded_corner(pixels, x + w - 1 - radius, y + h - 1 - radius, radius, color_idx, 'br')
    else:
        draw_horizontal_line(pixels, x + w - radius, y + h - 1, radius, color_idx)
        draw_vertical_line(pixels, x + w - 1, y + h - radius, radius, color_idx)


def draw_rounded_rect_filled(
    pixels: List[List[int]],
    x: int, y: int,
    w: int, h: int,
    radius: int,
    fill_color: int,
    border_color: Optional[int] = None
) -> None:
    """Draw a filled rounded rectangle with optional border."""
    # Fill the main body (excluding corners)
    fill_rect(pixels, x + radius, y, w - 2 * radius, h, fill_color)
    fill_rect(pixels, x, y + radius, w, h - 2 * radius, fill_color)

    # Fill corners with circular arcs
    for cy in range(radius):
        for cx in range(radius):
            # Check if point is inside the circle
            dist_sq = (radius - cx - 0.5) ** 2 + (radius - cy - 0.5) ** 2
            if dist_sq <= radius ** 2:
                # Top-left
                set_pixel(pixels, x + cx, y + cy, fill_color)
                # Top-right
                set_pixel(pixels, x + w - 1 - cx, y + cy, fill_color)
                # Bottom-left
                set_pixel(pixels, x + cx, y + h - 1 - cy, fill_color)
                # Bottom-right
                set_pixel(pixels, x + w - 1 - cx, y + h - 1 - cy, fill_color)

    # Draw border if specified
    if border_color is not None:
        draw_rounded_rect_border(pixels, x, y, w, h, radius, border_color)


def draw_checkmark(
    pixels: List[List[int]],
    x: int, y: int,
    size: int,
    color_idx: int
) -> None:
    """Draw a checkmark symbol."""
    # Draw checkmark as two lines forming a check shape
    # Short line going down-left, long line going up-right
    mid_x = x + size // 3
    mid_y = y + size * 2 // 3

    # Short leg (going from mid point up-left)
    for i in range(size // 3):
        set_pixel(pixels, mid_x - i, mid_y - i, color_idx)
        set_pixel(pixels, mid_x - i, mid_y - i - 1, color_idx)

    # Long leg (going from mid point up-right)
    for i in range(size * 2 // 3):
        set_pixel(pixels, mid_x + i, mid_y - i, color_idx)
        set_pixel(pixels, mid_x + i, mid_y - i - 1, color_idx)


def draw_circle(
    pixels: List[List[int]],
    cx: int, cy: int,
    radius: int,
    color_idx: int,
    filled: bool = False
) -> None:
    """Draw a circle, optionally filled."""
    x = radius
    y = 0
    d = 1 - radius

    while x >= y:
        if filled:
            draw_horizontal_line(pixels, cx - x, cy + y, 2 * x + 1, color_idx)
            draw_horizontal_line(pixels, cx - x, cy - y, 2 * x + 1, color_idx)
            draw_horizontal_line(pixels, cx - y, cy + x, 2 * y + 1, color_idx)
            draw_horizontal_line(pixels, cx - y, cy - x, 2 * y + 1, color_idx)
        else:
            set_pixel(pixels, cx + x, cy + y, color_idx)
            set_pixel(pixels, cx - x, cy + y, color_idx)
            set_pixel(pixels, cx + x, cy - y, color_idx)
            set_pixel(pixels, cx - x, cy - y, color_idx)
            set_pixel(pixels, cx + y, cy + x, color_idx)
            set_pixel(pixels, cx - y, cy + x, color_idx)
            set_pixel(pixels, cx + y, cy - x, color_idx)
            set_pixel(pixels, cx - y, cy - x, color_idx)

        y += 1
        if d < 0:
            d += 2 * y + 1
        else:
            x -= 1
            d += 2 * (y - x) + 1


def draw_text(
    pixels: List[List[int]],
    x: int, y: int,
    text: str,
    color_idx: int,
    scale: int = 1,
    bold: bool = False
) -> int:
    """
    Draw text onto the pixel buffer using the bitmap font.

    Returns:
        Width of the rendered text in pixels
    """
    cursor_x = x
    extra_width = 1 if bold else 0
    for char in text.upper():
        if char in FONT:
            glyph = FONT[char]
            for row_idx, row_bits in enumerate(glyph):
                for col_idx in range(FONT_WIDTH):
                    if row_bits & (1 << (FONT_WIDTH - 1 - col_idx)):
                        for sy in range(scale):
                            for sx in range(scale + extra_width):
                                set_pixel(
                                    pixels,
                                    cursor_x + col_idx * scale + sx,
                                    y + row_idx * scale + sy,
                                    color_idx
                                )
            cursor_x += (FONT_WIDTH + 1) * scale + extra_width
        else:
            cursor_x += (FONT_WIDTH + 1) * scale
    return cursor_x - x


def get_text_width(text: str, scale: int = 1, bold: bool = False) -> int:
    """Get the width of text in pixels."""
    extra_width = 1 if bold else 0
    return len(text) * ((FONT_WIDTH + 1) * scale + extra_width) - scale - extra_width


def draw_progress_bar(
    pixels: List[List[int]],
    x: int, y: int,
    w: int, h: int,
    value: float,
    bg_color: int,
    fill_color: int,
    border_color: Optional[int] = None,
    max_value: float = 100.0,
    radius: int = 3
) -> None:
    """Draw a progress bar with rounded corners."""
    value = max(0, min(value, max_value))

    # Background with rounded corners
    draw_rounded_rect_filled(pixels, x, y, w, h, radius, bg_color)

    # Fill with rounded corners
    fill_width = int((value / max_value) * w)
    if fill_width > 0:
        # Use rounded corners if there's enough width, otherwise square
        if fill_width >= 2 * radius:
            draw_rounded_rect_filled(pixels, x, y, fill_width, h, radius, fill_color)
        else:
            fill_rect(pixels, x + radius, y, fill_width, h, fill_color)
            # Fill the left rounded corner area
            for cy in range(radius):
                for cx in range(radius):
                    dist_sq = (radius - cx - 0.5) ** 2 + (radius - cy - 0.5) ** 2
                    if dist_sq <= radius ** 2:
                        set_pixel(pixels, x + cx, y + cy, fill_color)
                        set_pixel(pixels, x + cx, y + h - 1 - cy, fill_color)

    # Border with rounded corners
    if border_color is not None:
        draw_rounded_rect_border(pixels, x, y, w, h, radius, border_color)


def draw_slider(
    pixels: List[List[int]],
    x: int, y: int,
    w: int, h: int,
    value: float,
    track_color: int,
    fill_color: int,
    thumb_color: int,
    thumb_width: int = 8,
    max_value: float = 100.0,
    thumb_radius: int = 3
) -> int:
    """
    Draw a slider control.

    Returns:
        X position of the thumb center.
    """
    value = max(0, min(value, max_value))

    # Track
    track_y = y + h // 2 - 2
    fill_rect(pixels, x, track_y, w, 4, track_color)

    # Filled portion
    fill_width = int((value / max_value) * w)
    if fill_width > 0:
        fill_rect(pixels, x, track_y, fill_width, 4, fill_color)

    # Thumb position
    thumb_x = x + int((value / max_value) * (w - thumb_width))

    # Draw thumb with rounded corners
    draw_rounded_rect_filled(pixels, thumb_x, y, thumb_width, h, thumb_radius, thumb_color)

    return thumb_x + thumb_width // 2


def _encode_rle(sixel_chars: List[int]) -> str:
    """Encode a list of sixel values using Run-Length Encoding."""
    if not sixel_chars:
        return ""

    result = []
    i = 0
    while i < len(sixel_chars):
        char = sixel_chars[i]
        count = 1

        while i + count < len(sixel_chars) and sixel_chars[i + count] == char:
            count += 1

        sixel_char = chr(63 + char)
        if count >= 3:
            result.append(f"!{count}{sixel_char}")
        else:
            result.append(sixel_char * count)

        i += count

    return "".join(result)


def pixels_to_sixel(pixels: List[List[int]], width: int, height: int) -> str:
    """Convert a 2D pixel buffer to a sixel string (optimized).

    Optimizations applied:
    - Palette caching (via generate_palette)
    - Fast color detection using set operations
    - Efficient sixel value computation with precomputed masks
    - Local variable caching for inner loop speed
    """
    parts = [SIXEL_START, f'"1;1;{width};{height}', generate_palette()]

    # Pre-compute bit masks as tuple for faster indexing
    bit_masks = (1, 2, 4, 8, 16, 32)

    # Get background color index for optimization (cache locally)
    bg_color = COLOR_INDICES.get("background", 0)

    # Local references for speed in tight loops
    parts_append = parts.append

    for band_start in range(0, height, 6):
        if band_start > 0:
            parts_append(SIXEL_NEWLINE)

        # Get the rows for this band (up to 6)
        band_end = min(band_start + 6, height)
        band_rows = [pixels[y] for y in range(band_start, band_end)]
        num_rows = len(band_rows)

        # Find colors used in this band using set union (faster than nested loops)
        # This uses set.union with unpacked sets from each row
        colors_in_band = set().union(*band_rows)
        colors_in_band.discard(bg_color)  # Remove background for the check

        # Fast path: if band only has background, output a single background run
        if not colors_in_band:
            parts_append(f"#{bg_color}!{width}?")
            continue

        # Add background back for rendering
        colors_in_band.add(bg_color)

        # Precompute row/mask pairs for the inner loop
        row_masks = [(band_rows[bit], bit_masks[bit]) for bit in range(num_rows)]

        first_color = True
        for color_idx in sorted(colors_in_band):
            # Build sixel values for this color using optimized iteration
            sixel_values = []
            sixel_append = sixel_values.append
            has_nonzero = False

            for x in range(width):
                sixel_value = 0
                for row, mask in row_masks:
                    if row[x] == color_idx:
                        sixel_value |= mask
                sixel_append(sixel_value)
                if sixel_value:
                    has_nonzero = True

            if not has_nonzero:
                continue

            if not first_color:
                parts_append(SIXEL_CARRIAGE_RETURN)
            first_color = False

            parts_append(f"#{color_idx}")
            parts_append(_encode_rle_fast(sixel_values))

    parts_append(SIXEL_END)
    return "".join(parts)


def _encode_rle_fast(sixel_chars: List[int]) -> str:
    """Encode sixel values using RLE (optimized)."""
    if not sixel_chars:
        return ""

    result = []
    n = len(sixel_chars)
    i = 0

    while i < n:
        char = sixel_chars[i]
        count = 1

        # Count consecutive identical values
        j = i + 1
        while j < n and sixel_chars[j] == char:
            count += 1
            j += 1

        sixel_char = chr(63 + char)
        if count >= 3:
            result.append(f"!{count}{sixel_char}")
        elif count == 2:
            result.append(sixel_char)
            result.append(sixel_char)
        else:
            result.append(sixel_char)

        i = j

    return "".join(result)


def _get_color_index_to_rgb() -> Dict[int, Tuple[int, int, int]]:
    """Create a mapping from color index to RGB tuple, including dynamic image colors."""
    # Start with UI colors
    result = {idx: COLORS[name] for name, idx in COLOR_INDICES.items()}
    # Add dynamic image colors (maps RGB -> idx, so we need to reverse it)
    for rgb, idx in _IMAGE_COLORS.items():
        result[idx] = rgb
    return result


def pixels_to_png(
    pixels: List[List[int]],
    output_path: Optional[str] = None
) -> Optional["Image.Image"]:
    """Convert a 2D pixel buffer to a PNG image."""
    if not PIL_AVAILABLE:
        return None

    height = len(pixels)
    width = len(pixels[0]) if height > 0 else 0

    if width == 0 or height == 0:
        return None

    img = Image.new("RGB", (width, height))
    color_map = _get_color_index_to_rgb()

    img_data = []
    for row in pixels:
        for color_idx in row:
            rgb = color_map.get(color_idx, (0, 0, 0))
            img_data.append(rgb)

    img.putdata(img_data)

    if output_path:
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        img.save(output_path)

    return img


# Cache for iTerm2 color lookup table (built once, reused)
_ITERM2_COLOR_TABLE: Optional[List[Tuple[int, int, int]]] = None


def _get_iterm2_color_table() -> List[Tuple[int, int, int]]:
    """Get or build the color lookup table for fast iTerm2 encoding."""
    global _ITERM2_COLOR_TABLE
    if _ITERM2_COLOR_TABLE is None:
        color_map = _get_color_index_to_rgb()
        # Build a list indexed by color index for O(1) lookup
        max_idx = max(color_map.keys()) + 1 if color_map else 256
        _ITERM2_COLOR_TABLE = [(0, 0, 0)] * max_idx
        for idx, rgb in color_map.items():
            if idx < max_idx:
                _ITERM2_COLOR_TABLE[idx] = rgb
    return _ITERM2_COLOR_TABLE


def invalidate_iterm2_color_cache() -> None:
    """Invalidate the iTerm2 color cache (call after registering new image colors)."""
    global _ITERM2_COLOR_TABLE
    _ITERM2_COLOR_TABLE = None


def _pixels_to_iterm2_slow(pixels: List[List[int]], width: int, height: int) -> str:
    """
    Fallback implementation of pixels_to_iterm2 (original implementation).
    Used when fast path fails (e.g. indices > 255).
    """
    # Get cached color table for fast lookup
    color_table = _get_iterm2_color_table()
    table_len = len(color_table)

    # Build raw RGB bytes directly
    rgb_bytes = bytearray(width * height * 3)
    idx = 0
    for row in pixels:
        for color_idx in row:
            if color_idx < table_len:
                r, g, b = color_table[color_idx]
            else:
                r, g, b = 0, 0, 0
            rgb_bytes[idx] = r
            rgb_bytes[idx + 1] = g
            rgb_bytes[idx + 2] = b
            idx += 3

    # Create image from raw bytes
    img = Image.frombytes("RGB", (width, height), bytes(rgb_bytes))

    # Encode to JPEG - faster than PNG, especially on macOS
    buffer = io.BytesIO()
    img.save(buffer, format='JPEG', quality=85, optimize=False)
    image_data = buffer.getvalue()

    # Base64 encode
    b64_data = base64.b64encode(image_data).decode('ascii')

    # Return iTerm2 escape sequence
    return f"{ITERM2_IMAGE_START}{b64_data}{ITERM2_IMAGE_END}"


def pixels_to_iterm2(pixels: List[List[int]], width: int, height: int) -> str:
    """
    Convert a 2D pixel buffer to an iTerm2 inline image escape sequence.

    Optimized for speed using PIL Palette mode and fast bytes conversion.
    This avoids iterating over millions of pixels in Python.

    Args:
        pixels: 2D array of color indices
        width: Image width in pixels
        height: Image height in pixels

    Returns:
        iTerm2 escape sequence string with embedded base64 image
    """
    if not PIL_AVAILABLE:
        # Fall back to sixel if PIL not available
        return pixels_to_sixel(pixels, width, height)

    try:
        # Fastest way to convert list of lists of ints to bytes in Python
        # Note: This assumes all color_indices are < 256.
        # Bytes construction and joining is highly optimized in CPython.
        flat_bytes = b"".join(bytes(row) for row in pixels)

        # Create image from palette indices directly
        img = Image.frombytes('P', (width, height), flat_bytes)

        # Build palette for PIL (flat list of r,g,b, r,g,b, ...)
        color_map = _get_color_index_to_rgb()

        # PIL 'P' mode palette must cover used indices.
        # We fill up to 256 entries to be safe.
        palette_data = []
        for i in range(256):
            rgb = color_map.get(i, (0, 0, 0))
            palette_data.extend(rgb)

        img.putpalette(palette_data)

        # Convert to RGB and save as JPEG
        # JPEG encoding is generally faster than PNG for this use case
        buffer = io.BytesIO()
        img.convert("RGB").save(buffer, format='JPEG', quality=85, optimize=False)
        image_data = buffer.getvalue()

        b64_data = base64.b64encode(image_data).decode('ascii')
        return f"{ITERM2_IMAGE_START}{b64_data}{ITERM2_IMAGE_END}"

    except (ValueError, TypeError, ImportError):
        # Fallback to slow path if indices > 255 or other issues
        return _pixels_to_iterm2_slow(pixels, width, height)


_KITTY_IMAGE_ID = 2


def pixels_to_kitty(pixels: List[List[int]], width: int, height: int) -> str:
    """
    Convert a 2D pixel buffer to Kitty graphics protocol escape sequences.

    Sends zlib-compressed raw RGB, alternating between two image ids: the new
    frame is placed before the old one is deleted, so there is never a moment
    with no image on screen.
    """
    global _KITTY_IMAGE_ID
    new_id = 2 if _KITTY_IMAGE_ID == 1 else 1
    old_id, _KITTY_IMAGE_ID = _KITTY_IMAGE_ID, new_id

    color_table = _get_iterm2_color_table()
    table_len = len(color_table)
    try:
        flat = b"".join(bytes(row) for row in pixels)
        img = Image.frombytes('P', (width, height), flat)
        palette = []
        for i in range(256):
            palette.extend(color_table[i] if i < table_len else (0, 0, 0))
        img.putpalette(palette)
        rgb = img.convert("RGB").tobytes()
    except (ValueError, TypeError, NameError):
        # Indices above 255, or PIL missing
        rgb_bytes = bytearray(width * height * 3)
        idx = 0
        for row in pixels:
            for color_idx in row:
                rgb_bytes[idx:idx + 3] = color_table[color_idx] if color_idx < table_len else (0, 0, 0)
                idx += 3
        rgb = bytes(rgb_bytes)

    payload = base64.b64encode(zlib.compress(rgb, 1))
    chunks = [payload[i:i + KITTY_CHUNK_SIZE] for i in range(0, len(payload), KITTY_CHUNK_SIZE)] or [b""]

    # q=2 suppresses replies, which would otherwise arrive on stdin as keystrokes
    out = [SYNC_BEGIN]
    for n, chunk in enumerate(chunks):
        more = 1 if n < len(chunks) - 1 else 0
        if n == 0:
            keys = f"a=T,f=24,o=z,s={width},v={height},i={new_id},p=1,q=2,m={more}"
        else:
            keys = f"m={more}"
        out.append(f"{KITTY_IMAGE_START}{keys};{chunk.decode('ascii')}{KITTY_IMAGE_END}")
    # d=I also frees the old image's data, not just its placement
    out.append(f"{KITTY_IMAGE_START}a=d,d=I,i={old_id},q=2{KITTY_IMAGE_END}")
    out.append(SYNC_END)
    return "".join(out)


def get_preferred_image_encoder():
    """
    Get the best image encoding function for the current terminal.

    Returns:
        Function that converts pixels to terminal escape sequence
    """
    if IS_ITERM2 and PIL_AVAILABLE:
        return pixels_to_iterm2
    if IS_KITTY:
        return pixels_to_kitty
    return pixels_to_sixel
