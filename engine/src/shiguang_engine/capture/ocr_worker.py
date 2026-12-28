from importlib import import_module
from importlib.metadata import distribution
from inspect import Parameter, signature
from io import BytesIO
import gc
import json
import os
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
from time import monotonic
from typing import Protocol

from PIL import Image

from ..privacy.redaction import PolicyRedactor, redact_result_json
from ..storage.crypto import MediaCryptoError
from ..storage.media import safe_path
from ._bounded import CallSlot
from .frame_buffer import DEFAULT_FRAME_MEMORY_BYTES, OCR_MAX_EDGE, FrameBuffer, prepare_ocr_image


class OCREngine(Protocol):
    def recognize(self, image) -> dict: ...


class OCRUnavailable(RuntimeError):
    pass


class RapidOCRMissing(OCRUnavailable):
    pass


def _model_input(image):
    """Convert an in-memory image for OCR backends without creating a temp file."""

    if isinstance(image, (str, Path)):
        return str(image)
    if isinstance(image, (bytes, bytearray, memoryview)):
        return bytes(image)
    if isinstance(image, Image.Image):
        rgb = image if image.mode == "RGB" else image.convert("RGB")
        try:
            import numpy
        except ImportError:
            return rgb
        return numpy.asarray(rgb)[:, :, ::-1]
    return image


def _prepare_engine_image(image, original_size=None):
    target_size = original_size
    if isinstance(image, Image.Image):
        if target_size is None:
            target_size = image.size
        return prepare_ocr_image(image, OCR_MAX_EDGE), target_size
    if isinstance(image, (str, Path)):
        try:
            with Image.open(image) as opened:
                size = opened.size
                if target_size is None:
                    target_size = size
                if max(size) > OCR_MAX_EDGE:
                    opened.load()
                    return prepare_ocr_image(opened, OCR_MAX_EDGE), target_size
        except (OSError, ValueError):
            pass
    return image, target_size


def _coordinate_scale(original_size, working_size):
    if not original_size or not working_size:
        return 1.0, 1.0
    return original_size[0] / working_size[0], original_size[1] / working_size[1]


def _ocr_lines(outputs, original_size=None, working_size=None):
    scale_x, scale_y = _coordinate_scale(original_size, working_size)
    lines = []
    for text, score, box in outputs:
        points = [
            [round(float(point[0]) * scale_x, 1), round(float(point[1]) * scale_y, 1)]
            for point in box
        ]
        lines.append({"text": str(text), "score": round(float(score), 4), "box": points})
    return lines


def _call_recognize(engine, source, original_size):
    method = getattr(engine, "recognize_with_size", None)
    if callable(method):
        return method(source, original_size=original_size)
    recognize = engine.recognize
    try:
        parameters = signature(recognize).parameters
    except (TypeError, ValueError):
        parameters = {}
    accepts_original = "original_size" in parameters or any(
        parameter.kind is Parameter.VAR_KEYWORD for parameter in parameters.values()
    )
    if accepts_original:
        return recognize(source, original_size=original_size)
    return recognize(source)


def _preload_cuda(ort):
    packages = {
        "nvidia-cuda-runtime-cu12": ("cudart64_12.dll",),
        "nvidia-cublas-cu12": ("cublasLt64_12.dll", "cublas64_12.dll"),
        "nvidia-cudnn-cu12": ("cudnn64_9.dll",),
        "nvidia-cufft-cu12": ("cufft64_11.dll",),
    }
    for package, names in packages.items():
        installed = distribution(package)
        files = {file.name: installed.locate_file(file) for file in installed.files or ()}
        for name in names:
            path = files.get(name)
            if path is None or not path.is_file():
                raise OCRUnavailable("CUDA 12 DLLs are missing from the Python environment")
    ort.preload_dlls(directory="")


class RapidOCREngine:
    def __init__(self, preference="auto"):
        if preference not in ("auto", "cuda", "cpu"):
            raise ValueError("RapidOCR device must be auto, cuda, or cpu")
        self.preference = preference
        self.backend = self.provider = self.fallback_reason = None
        self.model = None

    def _model(self, rapid, ort, cuda):
        root = Path(rapid.__file__).resolve().parent / "models"
        paths = {
            "Det": root / "PP-OCRv6_det_small.onnx",
            "Cls": root / "ch_ppocr_mobile_v2.0_cls_mobile.onnx",
            "Rec": root / "PP-OCRv6_rec_small.onnx",
        }
        if not all(path.is_file() for path in paths.values()):
            raise OCRUnavailable("RapidOCR requires preinstalled PP-OCR detection, classification and recognition models")

        provider = "CUDAExecutionProvider" if cuda else "CPUExecutionProvider"
        memory_limit = 1024 ** 3
        providers = [(provider, {"gpu_mem_limit": memory_limit})] if cuda else [provider]
        run_options = ort.RunOptions()
        run_options.add_run_config_entry(
            "memory.enable_memory_arena_shrinkage",
            "gpu:0;cpu:0" if cuda else "cpu:0",
        )
        thread_count = max(1, min(4, (os.cpu_count() or 4) // 2))

        class Session(ort.InferenceSession):
            def run(self, output_names, input_feed, run_options_override=None):
                return super().run(output_names, input_feed, run_options if run_options_override is None else run_options_override)

        class OfflineRapidOCR(rapid.RapidOCR):
            def _load_config(self, config_path, params):
                config = super()._load_config(config_path, params)
                config._set_flag("allow_objects", True)
                for section, path in paths.items():
                    options = ort.SessionOptions()
                    options.log_severity_level = 4
                    options.intra_op_num_threads = thread_count
                    options.inter_op_num_threads = 1
                    execution_mode = getattr(ort, "ExecutionMode", None)
                    sequential = getattr(execution_mode, "ORT_SEQUENTIAL", None)
                    if sequential is not None:
                        options.execution_mode = sequential
                    session = Session(str(path), sess_options=options, providers=providers)
                    session.disable_fallback()
                    if session.get_providers()[0] != provider:
                        raise OCRUnavailable("ONNX Runtime did not initialize the requested execution provider")
                    if section == "Rec" and not session.get_modelmeta().custom_metadata_map.get("character"):
                        raise OCRUnavailable("Offline RapidOCR recognition model requires an embedded character dictionary")
                    config[section].session = session
                return config

        return OfflineRapidOCR(params={
            "Global.log_level": "error",
            "EngineConfig.onnxruntime.use_cuda": cuda,
            "EngineConfig.onnxruntime.cuda_ep_cfg.gpu_mem_limit": memory_limit,
        })

    def _initialize(self):
        try:
            rapid = import_module("rapidocr")
        except ModuleNotFoundError as error:
            if error.name != "rapidocr":
                raise OCRUnavailable("RapidOCR installation is incomplete") from error
            raise RapidOCRMissing("RapidOCR is optional and must be installed for this backend") from error
        try:
            ort = import_module("onnxruntime")
        except ImportError as error:
            raise OCRUnavailable("RapidOCR requires an installed ONNX Runtime") from error
        if self.preference != "cpu":
            if "CUDAExecutionProvider" in ort.get_available_providers():
                try:
                    _preload_cuda(ort)
                    self.model = self._model(rapid, ort, cuda=True)
                except Exception as error:
                    self.fallback_reason = f"cuda_initialization_failed:{type(error).__name__}"
                    if self.preference == "cuda":
                        raise OCRUnavailable("RapidOCR CUDA initialization failed") from error
                else:
                    self.backend, self.provider = "cuda", "CUDAExecutionProvider"
                    return
            else:
                self.fallback_reason = "cuda_provider_unavailable"
                if self.preference == "cuda":
                    raise OCRUnavailable("RapidOCR requires CUDAExecutionProvider for CUDA mode")
        self.model = self._model(rapid, ort, cuda=False)
        self.backend, self.provider = "cpu", "CPUExecutionProvider"

    def recognize(self, image, *, original_size=None):
        if self.model is None:
            self._initialize()
        source, target_size = _prepare_engine_image(image, original_size)
        output = self.model(_model_input(source))
        working_size = source.size if isinstance(source, Image.Image) else None
        lines = _ocr_lines(
            zip(output.txts or (), output.scores or (),
                output.boxes if output.boxes is not None else (), strict=True),
            target_size, working_size,
        )
        return {"text": "\n".join(line["text"] for line in lines), "lines": lines}

    def recognize_with_size(self, image, *, original_size=None):
        return self.recognize(image, original_size=original_size)

    def release(self):
        self.model = None
        self.backend = self.provider = None
        self.fallback_reason = None
        gc.collect()


class AutoOCREngine:
    def __init__(self, preference="auto", paddle_device=None):
        self.engine = RapidOCREngine(preference)
        self.paddle_device = paddle_device or ("gpu" if preference == "cuda" else "cpu")
        self.fallback_reason = None

    @property
    def provider(self):
        return getattr(self.engine, "provider", None)

    def recognize(self, image, *, original_size=None):
        try:
            return _call_recognize(self.engine, image, original_size)
        except RapidOCRMissing:
            self.fallback_reason = "rapidocr_missing"
            self.engine = PaddleOCREngine(self.paddle_device)
            return _call_recognize(self.engine, image, original_size)

    def recognize_with_size(self, image, *, original_size=None):
        return self.recognize(image, original_size=original_size)

    def release(self):
        release = getattr(self.engine, "release", None)
        if callable(release):
            release()
        gc.collect()


class PaddleOCREngine:
    def __init__(self, device="cpu"):
        if device != "cpu" and not (device == "gpu" or device.startswith("gpu:")):
            raise ValueError("PaddleOCR device must be cpu, gpu, or gpu:<index>")
        self.device = device
        self.model = None

    def recognize(self, image, *, original_size=None):
        if self.model is None:
            try:
                from paddleocr import PaddleOCR
            except ImportError as error:
                raise RuntimeError("PaddleOCR and the matching PaddlePaddle runtime are optional and must be installed") from error
            self.model = PaddleOCR(device=self.device, use_doc_orientation_classify=False,
                                   use_doc_unwarping=False, use_textline_orientation=False)
        source, target_size = _prepare_engine_image(image, original_size)
        pages = [page.json["res"] for page in self.model.predict(_model_input(source))]
        working_size = source.size if isinstance(source, Image.Image) else None
        lines = _ocr_lines(
            (
                (text, score, polygon)
                for page in pages
                for text, score, polygon in zip(
                    page["rec_texts"], page["rec_scores"], page["rec_polys"], strict=True,
                )
            ),
            target_size, working_size,
        )
        return {"text": "\n".join(line["text"] for line in lines), "lines": lines}

    def recognize_with_size(self, image, *, original_size=None):
        return self.recognize(image, original_size=original_size)

    def release(self):
        self.model = None
        gc.collect()


class OCRWorker:
    def __init__(self, storage, engine, event, *, capacity=8, timeout=10, max_attempts=2, slot=None,
                 on_success=None, privacy=None, frame_buffer=None, memory_bytes=DEFAULT_FRAME_MEMORY_BYTES):
        if min(capacity, timeout, max_attempts) <= 0:
            raise ValueError("OCR budgets must be positive")
        self.storage, self.engine, self.event = storage, engine, event
        self.on_success = on_success
        self.privacy = privacy
        self.frame_buffer = frame_buffer if frame_buffer is not None else FrameBuffer(
            capacity=capacity, max_bytes=memory_bytes,
        )
        self.buffer = self.frame_buffer
        self.queue = Queue(maxsize=capacity)
        self.timeout, self.max_attempts = timeout, max_attempts
        self.slot = slot if slot is not None else CallSlot()
        self.closing = Event()
        self.deadline = float("inf")
        self._hibernate_lock = Lock()
        self._hibernating = False
        self._release_requested = False
        self._backend_signature = None
        self.thread = Thread(target=self._run, name="shiguang-ocr", daemon=True)

    def submit(self, identifier, image=None):
        with self._hibernate_lock:
            hibernating = self._hibernating
        if hibernating:
            if image is not None:
                self.frame_buffer.release(identifier)
            self.update(identifier, "skipped", 0, error="")
            return True
        if image is not None:
            stored, reason = self.frame_buffer.put_with_reason(identifier, image)
            if not stored:
                self.event("ocr_skipped_memory_pressure", observation=identifier, reason=reason)
                if reason == "count":
                    self.update(identifier, "failed", 0, error="ocr_queue_full")
                    self.event("ocr_queue_full", observation=identifier)
                else:
                    self.update(identifier, "skipped", 0, error="ocr_skipped_memory_pressure")
                return False
        try:
            self.queue.put_nowait(identifier)
        except Full:
            self.frame_buffer.release(identifier)
            self.update(identifier, "failed", 0, error="ocr_queue_full")
            self.event("ocr_queue_full", observation=identifier)
            return False
        return True

    def _guard(self, identifier):
        if self.privacy is None:
            return None
        record = self.storage.get_observation(identifier)
        if record is None or record.policy_revision < self.privacy.revision:
            return None
        return record

    def update(self, identifier, status, attempts, *, text="", result="{}", error="", elapsed=None,
               policy_revision=None):
        redactor = self.privacy.redactor() if self.privacy is not None else None
        if redactor is not None:
            text = redactor.redact(text, field="ocr_text").text or ""
            result = redact_result_json(redactor, result)
            error = redactor.redact(error, field="error").text or ""
            with self.storage.write() as connection:
                connection.execute(
                    """UPDATE observations SET status=?, attempts=?, text=?, result=?, error=?, elapsed_ms=?,
                       redaction_version=CASE WHEN redaction_version < ? THEN ? ELSE redaction_version END,
                       policy_revision=CASE WHEN ? IS NOT NULL THEN ? ELSE policy_revision END
                       WHERE id=?""",
                    (status, attempts, text, result, error, elapsed, redactor.rules_version,
                     redactor.rules_version, policy_revision, policy_revision, identifier),
                )
            return
        with self.storage.write() as connection:
            connection.execute(
                "UPDATE observations SET status=?, attempts=?, text=?, result=?, error=?, elapsed_ms=? WHERE id=?",
                (status, attempts, text, result, error, elapsed, identifier),
            )

    def _recognize(self, identifier):
        started = monotonic()
        try:
            observation = self.storage.get_observation(identifier)
            if observation is None:
                return
            original_size = (
                (observation.width, observation.height)
                if observation.width is not None and observation.height is not None else None
            )
            if original_size is None:
                original_size = self.frame_buffer.original_size(identifier)
            image = self.frame_buffer.get(identifier)
            if image is None and observation.image is None:
                self.update(identifier, "skipped", 0, error="")
                return
            if image is not None:
                source = image
            elif observation.image.lower().endswith(".sgimg"):
                try:
                    _mime, body = self.storage.media.original(observation.image)
                    source = Image.open(BytesIO(body))
                    source.load()
                except (OSError, MediaCryptoError, ValueError):
                    self.update(identifier, "failed", 0, error="media_unavailable")
                    self.event("ocr_failed", observation=identifier, error="media_unavailable")
                    return
            else:
                source = safe_path(self.storage.root, observation.image)
            error = "ocr_drain_timeout"
            attempts = 0
            for attempt in range(1, self.max_attempts + 1):
                remaining = min(self.timeout, self.deadline - monotonic())
                if remaining <= 0:
                    break
                if self.slot.future is not None and not self.slot.future.done():
                    error = "ocr_backend_busy"
                    break
                attempts = attempt
                self.update(identifier, "running", attempts)
                if self.privacy is not None and not self._guard(identifier):
                    self.update(identifier, "skipped", attempts, error="")
                    return
                try:
                    result = self.slot.invoke(lambda: _call_recognize(self.engine, source, original_size), remaining,
                                              deadline=lambda: self.deadline)
                    text = result["text"]
                    if not isinstance(text, str):
                        raise ValueError("OCR text must be a string")
                    encoded = json.dumps(
                        result, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
                    )
                except TimeoutError:
                    error = "ocr_timeout"
                    self.event(error, observation=identifier, attempt=attempts)
                    break
                except Exception as failure:
                    error = str(failure) if isinstance(failure, OCRUnavailable) or (
                        type(failure) is RuntimeError and str(failure).startswith("PaddleOCR and")) \
                        else f"ocr_error:{type(failure).__name__}"
                    self.event("ocr_attempt_failed", observation=identifier, attempt=attempts, error=error)
                    continue
                if self.privacy is not None:
                    current = self._guard(identifier)
                    if current is None or current.policy_revision < self.privacy.revision:
                        self.update(identifier, "skipped", attempts, error="policy_changed")
                        return
                revision = self.privacy.revision if self.privacy is not None else None
                self.update(identifier, "done", attempts, text=text, result=encoded,
                            elapsed=(monotonic() - started) * 1000, policy_revision=revision)
                if self.on_success is not None:
                    self.on_success()
                provider = getattr(self.engine, "provider", None)
                fallback = getattr(self.engine, "fallback_reason", None)
                if isinstance(self.engine, AutoOCREngine):
                    fallback = fallback or getattr(self.engine.engine, "fallback_reason", None)
                if provider or fallback:
                    signature = (provider, fallback)
                    if signature != self._backend_signature:
                        self._backend_signature = signature
                        self.event(
                            "ocr_backend", observation=identifier,
                            provider=provider, fallback=fallback,
                        )
                return
            self.update(identifier, "failed", attempts, error=error, elapsed=(monotonic() - started) * 1000)
            self.event("ocr_failed", observation=identifier, error=error)
        finally:
            self.frame_buffer.release(identifier)

    def _release_engine(self):
        with self._hibernate_lock:
            if not self._release_requested:
                return
            self._release_requested = False
        release = getattr(self.engine, "release", None)
        if callable(release):
            release()

    def _slot_idle(self):
        future = getattr(self.slot, "future", None)
        return future is None or future.done()

    def hibernate(self):
        with self._hibernate_lock:
            self._hibernating = True
            self._release_requested = True
        drained = []
        while True:
            try:
                identifier = self.queue.get_nowait()
            except Empty:
                break
            self.queue.task_done()
            drained.append(identifier)
        for identifier in drained:
            self.frame_buffer.release(identifier)
            self.update(identifier, "skipped", 0, error="")
        if not self.thread.is_alive() and not self.closing.is_set() and self._slot_idle():
            self._release_engine()

    def resume(self):
        with self._hibernate_lock:
            self._hibernating = False

    def _run(self):
        try:
            while not self.closing.is_set() or not self.queue.empty():
                with self._hibernate_lock:
                    release = self._release_requested
                    hibernating = self._hibernating
                if release and self.queue.empty() and self._slot_idle():
                    self._release_engine()
                    continue
                try:
                    identifier = self.queue.get(timeout=.05)
                except Empty:
                    continue
                with self._hibernate_lock:
                    hibernating = self._hibernating
                if hibernating:
                    self.frame_buffer.release(identifier)
                    self.update(identifier, "skipped", 0, error="")
                    self.queue.task_done()
                    continue
                try:
                    self._recognize(identifier)
                except Exception as error:
                    self.event("ocr_worker_error", observation=identifier, error=type(error).__name__)
                finally:
                    self.queue.task_done()
        finally:
            self.frame_buffer.clear()
            self._release_engine()

    def close(self, deadline):
        self.deadline = deadline
        with self._hibernate_lock:
            self._release_requested = True
        self.closing.set()
        self.thread.join()
