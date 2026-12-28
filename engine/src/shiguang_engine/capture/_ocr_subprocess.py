"""Isolated OCR subprocess runner and parent-side proxy.

Running ONNX Runtime / CUDA inside a dedicated child process ensures that
game-mode hibernation (`release()`) terminates the child process so the OS and
GPU driver immediately reclaim 100% of CUDA context, cuDNN buffers, and RAM.
"""

from __future__ import annotations

import argparse
import atexit
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
from threading import Lock
import weakref

from PIL import Image

from .frame_buffer import OCR_MAX_EDGE, prepare_ocr_image


_HEADER_STRUCT = struct.Struct(">I")
_MAX_HEADER_BYTES = 1024 * 1024
_MAX_PAYLOAD_BYTES = 64 * 1024 * 1024
_CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def _read_exact(stream, size: int) -> bytes:
    if size == 0:
        return b""
    chunks = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            raise EOFError("Unexpected EOF on OCR subprocess stream")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _write_frame(stream, header: dict, payload: bytes = b"") -> None:
    encoded = json.dumps(
        header, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
    ).encode("utf-8")
    stream.write(_HEADER_STRUCT.pack(len(encoded)))
    stream.write(encoded)
    if payload:
        stream.write(payload)
    stream.flush()


def _read_frame(stream) -> tuple[dict, bytes]:
    raw_len = stream.read(_HEADER_STRUCT.size)
    if not raw_len:
        raise EOFError("OCR subprocess stream closed")
    if len(raw_len) < _HEADER_STRUCT.size:
        raise EOFError("Truncated header length on OCR subprocess stream")
    (header_len,) = _HEADER_STRUCT.unpack(raw_len)
    if header_len <= 0 or header_len > _MAX_HEADER_BYTES:
        raise ValueError(f"Invalid OCR frame header length: {header_len}")
    header = json.loads(_read_exact(stream, header_len).decode("utf-8"))
    payload_len = int(header.get("payload_len", 0) or 0)
    if payload_len < 0 or payload_len > _MAX_PAYLOAD_BYTES:
        raise ValueError(f"Invalid OCR frame payload length: {payload_len}")
    payload = _read_exact(stream, payload_len) if payload_len else b""
    return header, payload


def _terminate_process(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        if proc.stdin is not None and not proc.stdin.closed:
            try:
                _write_frame(proc.stdin, {"op": "shutdown", "payload_len": 0})
            except Exception:
                pass
            try:
                proc.stdin.close()
            except Exception:
                pass
        if proc.poll() is None:
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                if sys.platform == "win32":
                    try:
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            creationflags=_CREATE_NO_WINDOW,
                            timeout=3.0,
                            check=False,
                        )
                    except Exception:
                        pass
                try:
                    proc.terminate()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    try:
                        proc.wait(timeout=1.5)
                    except Exception:
                        pass
    finally:
        for pipe in (proc.stdin, proc.stdout):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass


class SubprocessOCREngine:
    """Proxy OCREngine that runs OCR in an on-demand isolated Python child."""

    def __init__(
        self,
        *,
        backend: str = "auto",
        device: str = "auto",
        paddle_device: str | None = None,
        python_executable: str | None = None,
        extra_args: tuple[str, ...] = (),
    ):
        if backend not in ("auto", "rapidocr", "paddle", "synthetic"):
            raise ValueError("Unknown OCR backend")
        if device not in ("auto", "cuda", "cpu"):
            raise ValueError("RapidOCR device must be auto, cuda, or cpu")
        resolved_paddle = paddle_device or ("gpu" if device == "cuda" else "cpu")
        if resolved_paddle != "cpu" and not (
            resolved_paddle == "gpu" or resolved_paddle.startswith("gpu:")
        ):
            raise ValueError("PaddleOCR device must be cpu, gpu, or gpu:<index>")
        self.ocr_backend = backend
        self.device = device
        self.paddle_device = resolved_paddle
        self.python_executable = python_executable or sys.executable
        self.extra_args = tuple(extra_args)
        self.provider: str | None = None
        self.fallback_reason: str | None = None
        self._lock = Lock()
        self._proc: subprocess.Popen | None = None
        weakref.finalize(self, _terminate_process_ref, weakref.ref(self))
        atexit.register(_atexit_release, weakref.ref(self))

    @property
    def pid(self) -> int | None:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return None
        return proc.pid

    def _spawn_locked(self) -> subprocess.Popen:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._close_proc_locked()
        cmd = [
            self.python_executable,
            "-B",
            "-m",
            "shiguang_engine.capture._ocr_subprocess",
            "--backend",
            self.ocr_backend,
            "--device",
            self.device,
            "--paddle-device",
            self.paddle_device,
            *self.extra_args,
        ]
        kwargs = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "bufsize": 0,
        }
        if _CREATE_NO_WINDOW:
            kwargs["creationflags"] = _CREATE_NO_WINDOW
        self._proc = subprocess.Popen(cmd, **kwargs)
        return self._proc

    def _close_proc_locked(self) -> None:
        proc = self._proc
        self._proc = None
        _terminate_process(proc)

    def _encode_request(self, image, original_size) -> tuple[dict, bytes]:
        if isinstance(image, (str, Path)):
            header = {
                "op": "recognize",
                "source": "path",
                "path": str(image),
                "payload_len": 0,
            }
            if original_size:
                header["orig_w"], header["orig_h"] = int(original_size[0]), int(original_size[1])
            return header, b""
        if isinstance(image, (bytes, bytearray, memoryview)):
            payload = bytes(image)
            header = {
                "op": "recognize",
                "source": "bytes",
                "payload_len": len(payload),
            }
            if original_size:
                header["orig_w"], header["orig_h"] = int(original_size[0]), int(original_size[1])
            return header, payload
        if isinstance(image, Image.Image):
            target_size = original_size or image.size
            prepared = prepare_ocr_image(image, OCR_MAX_EDGE)
            rgb = prepared if prepared.mode == "RGB" else prepared.convert("RGB")
            payload = rgb.tobytes()
            header = {
                "op": "recognize",
                "source": "rgb",
                "width": rgb.width,
                "height": rgb.height,
                "orig_w": int(target_size[0]),
                "orig_h": int(target_size[1]),
                "payload_len": len(payload),
            }
            return header, payload
        raise TypeError(f"Unsupported OCR image type: {type(image).__name__}")

    def recognize(self, image, *, original_size=None) -> dict:
        from .ocr_worker import OCRUnavailable, RapidOCRMissing

        header, payload = self._encode_request(image, original_size)
        with self._lock:
            proc = self._spawn_locked()
            try:
                assert proc.stdin is not None and proc.stdout is not None
                _write_frame(proc.stdin, header, payload)
                response, _ = _read_frame(proc.stdout)
            except (OSError, EOFError, ValueError) as error:
                self._close_proc_locked()
                raise OCRUnavailable("OCR subprocess crashed or disconnected") from error

        self.provider = response.get("provider")
        self.fallback_reason = response.get("fallback_reason")
        if response.get("ok"):
            return response["result"]
        error_type = response.get("error_type") or "RuntimeError"
        message = response.get("message") or "OCR subprocess failed"
        if error_type == "RapidOCRMissing":
            raise RapidOCRMissing(message)
        if error_type == "OCRUnavailable":
            raise OCRUnavailable(message)
        raise RuntimeError(message)

    def recognize_with_size(self, image, *, original_size=None) -> dict:
        return self.recognize(image, original_size=original_size)

    def release(self) -> None:
        with self._lock:
            self._close_proc_locked()
            self.provider = None
            self.fallback_reason = None


def _terminate_process_ref(ref) -> None:
    engine = ref()
    if engine is not None:
        _terminate_process(getattr(engine, "_proc", None))


def _atexit_release(ref) -> None:
    engine = ref()
    if engine is not None:
        try:
            engine.release()
        except Exception:
            pass


class _SyntheticOCREngine:
    """Deterministic in-child test engine (avoids loading real RapidOCR in unit tests)."""

    def __init__(self):
        self.provider = "SyntheticSubprocessProvider"
        self.fallback_reason = None

    def recognize(self, image, *, original_size=None):
        if isinstance(image, Image.Image):
            width, height = image.size
        else:
            width, height = 0, 0
        orig = original_size or (width, height)
        return {
            "text": f"synthetic:{width}x{height}:{orig[0]}x{orig[1]}",
            "lines": [
                {
                    "text": f"synthetic:{width}x{height}:{orig[0]}x{orig[1]}",
                    "score": 1.0,
                    "box": [[0.0, 0.0], [float(orig[0]), 0.0], [float(orig[0]), float(orig[1])], [0.0, float(orig[1])]],
                }
            ],
        }

    def release(self):
        pass


def _build_child_engine(backend: str, device: str, paddle_device: str):
    from .ocr_worker import AutoOCREngine, PaddleOCREngine, RapidOCREngine

    if backend == "synthetic":
        return _SyntheticOCREngine()
    if backend == "auto":
        return AutoOCREngine(device, paddle_device)
    if backend == "rapidocr":
        return RapidOCREngine(device)
    if backend == "paddle":
        return PaddleOCREngine(paddle_device)
    raise ValueError("Unknown OCR backend")


def _child_metadata(engine) -> tuple[str | None, str | None]:
    from .ocr_worker import AutoOCREngine

    provider = getattr(engine, "provider", None)
    fallback = getattr(engine, "fallback_reason", None)
    if isinstance(engine, AutoOCREngine):
        fallback = fallback or getattr(engine.engine, "fallback_reason", None)
    return provider, fallback


def _serve_stdio(backend: str, device: str, paddle_device: str) -> int:
    # Detach protocol stdout from fd 1 so C/CUDA/Python library prints never corrupt frames.
    proto_fd = os.dup(1)
    devnull_fd = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull_fd, 1)
    finally:
        os.close(devnull_fd)
    sys.stdout = open(os.devnull, "w", encoding="utf-8")

    proto_in = os.fdopen(os.dup(0), "rb", buffering=0)
    proto_out = os.fdopen(proto_fd, "wb", buffering=0)

    engine = _build_child_engine(backend, device, paddle_device)
    try:
        while True:
            try:
                header, payload = _read_frame(proto_in)
            except EOFError:
                break
            op = header.get("op")
            if op == "shutdown":
                break
            if op != "recognize":
                _write_frame(proto_out, {
                    "ok": False, "error_type": "ValueError",
                    "message": f"Unknown op: {op}", "payload_len": 0,
                })
                continue
            try:
                source_kind = header.get("source")
                orig_w = header.get("orig_w")
                orig_h = header.get("orig_h")
                original_size = (int(orig_w), int(orig_h)) if orig_w is not None and orig_h is not None else None
                if source_kind == "rgb":
                    image = Image.frombytes("RGB", (int(header["width"]), int(header["height"])), payload)
                elif source_kind == "path":
                    image = Path(header["path"])
                elif source_kind == "bytes":
                    image = payload
                else:
                    raise ValueError(f"Unknown source kind: {source_kind}")
                result = engine.recognize(image, original_size=original_size)
                provider, fallback = _child_metadata(engine)
                _write_frame(proto_out, {
                    "ok": True,
                    "result": result,
                    "provider": provider,
                    "fallback_reason": fallback,
                    "payload_len": 0,
                })
            except Exception as error:
                provider, fallback = _child_metadata(engine)
                _write_frame(proto_out, {
                    "ok": False,
                    "error_type": type(error).__name__,
                    "message": str(error),
                    "provider": provider,
                    "fallback_reason": fallback,
                    "payload_len": 0,
                })
    finally:
        release = getattr(engine, "release", None)
        if callable(release):
            try:
                release()
            except Exception:
                pass
        for stream in (proto_in, proto_out):
            try:
                stream.close()
            except Exception:
                pass
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Shiguang isolated OCR subprocess")
    parser.add_argument("--backend", default="auto", choices=("auto", "rapidocr", "paddle", "synthetic"))
    parser.add_argument("--device", default="auto", choices=("auto", "cuda", "cpu"))
    parser.add_argument("--paddle-device", default="cpu")
    args = parser.parse_args(argv)
    return _serve_stdio(args.backend, args.device, args.paddle_device)


if __name__ == "__main__":
    raise SystemExit(main())
