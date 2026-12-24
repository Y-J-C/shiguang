"""Bounded in-memory image storage for capture OCR."""

from __future__ import annotations

from collections import OrderedDict
from threading import Lock

from PIL import Image


DEFAULT_FRAME_MEMORY_BYTES = 128 * 1024 * 1024
OCR_MAX_EDGE = 1920


def prepare_ocr_image(image, max_edge: int = OCR_MAX_EDGE):
    if not isinstance(image, Image.Image):
        return image
    width, height = image.size
    longest = max(width, height)
    if longest <= max_edge:
        return image
    scale = max_edge / longest
    target = (max(1, round(width * scale)), max(1, round(height * scale)))
    return image.resize(target, Image.Resampling.BILINEAR)


def estimate_image_bytes(image) -> int:
    width = getattr(image, "width", None)
    height = getattr(image, "height", None)
    if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
        getbands = getattr(image, "getbands", None)
        channels = len(getbands()) if callable(getbands) else 4
        return width * height * max(1, channels)
    if isinstance(image, (bytes, bytearray, memoryview)):
        return len(image)
    shape = getattr(image, "shape", None)
    if isinstance(shape, tuple) and shape and all(isinstance(size, int) and size > 0 for size in shape):
        total = 1
        for size in shape:
            total *= size
        return total
    raise TypeError("Unsupported in-memory OCR image")


class FrameBuffer:
    """Keep pending and in-flight OCR images bounded by both task count and bytes."""

    def __init__(self, capacity: int = 32, max_bytes: int = DEFAULT_FRAME_MEMORY_BYTES,
                 max_edge: int | None = OCR_MAX_EDGE):
        if type(capacity) is not int or capacity <= 0:
            raise ValueError("FrameBuffer capacity must be a positive integer")
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ValueError("FrameBuffer max_bytes must be a positive integer")
        if max_edge is not None and (type(max_edge) is not int or max_edge <= 0):
            raise ValueError("FrameBuffer max_edge must be a positive integer or None")
        self.capacity = capacity
        self.max_bytes = max_bytes
        self.max_edge = max_edge
        self._items: OrderedDict[int, tuple[object, int, tuple[int, int] | None]] = OrderedDict()
        self._bytes = 0
        self._lock = Lock()

    @property
    def bytes(self) -> int:
        with self._lock:
            return self._bytes

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)

    def __contains__(self, identifier: int) -> bool:
        with self._lock:
            return identifier in self._items

    def put_with_reason(self, identifier: int, image) -> tuple[bool, str | None]:
        if type(identifier) is not int or identifier < 0:
            raise ValueError("FrameBuffer identifier must be a nonnegative integer")
        original_size = image.size if isinstance(image, Image.Image) else None
        if self.max_edge is not None:
            image = prepare_ocr_image(image, self.max_edge)
        size = estimate_image_bytes(image)
        with self._lock:
            previous = self._items.pop(identifier, None)
            if previous is not None:
                self._bytes -= previous[1]
            if size > self.max_bytes:
                if previous is not None:
                    self._items[identifier] = previous
                    self._bytes += previous[1]
                return False, "bytes"
            if len(self._items) >= self.capacity:
                if previous is not None:
                    self._items[identifier] = previous
                    self._bytes += previous[1]
                return False, "count"
            if self._bytes + size > self.max_bytes:
                if previous is not None:
                    self._items[identifier] = previous
                    self._bytes += previous[1]
                return False, "bytes"
            self._items[identifier] = (image, size, original_size)
            self._bytes += size
            return True, None

    def put(self, identifier: int, image) -> bool:
        return self.put_with_reason(identifier, image)[0]

    def add(self, identifier: int, image) -> bool:
        return self.put(identifier, image)

    def get(self, identifier: int):
        with self._lock:
            item = self._items.get(identifier)
            return item[0] if item is not None else None

    def original_size(self, identifier: int):
        with self._lock:
            item = self._items.get(identifier)
            return item[2] if item is not None else None

    def pop(self, identifier: int):
        with self._lock:
            item = self._items.pop(identifier, None)
            if item is None:
                return None
            self._bytes -= item[1]
            return item[0]

    def release(self, identifier: int) -> bool:
        return self.pop(identifier) is not None

    def discard(self, identifier: int) -> bool:
        return self.release(identifier)

    def clear(self) -> int:
        with self._lock:
            count = len(self._items)
            self._items.clear()
            self._bytes = 0
            return count
