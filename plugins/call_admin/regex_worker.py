"""Match owner-configured reminder regexes in a disposable isolated process."""

import json
import re
import sys


if __name__ == "__main__":
    patterns, text = json.load(sys.stdin)
    try:
        matched = any(re.match(pattern, text) is not None for pattern in patterns)
    except re.error:
        matched = False
    sys.stdout.write("1" if matched else "0")
