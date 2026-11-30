"""Publish pytest failures as GitHub annotations (visible without signing in).

GitHub shows at most 10 annotations of each level per step: the failures are
split between error / warning / notice levels and between two calls
(``--part 1`` and ``--part 2``), i.e. up to 60 failures.
"""

import argparse
import re
from pathlib import Path


def escape(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "").replace("\n", "%0A")


def escape_property(text: str) -> str:
    return escape(text).replace(":", "%3A").replace(",", "%2C")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("report")
    parser.add_argument("--part", type=int, default=1)
    args = parser.parse_args()

    path = Path(args.report)
    lines = path.read_text(errors="replace").splitlines() if path.exists() else []
    failures = [line for line in lines if re.match(r"^(FAILED|ERROR) ", line)]
    # Context: "E   ..." lines of each failure, in order of appearance.
    reasons: dict[str, str] = {}
    current = None
    for line in lines:
        if "short test summary info" in line:
            break
        header = re.match(r"^_{3,} (.+?) _{3,}$", line)
        if header:
            current = header.group(1)
            reasons[current] = ""
        elif current and (line.startswith("E ") or ".py:" in line):
            if len(reasons[current]) < 900:
                reasons[current] += line[:220] + "\n"

    totals = next(
        (
            line
            for line in reversed(lines)
            if " in " in line and re.search(r"\d+ (passed|failed|error)", line)
        ),
        "",
    )
    start = (args.part - 1) * 30
    chunk = failures[start : start + 30]
    if args.part == 1:
        print(
            f"::notice title=pytest totals::{escape(totals.strip('= ') or 'no summary')}"
        )
    for index, line in enumerate(chunk):
        level = ("error", "warning", "notice")[index // 10]
        test = line.split(" ", 1)[1].split(" - ", 1)[0]
        name = test.split("::")[-1]
        detail = reasons.get(name, "")
        print(
            f"::{level} title={escape_property(test)[:200]}::{escape(line[:300] + chr(10) + detail)}"
        )


if __name__ == "__main__":
    main()
