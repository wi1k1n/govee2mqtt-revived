"""Bridge between a dedicated background ``asyncio`` loop and PyQt6 signals.

Running ``asyncio`` on its own ``QThread`` avoids Windows event-loop quirks
when mixing PyQt6 with UDP datagram sockets and async HTTP, while keeping
the GUI thread completely non-blocking.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, Callable, Coroutine

from PyQt6.QtCore import QObject, QThread, pyqtSignal

from .config import Config, Preset
from .controller import LightController
from .models import ConnectionStatus, DeviceInfo, DeviceState, Scene

log = logging.getLogger(__name__)


class AsyncBridge(QObject):
    state_changed = pyqtSignal(object)  # DeviceState
    status_changed = pyqtSignal(object)  # ConnectionStatus
    device_info_changed = pyqtSignal(object)  # DeviceInfo | None
    scenes_changed = pyqtSignal(object)  # list[Scene]
    error_occurred = pyqtSignal(str)
    log_message = pyqtSignal(str)

    def __init__(self, config: Config, parent: QObject | None = None):
        super().__init__(parent)
        self.config = config
        self.controller = LightController(config)
        self.controller.on_state.append(self.state_changed.emit)
        self.controller.on_status.append(self.status_changed.emit)
        self.controller.on_device_info.append(self.device_info_changed.emit)
        self.controller.on_scenes.append(self.scenes_changed.emit)
        self.controller.on_error.append(self.error_occurred.emit)
        self.controller.on_log.append(self.log_message.emit)

        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()
        self._thread = QThread(self)
        self._thread.run = self._run_loop  # type: ignore[method-assign]

    def start(self) -> None:
        if not self._thread.isRunning():
            self._thread.start()
            self._ready.wait(timeout=5.0)
            self.submit(self.controller.start())

    def stop(self) -> None:
        loop = self._loop
        if loop and loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(self.controller.stop(), loop)
            try:
                fut.result(timeout=3.0)
            except Exception as err:
                log.debug("controller stop error: %s", err)
            loop.call_soon_threadsafe(loop.stop)
        if self._thread.isRunning():
            self._thread.quit()
            self._thread.wait(3000)

    def _run_loop(self) -> None:
        # SelectorEventLoop handles UDP datagrams reliably on Windows
        if hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
            loop = asyncio.SelectorEventLoop()
        else:
            loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()
            self._loop = None

    def submit(self, coro: Coroutine[Any, Any, Any], on_done: Callable[[Any], None] | None = None) -> None:
        loop = self._loop
        if not loop or not loop.is_running():
            coro.close()
            return
        fut = asyncio.run_coroutine_threadsafe(coro, loop)

        def _finish(f) -> None:
            try:
                res = f.result()
                if on_done:
                    on_done(res)
            except Exception as err:
                log.warning("async command failed: %s", err)
                self.error_occurred.emit(str(err))

        fut.add_done_callback(_finish)

    def call_soon(self, fn: Callable[[], Any]) -> None:
        loop = self._loop
        if loop and loop.is_running():
            loop.call_soon_threadsafe(fn)

    # ---------------------------------------------- typed UI convenience

    def set_power(self, on: bool) -> None:
        self.submit(self.controller.set_power(on))

    def toggle_power(self) -> None:
        self.submit(self.controller.toggle_power())

    def schedule_brightness(self, percent: int) -> None:
        self.call_soon(lambda: self.controller.schedule_brightness(percent))

    def schedule_kelvin(self, kelvin: int) -> None:
        self.call_soon(lambda: self.controller.schedule_kelvin(kelvin))

    def schedule_rgb(self, rgb: tuple[int, int, int]) -> None:
        self.call_soon(lambda: self.controller.schedule_rgb(rgb))

    def set_toggle(self, instance: str, on: bool) -> None:
        self.submit(self.controller.set_toggle(instance, on))

    def set_capability(self, instance: str, value: Any) -> None:
        self.submit(self.controller.set_capability(instance, value))

    def set_segment_rgb(self, segments: list[int], rgb: tuple[int, int, int]) -> None:
        self.submit(self.controller.set_segment_rgb(segments, rgb))

    def set_segment_brightness(self, segments: list[int], percent: int) -> None:
        self.submit(self.controller.set_segment_brightness(segments, percent))

    def activate_scene(self, scene: Scene) -> None:
        self.submit(self.controller.activate_scene(scene))

    def apply_preset(self, preset: Preset) -> None:
        self.submit(self.controller.apply_preset(preset))

    def refresh_now(self) -> None:
        self.submit(self.controller.refresh_state(force_cloud=True, respect_breaker=False))

    def reconfigure(self, new_cfg: Config) -> None:
        self.config = new_cfg
        self.submit(self.controller.reconfigure(new_cfg))

    def send_raw_pt_real_hex(self, lines: list[str]) -> None:
        self.submit(self.controller.send_raw_pt_real_hex(lines))
