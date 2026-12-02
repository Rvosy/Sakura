from __future__ import annotations

import os
import sys


os.write(2, b"crash diagnostic token=must-not-leak\n")
raise SystemExit(42)
