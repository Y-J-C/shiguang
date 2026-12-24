import json
from tempfile import TemporaryDirectory
from threading import Thread

from PIL import Image

from shiguang_engine.api.server import LocalServer
from shiguang_engine.mcp.server import Service
from shiguang_engine.mcp.tools import Scope, Tools
from shiguang_engine.storage.database import Storage

with TemporaryDirectory(prefix="shiguang-desktop-test-", dir=".") as directory:
    storage = Storage(directory)
    storage.add_session("synthetic", 1000, "test", 1)
    storage.record_frame(Image.new("RGB", (20, 15)), session="synthetic", display="test",
                         start_ms=1000, end_ms=1100, app_name="Synthetic editor",
                         ui_text="Synthetic UIA", text="Synthetic OCR", trigger_kind="timer", ocr_decision="run")
    scope = Scope("shiguang-synthetic-v1", fixed=(0, 2000))
    mcp = Service(Tools(storage), lambda: scope)
    with LocalServer(storage, mcp=mcp) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            print(json.dumps({"baseUrl": server.url, "token": server.token}), flush=True)
            input()
        except EOFError:
            pass
        finally:
            server.shutdown()
            thread.join()
