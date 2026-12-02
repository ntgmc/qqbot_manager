"""Disposable regex worker; invoked by qa.py with the isolated Python interpreter."""

import json
import re
import sys


def main() -> None:
    patterns, text, fullmatch = json.load(sys.stdin)
    match = re.fullmatch if fullmatch else re.search
    matches = []
    for index, pattern, flags in patterns:
        try:
            if match(pattern, text, flags) is not None:
                matches.append(index)
        except re.error:
            continue
    json.dump(matches, sys.stdout)


if __name__ == "__main__":
    main()
