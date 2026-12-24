from concurrent.futures import Future, TimeoutError
from threading import Thread
from time import monotonic


class CallSlot:
    def __init__(self, *, capacity=None):
        self.future = None
        self.capacity = capacity

    def invoke(self, operation, timeout, *, deadline=None):
        if self.future is not None and not self.future.done():
            raise TimeoutError("Previous call is still running")
        future = Future()
        if self.capacity is not None:
            if not self.capacity.acquire(blocking=False):
                raise TimeoutError("Call capacity exhausted")
            future.add_done_callback(lambda _: self.capacity.release())
        self.future = future

        def execute():
            try:
                result = operation()
            except BaseException as error:
                future.set_exception(error)
            else:
                future.set_result(result)

        try:
            Thread(target=execute, daemon=True).start()
        except BaseException:
            future.cancel()
            raise
        if deadline is None:
            return future.result(timeout)
        end = monotonic() + timeout
        while True:
            remaining = min(end, deadline()) - monotonic()
            if remaining <= 0:
                raise TimeoutError("Call deadline exceeded")
            try:
                return future.result(min(remaining, .01))
            except TimeoutError:
                if future.done():
                    return future.result()
