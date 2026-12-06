import threading
import time
import ctypes
from types import SimpleNamespace

import pytest

from lib.async_strip import AsyncPixelStrip, pixel_uploader


class Backend:
    def __init__(self):
        self.pixels = [0] * 8
        self.frames = []
        self.entered = threading.Event()
        self.release = threading.Event()
        self.cleaned = False
        self.fail = False

    def numPixels(self):
        return len(self.pixels)

    def getBrightness(self):
        return 128

    def setBrightness(self, value):
        pass

    def setPixelColor(self, index, color):
        self.pixels[index] = color

    def show(self):
        if self.fail:
            raise RuntimeError('DMA failed')
        self.frames.append(self.pixels.copy())
        self.entered.set()
        assert self.release.wait(1)

    def _cleanup(self):
        self.cleaned = True


def test_bulk_upload_preserves_rgbw_words_and_does_not_overrun():
    memory = (ctypes.c_uint32 * 5)(0xDEADBEEF, 0, 0, 0, 0xDEADBEEF)
    address = ctypes.addressof(memory) + ctypes.sizeof(ctypes.c_uint32)
    backend = SimpleNamespace(numPixels=lambda: 3, _channel=object())
    ws = SimpleNamespace(ws2811_channel_t_leds_get=lambda channel: address,
                         ws2811_channel_t_count_get=lambda channel: 3)
    upload = pixel_uploader(ws, backend)
    upload([0x00123456, 0x78000000, 0xFFFFFFFF])
    assert list(memory) == [0xDEADBEEF, 0x00123456, 0x78000000, 0xFFFFFFFF, 0xDEADBEEF]
    with pytest.raises(ValueError):
        upload([1, 2, 3, 4])
    assert memory[-1] == 0xDEADBEEF


@pytest.mark.parametrize('address,count', [(0, 8), (123, 7)])
def test_bulk_upload_falls_back_for_invalid_channel(address, count):
    backend = SimpleNamespace(numPixels=lambda: 8, _channel=object())
    ws = SimpleNamespace(ws2811_channel_t_leds_get=lambda channel: address,
                         ws2811_channel_t_count_get=lambda channel: count)
    assert pixel_uploader(ws, backend) is None
    assert pixel_uploader(SimpleNamespace(), backend) is None


def test_worker_bulk_upload_is_serialized_and_records_each_stage():
    from lib.runtime_diagnostics import RuntimeDiagnostics

    backend = Backend()
    backend.release.set()
    diagnostics = RuntimeDiagnostics()
    uploaded = []

    def upload(colors):
        uploaded.append(list(colors))
        backend.pixels[:] = colors

    strip = AsyncPixelStrip(backend, diagnostics=diagnostics,
                           upload_pixels=upload, wait_for_dma=lambda: None)
    try:
        strip.setPixelColor(1, 0x123456)
        strip.show()
        assert backend.entered.wait(1)
    finally:
        strip.close()
    assert uploaded == [[0, 0x123456, 0, 0, 0, 0, 0, 0]]
    assert backend.frames[-1] == [0] * 8
    timings = diagnostics.snapshot()['timings']
    assert {'led_pixel_upload', 'led_render', 'led_dma_wait', 'led_pickup_delay'} <= timings.keys()


def test_transmission_does_not_block_producer_and_close_latches_black():
    backend = Backend()
    strip = AsyncPixelStrip(backend)
    buffers = (id(strip._pixels), id(strip._pending), id(strip._transmit))
    try:
        strip.setPixelColor(0, 123)
        strip.show()
        assert backend.entered.wait(1)
        # Backend is deliberately blocked. Producer must still make progress.
        for n in range(100):
            strip.setPixelColor(0, n)
            strip.show()
        assert buffers == (id(strip._pixels), id(strip._pending), id(strip._transmit))
    finally:
        backend.release.set()
        strip.close()
    assert backend.cleaned
    assert backend.frames[-1] == [0] * 8
    strip.setPixelColor(0, 255)
    strip.show()
    assert strip.getPixels() == [0] * 8
    strip.close()


def test_frame_submissions_are_counted_while_a_transfer_is_in_flight():
    from lib.runtime_diagnostics import RuntimeDiagnostics

    backend = Backend()
    backend.release.set()
    dma_entered = threading.Event()
    dma_release = threading.Event()
    diagnostics = RuntimeDiagnostics()

    def wait_for_dma():
        dma_entered.set()
        assert dma_release.wait(1)

    strip = AsyncPixelStrip(backend, diagnostics=diagnostics, wait_for_dma=wait_for_dma)
    try:
        strip.show()
        assert dma_entered.wait(1)
        strip.setBrightness(100)
        strip.show()

        counters = diagnostics.snapshot()['counters']
        assert counters['led_frame_submissions'] == 3
        assert counters.get('hardware_frames', 0) == 0
    finally:
        dma_release.set()
        strip.close()
    assert 1 <= diagnostics.snapshot()['counters']['hardware_frames'] <= 2


def test_static_brightness_is_transmitted_once_without_publishing_staged_pixels():
    backend = Backend()
    brightness = []
    backend.setBrightness = brightness.append
    backend.release.set()
    strip = AsyncPixelStrip(backend, wait_for_dma=lambda: None)
    try:
        strip.setPixelColor(2, 0x123456)
        strip.show()
        assert backend.entered.wait(1)
        backend.entered.clear()
        strip.setPixelColor(3, 0xFFFFFF)
        strip.setBrightness(51)
        assert backend.entered.wait(1)
        assert backend.frames[-1] == [0, 0, 0x123456, 0, 0, 0, 0, 0]
        assert brightness == [128, 51]

        backend.entered.clear()
        strip.setBrightness(51)
        assert not backend.entered.wait(0.03)
        strip.set_output_enabled(False)
        assert backend.entered.wait(1)
        assert backend.frames[-1] == [0] * 8

        backend.entered.clear()
        strip.setBrightness(200)
        assert not backend.entered.wait(0.03)
        strip.set_output_enabled(True)
        strip.show()
        assert backend.entered.wait(1)
        assert backend.frames[-1] == [0] * 8
        assert brightness[-1] == 200
    finally:
        strip.close()
    assert backend.cleaned


def test_disable_invalidates_a_dequeued_brightness_frame_before_hardware_starts():
    class HardwareGate:
        def __init__(self):
            self.blocked = threading.Event()
            self.release = threading.Event()
            self.enabled = False

        def __enter__(self):
            if self.enabled and not self.blocked.is_set():
                self.blocked.set()
                assert self.release.wait(1)

        def __exit__(self, *_):
            pass

    backend = Backend()
    backend.release.set()
    strip = AsyncPixelStrip(backend, wait_for_dma=lambda: None)
    gate = HardwareGate()
    strip._hardware_lock = gate
    try:
        strip.setPixelColor(2, 0x123456)
        strip.show()
        assert backend.entered.wait(1)
        backend.entered.clear()
        gate.enabled = True
        strip.setBrightness(100)
        assert gate.blocked.wait(1)
        strip.set_output_enabled(False)
        strip.blackout(show=False)  # The mode setter clears software owners next.
        gate.release.set()
        assert backend.entered.wait(1)
        assert backend.frames[1:] == [[0] * 8]
    finally:
        gate.release.set()
        strip.close()


def test_worker_failure_reaches_supervisor():
    backend = Backend()
    backend.fail = True
    strip = AsyncPixelStrip(backend)
    strip.show()
    strip._thread.join(1)
    try:
        strip.check_health()
    except RuntimeError:
        pass
    else:
        raise AssertionError('worker error hidden')
    backend.fail = False
    backend.release.set()
    strip.close()
    assert backend.cleaned
