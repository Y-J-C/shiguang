import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from shiguang_engine.capture import ocr_worker
from shiguang_engine.capture.ocr_worker import AutoOCREngine, OCRUnavailable, RapidOCREngine
from shiguang_engine.mcp.tools import Scope, Tools
from shiguang_engine.storage import Storage


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    root = tmp_path / "models"
    root.mkdir()
    for filename in ("PP-OCRv6_det_small.onnx", "PP-OCRv6_rec_small.onnx", "ch_ppocr_mobile_v2.0_cls_mobile.onnx"):
        (root / filename).touch()
    sessions = []
    preload = []

    class Config(dict):
        def _set_flag(self, name, value):
            assert (name, value) == ("allow_objects", True)

    class Model:
        def __init__(self, params):
            self.config = self._load_config(None, params)

        def _load_config(self, config_path, params):
            return Config({section: SimpleNamespace() for section in ("Det", "Cls", "Rec")}, params=params)

        def __call__(self, image):
            self.config["Det"].session.run([], {})
            return SimpleNamespace(txts=("offline sample",), scores=(.9,),
                                   boxes=(((1, 2), (9, 2), (9, 8), (1, 8)),))

    class Session:
        def __init__(self, path, *, sess_options, providers):
            assert Path(path).is_file()
            self.providers = providers
            self.sess_options = sess_options
            self.fallback_disabled = False
            sessions.append(self)

        def get_providers(self):
            return [provider[0] if isinstance(provider, tuple) else provider for provider in self.providers]

        def get_modelmeta(self):
            return SimpleNamespace(custom_metadata_map={"character": "A\nB"})

        def disable_fallback(self):
            self.fallback_disabled = True

        def run(self, outputs, feeds, options):
            self.options = options

    class RunOptions(dict):
        def add_run_config_entry(self, key, value):
            self[key] = value

    rapid = SimpleNamespace(RapidOCR=Model, __file__=str(tmp_path / "__init__.py"))
    ort = SimpleNamespace(InferenceSession=Session, SessionOptions=SimpleNamespace, RunOptions=RunOptions,
                          ExecutionMode=SimpleNamespace(ORT_SEQUENTIAL="sequential"),
                          get_available_providers=lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"])
    monkeypatch.setattr(ocr_worker, "import_module", {"rapidocr": rapid, "onnxruntime": ort}.__getitem__)
    monkeypatch.setattr(ocr_worker, "_preload_cuda", preload.append)
    return ort, sessions, preload


def test_rapidocr_cuda_and_mcp_lines(runtime, tmp_path):
    ort, sessions, preload = runtime
    engine = RapidOCREngine()
    result = engine.recognize(tmp_path / "frame.jpg")
    assert preload == [ort]
    assert engine.backend == "cuda" and engine.provider == "CUDAExecutionProvider"
    assert len(sessions) == 3
    for session in sessions:
        assert session.providers == [("CUDAExecutionProvider", {"gpu_mem_limit": 1024 ** 3})]
        assert session.fallback_disabled
        assert session.sess_options.intra_op_num_threads == max(1, min(4, (os.cpu_count() or 4) // 2))
        assert session.sess_options.inter_op_num_threads == 1
        assert session.sess_options.execution_mode == "sequential"
    assert sessions[0].options == {"memory.enable_memory_arena_shrinkage": "gpu:0;cpu:0"}
    assert engine.model.config["params"]["EngineConfig.onnxruntime.use_cuda"]
    assert result == {"text": "offline sample", "lines": [
        {"text": "offline sample", "score": .9, "box": [[1., 2.], [9., 2.], [9., 8.], [1., 8.]]}
    ]}

    import json
    from time import time
    from PIL import Image

    store = Storage(tmp_path / "data")
    now = int(time() * 1000)
    store.add_session("synthetic", now, "synthetic", 0)
    identifier = store.record_frame(Image.new("RGB", (10, 10)), session="synthetic", display="test", start_ms=now)
    with store.write() as connection:
        connection.execute("UPDATE observations SET status='done', text=?, result=? WHERE id=?",
                           (result["text"], json.dumps(result), identifier))
    lines = Tools(store).ocr_lines(Scope("shiguang-synthetic-v1", hours=1, text=True), lambda: None,
                                  record_id=identifier)
    assert lines["items"][0]["box"] == result["lines"][0]["box"]
    assert lines["items"][0]["confidence"] == .9


def test_rapidocr_cpu_fallback_and_strict_cuda(runtime, monkeypatch, tmp_path):
    ort, sessions, _ = runtime

    def missing_cuda(_):
        raise OSError("missing DLL")

    monkeypatch.setattr(ocr_worker, "_preload_cuda", missing_cuda)
    engine = RapidOCREngine()
    engine.recognize(tmp_path / "frame.jpg")
    assert engine.provider == "CPUExecutionProvider"
    assert engine.fallback_reason == "cuda_initialization_failed:OSError"
    assert all(session.providers == ["CPUExecutionProvider"] for session in sessions)
    assert sessions[0].options == {"memory.enable_memory_arena_shrinkage": "cpu:0"}
    with pytest.raises(OCRUnavailable, match="CUDA initialization failed"):
        RapidOCREngine("cuda").recognize(tmp_path / "frame.jpg")
    ort.get_available_providers = lambda: ["CPUExecutionProvider"]
    engine = RapidOCREngine()
    engine.recognize(tmp_path / "frame.jpg")
    assert engine.fallback_reason == "cuda_provider_unavailable"


def test_rapidocr_missing_dependency_and_auto_paddle(monkeypatch, tmp_path):
    def missing(name):
        raise ModuleNotFoundError(name, name=name)

    monkeypatch.setattr(ocr_worker, "import_module", missing)
    with pytest.raises(OCRUnavailable, match="RapidOCR is optional"):
        RapidOCREngine().recognize(tmp_path / "frame.jpg")
    fallback = SimpleNamespace(recognize=lambda path: {"text": "", "lines": []})
    monkeypatch.setattr(ocr_worker, "PaddleOCREngine", lambda device: fallback)
    engine = AutoOCREngine()
    assert engine.recognize(tmp_path / "frame.jpg") == {"text": "", "lines": []}
    assert engine.fallback_reason == "rapidocr_missing"


def test_rapidocr_release_frees_model_and_reloads_lazily(runtime, tmp_path):
    _ort, sessions, _preload = runtime
    engine = RapidOCREngine()
    engine.recognize(tmp_path / "frame.jpg")
    assert len(sessions) == 3
    engine.release()
    assert engine.model is None
    engine.recognize(tmp_path / "frame.jpg")
    assert len(sessions) == 6


def test_rapidocr_scales_high_resolution_and_rounds_restored_coordinates(monkeypatch):
    seen = []

    class Model:
        def __call__(self, image):
            seen.append(image)
            return SimpleNamespace(
                txts=("synthetic",), scores=(.123456,),
                boxes=(((10.04, 20.06), (100.04, 20.06), (100.04, 60.06), (10.04, 60.06)),),
            )

    monkeypatch.setattr(ocr_worker, "_model_input", lambda image: image)
    engine = RapidOCREngine()
    engine.model = Model()
    result = engine.recognize(Image.new("RGB", (3840, 2160)), original_size=(3840, 2160))
    assert seen[0].size == (1920, 1080)
    assert result["text"] == "synthetic"
    assert result["lines"][0]["score"] == .1235
    assert result["lines"][0]["box"][0] == [20.1, 40.1]

    seen.clear()
    result = engine.recognize(Image.new("RGB", (1920, 1080)), original_size=(3840, 2160))
    assert seen[0].size == (1920, 1080)
    assert result["lines"][0]["box"][0] == [20.1, 40.1]
