"""System tray: ikon mengikuti status, menu Tampilkan / Mulai-Hentikan / Keluar.

Close jendela = sembunyi ke tray; proses tetap hidup; keluar hanya dari menu
tray (keluar rapi: tutup WS, flush DB).
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from PIL import Image, ImageDraw

log = logging.getLogger("cello.tray")

STATUS_COLORS = {
    "disconnected": (100, 116, 139, 255),  # abu
    "connecting": (148, 163, 184, 255),
    "connected": (16, 185, 129, 255),      # hijau
    "in_trade": (245, 158, 11, 255),       # oranye
    "stopped": (244, 63, 94, 255),         # merah
    "error": (244, 63, 94, 255),
}


def make_icon_image(status: str = "disconnected", size: int = 64) -> Image.Image:
    """Ikon tray bulat dengan warna mengikuti status aplikasi."""
    color = STATUS_COLORS.get(status, STATUS_COLORS["disconnected"])
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = max(2, size // 16)
    d.ellipse([pad, pad, size - pad, size - pad], fill=color, outline=(15, 23, 42, 255), width=2)
    # huruf "C" stilisir
    inner = size // 4
    d.arc([inner, inner, size - inner, size - inner], start=40, end=320,
          fill=(255, 255, 255, 230), width=max(3, size // 10))
    return img


def create_tray(
    on_show: Callable[[], None],
    on_toggle: Callable[[], None],
    on_exit: Callable[[], None],
    toggle_label: str = "Hentikan",
    status: str = "disconnected",
) -> Any:
    """Buat ikon pystray. Import pystray dilakukan di dalam fungsi (butuh GUI)."""
    import pystray
    from pystray import MenuItem as Item

    icon = pystray.Icon(
        "CelloTrading",
        make_icon_image(status),
        "Cello Trading",
        menu=pystray.Menu(
            Item("Tampilkan", on_show, default=True),
            Item(toggle_label, on_toggle),
            Item("Keluar", on_exit),
        ),
    )
    return icon


def notify(icon: Any, title: str, message: str) -> None:
    """Notifikasi tray (best-effort)."""
    try:
        if icon is not None:
            icon.notify(message, title)
    except Exception:
        log.debug("notifikasi tray tidak tersedia")


def set_status(icon: Any, status: str) -> None:
    try:
        if icon is not None:
            icon.icon = make_icon_image(status)
    except Exception:
        pass
