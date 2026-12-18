import time, functools, logging

logger = logging.getLogger("timing")


def timed(label):
    """Logs how long a function takes. Does not change what it returns."""

    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            t0 = time.perf_counter()
            try:
                return fn(*a, **kw)
            finally:
                ms = (time.perf_counter() - t0) * 1000
                extra = kw.get("call_type")
                name = f"{label}:{extra}" if extra else label
                logger.info(f"[TIMING] {name} {ms:.0f}ms")

        return wrapper

    return deco
