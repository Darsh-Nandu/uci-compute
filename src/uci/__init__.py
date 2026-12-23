import sys

__version__ = "0.1.1"

if sys.platform == "win32":
    raise SystemExit("UCI does not run on Windows itself. Install it inside WSL: https://learn.microsoft.com/windows/wsl/install")
