"""Show the findings of a review next to the lines they are about.

It reads the report of review.sh and prints one GitHub annotation for each
finding, then writes the whole list in the summary of the job.
"""

import json
import os
import re
import sys
from pathlib import Path

LEVELS = {"important": "warning", "nit": "notice", "pre_existing": "notice"}
TEXTS = ("file", "severity", "summary", "failure_scenario")


def findings_in(answer: str) -> list[dict]:
    """Read the JSON list of findings that the answer of the review ends with.

    The list is empty when the review found nothing. Other text, even another
    list, can come before it. ValueError means that there is no such list, or
    that it is empty and another list makes it doubtful.
    """
    starts = list(re.finditer(r"^[ \t]*(\[)\s*[\]{]", answer, re.MULTILINE))
    if not starts:
        raise ValueError("no list")
    findings, _ = json.JSONDecoder().raw_decode(answer, starts[-1].start(1))
    if not all(is_finding(item) for item in findings):
        raise ValueError("not a list of findings")
    if not findings and len(starts) > 1:
        raise ValueError("an empty list after another list")
    return findings


def is_finding(item: object) -> bool:
    """Tell whether an item of the list has all that is shown of a finding."""
    return (
        isinstance(item, dict)
        and all(isinstance(item.get(field), str) for field in TEXTS)
        and item["severity"] in LEVELS
        and isinstance(item.get("line"), int)
        and item["line"] >= 1
    )


def escape(text: str) -> str:
    """Write a text the way GitHub reads the message of an annotation."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(text: str) -> str:
    """Write a text the way GitHub reads the file of an annotation."""
    return escape(text).replace(":", "%3A").replace(",", "%2C")


def annotation(finding: dict) -> str:
    level = LEVELS[finding["severity"]]
    file, line = escape_property(finding["file"]), finding["line"]
    message = escape(f"{finding['summary']}\n\n{finding['failure_scenario']}")
    return f"::{level} file={file},line={line},title=Review::{message}"


def summary(findings: list[dict]) -> str:
    if not findings:
        return "### Review\n\nNo problems found.\n"
    sections = [
        f"#### `{finding['file']}:{finding['line']}` ({finding['severity']})\n\n"
        f"{finding['summary']}\n\n{finding['failure_scenario']}\n"
        for finding in findings
    ]
    return "\n".join(["### Review\n", *sections])


def main(report_path: str) -> None:
    text = Path(report_path).read_text()
    if not text.strip():
        sys.exit("::error::The review ended without a report. See its step.")
    report = json.loads(text)
    answer = report.get("result") or report.get("subtype") or "no answer"
    if report["is_error"]:
        sys.exit(f"::error::The review did not finish: {escape(answer)}")
    try:
        findings = findings_in(answer)
    except ValueError:
        print(f"The review answered: {json.dumps(answer)}")
        sys.exit("::error::The review gave no list of findings. See its answer above.")
    for finding in findings:
        print(annotation(finding))
    print(f"Findings: {len(findings)}. Cost: {report['total_cost_usd']:.2f} USD")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as job_summary:
        job_summary.write(summary(findings))


if __name__ == "__main__":
    main(sys.argv[1])