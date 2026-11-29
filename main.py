"""Cello Trading - entry point desktop Windows.

- Mutex ``Global\\CelloTradingSingleton``; instance kedua memfokuskan jendela lama.
- Jendela pywebview 1280x800; close = sembunyi ke tray, keluar dari menu tray.
- Tanpa WebView2: buka browser default.
- Keluar rapi: tutup WS, flush DB.
"""
from __future__ import annotations

import sys

# Guard versi: pin dependency (Pillow 10.4, pydantic-core 2.23) hanya punya
# wheel prebuilt untuk CPython 3.10-3.13. Python 3.14 akan gagal mengompilasi
# dari source saat pip install -r requirements.txt.
if not ((3, 10) <= sys.version_info[:2] <= (3, 13)):
    sys.exit(
        "Cello Trading membutuhkan Python 3.11 (didukung juga 3.10-3.13).\n"
        f"Terdeteksi Python {sys.version.split()[0]}.\n"
        "Install Python 3.11 dari python.org (centang 'Add python.exe to PATH'),\n"
        "lalu buat ulang virtual environment:\n"
        "  rmdir /s /q .venv\n"
        "  py -3.11 -m venv .venv\n"
        "  .venv\\Scripts\\activate\n"
        "  pip install -r requirements.txt"
    )

import asyncio
import logging
import logging.handlers
import os
import sys
import threading
import time
import webbrowser

import structlog
from structlog.processors import JSONRenderer, TimeStamper
from structlog.stdlib import ProcessorFormatter

from app import api
from app.config import AppConfig, ConfigError, load_config
from app.connection import make_connection
from app.executor import Executor, TradeEngine, reconcile_at_start
from app.market import MarketData
from app.paths import app_data_dir, db_path, ensure_app_dirs, log_dir
from app.risk import RiskManager
from app.state import AppState, InvalidTransition, RuntimeContext, StateMachine
from app.store import Store

APP_TITLE = "Cello Trading"
WINDOW_W, WINDOW_H = 1280, 800
MUTEX_NAME = "Global\\CelloTradingSingleton"

log = logging.getLogger("cello.main")


# ---------------------------------------------------------------------------
# Logging: JSON, rotasi harian, sensor kredensial
# ---------------------------------------------------------------------------

_SENSITIVE_KEYS = ("password", "token", "email", "auth", "cookie", "secret")


def redact_processor(_logger, _name, event_dict):
    for key in list(event_dict):
        if any(s in str(key).lower() for s in _SENSITIVE_KEYS):
            event_dict[key] = "***"
    return event_dict


def setup_logging() -> None:
    ensure_app_dirs()
    handler = logging.handlers.TimedRotatingFileHandler(
        log_dir() / "cello.log", when="midnight", backupCount=14, encoding="utf-8"
    )
    handler.setFormatter(
        ProcessorFormatter(processors=[redact_processor, TimeStamper("iso"), JSONRenderer()])
    )
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    # Event mentah yang belum dikenal harus TERSIMPAN untuk pemetaan tick
    # live (sekali per jenis event, level DEBUG) -> logger koneksi di-DEBUG
    # sementara root tetap INFO.
    logging.getLogger("cello.connection").setLevel(logging.DEBUG)
    if not getattr(sys, "frozen", False):
        stream = logging.StreamHandler()
        stream.setFormatter(logging.Formatter("%(asctime)s %(name)s %(message)s"))
        root.addHandler(stream)
    structlog.configure(
        processors=[redact_processor, TimeStamper("iso"), JSONRenderer()],
        wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
        cache_logger_on_first_use=True,
    )


# ---------------------------------------------------------------------------
# Singleton & autostart
# ---------------------------------------------------------------------------

def acquire_singleton() -> bool:
    """False bila sudah ada instance lain (namakan mutex global)."""
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            return False
        return True
    # Non-Windows (dev): lock file best-effort.
    import fcntl

    lock_path = app_data_dir() / "cello.lock"
    ensure_app_dirs()
    try:
        fh = open(lock_path, "w")
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        global _LOCK_FH  # tahan handle agar lock tidak lepas
        _LOCK_FH = fh
        return True
    except OSError:
        return False


def focus_existing_window() -> None:
    """Instance kedua: fokuskan jendela lama."""
    if sys.platform != "win32":
        return
    import ctypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    hwnd = user32.FindWindowW(None, APP_TITLE)
    if hwnd:
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.SetForegroundWindow(hwnd)


def apply_autostart(cfg: AppConfig) -> None:
    """Autostart HKCU Run (opsional, Windows saja)."""
    if sys.platform != "win32":
        return
    import winreg

    try:
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0,
            winreg.KEY_SET_VALUE,
        )
        with key:
            if cfg.autostart:
                if getattr(sys, "frozen", False):
                    target = f'"{sys.executable}"'
                else:
                    target = f'"{sys.executable}" "{os.path.abspath(sys.argv[0])}"'
                winreg.SetValueEx(key, "CelloTrading", 0, winreg.REG_SZ, target)
            else:
                try:
                    winreg.DeleteValue(key, "CelloTrading")
                except FileNotFoundError:
                    pass
    except OSError:
        log.warning("gagal mengatur autostart HKCU")


# ---------------------------------------------------------------------------
# Aplikasi
# ---------------------------------------------------------------------------

class CelloApp:
    def __init__(self) -> None:
        ensure_app_dirs()
        try:
            self.cfg = load_config()
        except ConfigError as exc:
            log.error("config gagal dimuat, pakai default: %s", exc)
            self.cfg = AppConfig()
        # Override MOCK=true/false dari environment (syarat mode mock).
        env_mock = os.environ.get("MOCK", "").strip().lower()
        if env_mock in ("1", "true", "yes", "on"):
            self.cfg.mode = "mock"
        elif env_mock in ("0", "false", "no", "off"):
            self.cfg.mode = "live"

        self.store = Store(db_path())
        self.store.purge_older_than(90)  # hapus data > 90 hari tiap start
        self.market = MarketData(self.cfg.interval_seconds)
        self.machine = StateMachine()
        self.risk = RiskManager(self.cfg, start_balance=0.0)
        self.ctx = RuntimeContext(
            config=self.cfg, store=self.store, risk=self.risk,
            machine=self.machine, market=self.market,
        )
        self.ctx.start_fn = self.start_session
        self.ctx.stop_fn = self.stop_session
        self.ctx.test_fn = self.test_connection
        self.ctx.on_config_change = self._apply_config
        self.ctx.on_notify = self._notify

        self.connection = None
        self.executor: Executor | None = None
        self.engine: TradeEngine | None = None
        self.engine_task: asyncio.Task | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.port: int | None = None
        self.api_ready = threading.Event()
        self.exit_event = threading.Event()
        self.tray_icon = None
        self.window = None

    # -- backend (thread asyncio) ------------------------------------------
    def run_backend_thread(self) -> None:
        asyncio.run(self.run_backend())

    async def run_backend(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.ctx._loop = self.loop
        try:
            self.port = await api.serve(self.ctx)
        except Exception:
            log.exception("API gagal start")
            self.api_ready.set()
            return
        self.api_ready.set()
        # Mode mock: demo penuh otomatis tanpa akun.
        if self.cfg.mode == "mock":
            await self.start_session()
        await asyncio.Event().wait()

    # -- sesi ---------------------------------------------------------------
    async def start_session(self) -> dict:
        if self.ctx.running:
            return {"ok": True, "detail": "sesi sudah berjalan"}
        if not self.cfg.is_complete():
            return {"ok": False, "detail": "konfigurasi belum lengkap - buka Konfigurasi"}
        if self.machine.state == AppState.STOPPED:
            self.machine.transition(AppState.IDLE)

        # Sinkronkan interval market dengan config terbaru (config bisa berubah
        # lewat layar pengaturan sebelum sesi dimulai).
        if self.market.interval != self.cfg.interval_seconds:
            self.market = MarketData(self.cfg.interval_seconds)
            self.ctx.market = self.market

        self.risk = RiskManager(self.cfg, start_balance=0.0)
        # Guard harian harus menghitung trade sesi-sesi sebelumnya hari ini
        # juga - kalau tidak, restart aplikasi = lolos stop loss harian.
        try:
            self.risk.daily_profit = self.store.daily_profit()
        except Exception:
            log.exception("gagal membaca profit harian untuk guard")
        self.ctx.risk = self.risk
        self.ctx.last_error = None

        conn = self.connection = make_connection(self.cfg)
        self.ctx.connection = conn
        conn.on_balance = self._on_balance
        conn.on_payout = self._on_payout
        conn.on_tick = lambda t: self.market.add_tick(t.ts, t.price)
        conn.on_status = self._on_conn_status
        conn.on_fatal = self.ctx.fatal

        try:
            await conn.login()
        except Exception as exc:
            self.ctx.fatal(f"login gagal: {exc}")
            return {"ok": False, "detail": f"login gagal: {exc}"}

        self.executor = Executor(
            self.ctx, self.store, self.risk, self.cfg, conn, self.machine
        )
        self.ctx.executor = self.executor
        conn.on_opened = self.executor.on_opened
        conn.on_close = self.executor.on_close
        conn.on_reply = self.executor.on_reply

        try:
            await conn.connect()
        except Exception as exc:
            self.ctx.fatal(f"koneksi gagal: {exc}")
            return {"ok": False, "detail": f"koneksi gagal: {exc}"}

        self.ctx.running = True
        self.ctx.session_started_at = time.time()
        self.ctx.session_id = self.store.start_session(0.0, self.cfg.mode)

        await reconcile_at_start(self.ctx, self.store, self.machine, self.cfg)

        self.engine = TradeEngine(
            self.ctx, self.store, self.risk, self.cfg, self.machine,
            self.market, self.executor,
        )
        self.engine_task = self.loop.create_task(self.engine.run())
        log.info("sesi dimulai (mode=%s)", self.cfg.mode)
        self.ctx.emit()
        return {"ok": True, "detail": "sesi dimulai"}

    async def stop_session(self) -> dict:
        self.ctx.running = False
        try:
            if self.machine.state != AppState.STOPPED:
                self.machine.transition(AppState.STOPPED)
        except InvalidTransition:
            pass
        if self.engine_task is not None:
            self.engine_task.cancel()
            self.engine_task = None
        if self.connection is not None:
            try:
                await self.connection.close()
            except Exception:
                log.exception("gagal menutup koneksi")
        if self.ctx.session_id is not None:
            try:
                self.store.end_session(
                    self.ctx.session_id,
                    end_balance=float(self.ctx.balances.get(self.cfg.wallet_type, 0.0)),
                    profit=self.store.daily_profit(),
                    status="stopped",
                )
            except Exception:
                log.exception("gagal menutup sesi DB")
            self.ctx.session_id = None
        log.info("sesi dihentikan")
        self.ctx.emit()
        return {"ok": True, "detail": "sesi dihentikan"}

    async def test_connection(self) -> dict:
        """Tes koneksi = login tanpa order."""
        conn = make_connection(self.cfg)
        try:
            await conn.login()
        except Exception as exc:
            return {"ok": False, "detail": f"{exc}"}
        return {
            "ok": True,
            "detail": "mode mock - tanpa jaringan" if self.cfg.mode == "mock" else "login berhasil",
        }

    # -- handler koneksi ----------------------------------------------------
    def _on_balance(self, account_type: str, balance: float) -> None:
        self.ctx.balances[account_type] = float(balance)
        if self.risk.session_start_balance == 0:
            self.risk.session_start_balance = float(balance)
        self.ctx.emit()

    def _on_payout(self, ric: str, pct: float) -> None:
        self.ctx.payouts[ric] = float(pct)
        self.ctx.emit()

    def _on_conn_status(self, status: str, detail: str = "") -> None:
        self.ctx.server_status = status
        # Putus saat ada posisi -> RECONCILING, larang order sampai terkonfirmasi.
        if status in ("disconnected", "reconnecting") and self.ctx.running:
            pending = self.executor is not None and self.executor._pending is not None
            if pending or self.machine.state in (AppState.IN_TRADE, AppState.SETTLE):
                try:
                    self.machine.transition(AppState.RECONCILING)
                except InvalidTransition:
                    pass
                if self.loop is not None:
                    self.loop.create_task(self._reconcile_on_disconnect())
        self.ctx.emit()

    async def _reconcile_on_disconnect(self) -> None:
        """Timeout 15 detik: posisi tak terkonfirmasi -> UNKNOWN, jangan hitung."""
        deadline = time.time() + 15
        while time.time() < deadline and self.ctx.running:
            if self.executor is None or self.executor._pending is None:
                break
            await asyncio.sleep(0.5)
        if self.executor is not None and self.executor._pending is not None:
            bid = self.executor._pending
            self.store.update_trade(
                bid.trade_id, result="unknown",
                reason="posisi tidak terkonfirmasi setelah WS putus",
            )
            self.executor._pending = None
            self.executor._settle_event.set()
        if self.machine.state == AppState.RECONCILING:
            try:
                self.machine.transition(AppState.IDLE)
            except InvalidTransition:
                pass
        self.ctx.emit()

    def _apply_config(self, cfg: AppConfig) -> None:
        """Config yang disimpan dari UI harus dipakai sesi berikutnya.

        Bila sesi sedang berjalan DAN config berubah, hentikan sesi otomatis
        supaya tidak ada trading berlanjut dengan konfigurasi lama (mis. mock
        masih jalan setelah user pindah ke live).
        """
        changed = self.cfg.model_dump() != cfg.model_dump()
        self.cfg = cfg
        self.ctx.config = cfg
        if changed and self.ctx.running and self.loop is not None:
            log.info("konfigurasi berubah saat sesi berjalan -> sesi dihentikan")
            self.loop.create_task(self.stop_session())

    def _notify(self, reason: str) -> None:
        log.warning("NOTIFIKASI: %s", reason)
        if self.tray_icon is not None:
            try:
                from app.tray import notify as tray_notify

                tray_notify(self.tray_icon, "Cello Trading", reason)
            except Exception:
                pass

    # -- tray ---------------------------------------------------------------
    def start_tray(self) -> None:
        from app import tray as tray_mod

        def on_show():
            if self.window is not None:
                try:
                    self.window.show()
                    self.window.restore()
                    return
                except Exception:
                    pass
            if self.port:
                webbrowser.open(f"http://127.0.0.1:{self.port}/")

        def on_toggle():
            if self.loop is None:
                return
            if self.ctx.running:
                asyncio.run_coroutine_threadsafe(self.stop_session(), self.loop)
            else:
                asyncio.run_coroutine_threadsafe(self.start_session(), self.loop)

        def on_exit():
            self.exit_event.set()
            threading.Thread(target=self.cleanup, daemon=True).start()

        self.tray_icon = tray_mod.create_tray(
            on_show, on_toggle, on_exit,
            toggle_label="Hentikan" if self.ctx.running else "Mulai",
        )
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

        # ikon tray mengikuti status
        def status_watcher():
            last = ""
            while not self.exit_event.is_set():
                st = self.ctx.server_status or "disconnected"
                if self.ctx.running and self.machine.state in (
                    AppState.IN_TRADE, AppState.SETTLE
                ):
                    st = "in_trade"
                elif self.machine.state == AppState.STOPPED:
                    st = "stopped"
                if st != last:
                    tray_mod.set_status(self.tray_icon, st)
                    last = st
                time.sleep(2)

        threading.Thread(target=status_watcher, daemon=True).start()

    def cleanup(self) -> None:
        """Keluar rapi: tutup WS, flush DB, hentikan tray."""
        log.info("keluar - membersihkan...")
        try:
            if self.loop is not None and not self.loop.is_closed():
                fut = asyncio.run_coroutine_threadsafe(self.stop_session(), self.loop)
                fut.result(timeout=8)
        except Exception:
            log.exception("saat stop_session pada exit")
        try:
            self.store.close()
        except Exception:
            pass
        try:
            if self.tray_icon is not None:
                self.tray_icon.stop()
        except Exception:
            pass
        os._exit(0)

    # -- GUI ----------------------------------------------------------------
    def run_gui(self) -> None:
        url = f"http://127.0.0.1:{self.port}/"
        try:
            import webview  # pywebview
        except Exception:
            log.warning("pywebview tidak tersedia -> browser default")
            webbrowser.open(url)
            self.exit_event.wait()
            return

        self.window = webview.create_window(
            APP_TITLE, url=url, width=WINDOW_W, height=WINDOW_H, resizable=True,
        )

        def on_closing() -> bool:
            # Close = sembunyi ke tray; proses tetap hidup.
            if self.cfg.minimize_to_tray:
                try:
                    self.window.hide()
                except Exception:
                    pass
                return False
            return True

        try:
            self.window.events.closing += on_closing
        except Exception:
            pass

        try:
            webview.start()
        except Exception:
            # Tanpa WebView2 / backend GUI: buka browser default.
            log.warning("backend webview tidak ada (WebView2?) -> browser default")
            webbrowser.open(url)

        # Jendela ditutup tapi proses hidup sampai Keluar dari tray.
        self.exit_event.wait()


def main() -> None:
    setup_logging()
    if not acquire_singleton():
        focus_existing_window()
        return
    app = CelloApp()
    apply_autostart(app.cfg)

    threading.Thread(target=app.run_backend_thread, daemon=True).start()
    if not app.api_ready.wait(timeout=20) or app.port is None:
        print("Gagal menjalankan API lokal", file=sys.stderr)
        sys.exit(1)

    app.start_tray()
    log.info("jendela siap di http://127.0.0.1:%d", app.port)
    app.run_gui()
    app.exit_event.wait()
    app.cleanup()


if __name__ == "__main__":
    main()
