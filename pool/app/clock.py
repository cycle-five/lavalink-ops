"""The only place in ``pool/app`` that reads the wall clock.

All times are integer Unix seconds. Tests patch ``clock.now``.
"""

import time


def now() -> int:
    return int(time.time())
