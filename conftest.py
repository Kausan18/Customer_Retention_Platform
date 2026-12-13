import sys
from pathlib import Path

# Add the repo root to sys.path so pytest can import app/, frontend/, etc.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import os


def _load_dotenv_for_tests():
    env_path = Path(__file__).resolve().parent / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


_load_dotenv_for_tests()