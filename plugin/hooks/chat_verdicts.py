import json
import shutil
import subprocess
import sys

TIMEOUT = 20


def main():
    raw = sys.stdin.read()
    if not shutil.which("sayso"):
        return 0
    try:
        result = subprocess.run(["sayso", "chat", "answer"], input=raw, capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return 0
    text = result.stdout.strip()
    if result.returncode == 0 and text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
