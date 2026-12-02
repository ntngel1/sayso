import shutil
import subprocess
import sys


if __name__ == "__main__":
    sys.exit(subprocess.call(["sayso", "hook", "guard"]) if shutil.which("sayso") else 0)
