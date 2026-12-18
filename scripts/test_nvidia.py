"""Send "Reply with OK" to NVIDIA and print the reply (streamed), with timing and token usage.

    uv run python scripts/test_nvidia.py                  # the default model
    uv run python scripts/test_nvidia.py some/model-id    # another model
"""

import logging
import sys
import time

from local_wisper import nvidia_client
from local_wisper.config import load_env

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
for noisy in ("httpx", "httpx2", "openai"):
    logging.getLogger(noisy).setLevel(logging.WARNING)
load_env()
model = sys.argv[1] if len(sys.argv) > 1 else nvidia_client.DEFAULT_MODEL
print(f"model: {model}")
started = time.monotonic()
try:
    pieces = nvidia_client.chat([{"role": "user", "content": "Reply with OK"}], model=model, stream=True)
    print("reply: ", end="", flush=True)
    for piece in pieces:
        print(piece, end="", flush=True)
    print(f"\ntook {time.monotonic() - started:.1f}s")
except nvidia_client.NvidiaError as exc:
    print(f"\nFAILED after {time.monotonic() - started:.1f}s: {exc}")
    sys.exit(1)
