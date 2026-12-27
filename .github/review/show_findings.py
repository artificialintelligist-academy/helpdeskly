"""Show the findings of a review next to the lines they are about.

It reads the report of review.sh and prints one GitHub annotation for each
finding, then writes the whole list in the summary of the job.
"""

import json
import os
import sys
from pathlib import Path

LEVELS = {"important": "warning", "nit": "notice", "pre_existing": "notice"}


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
    output = report.get("structured_output")
    if report["is_error"] or output is None:
        reason = report.get("result") or report.get("subtype") or "no findings list"
        sys.exit(f"::error::The review did not finish: {escape(reason)}")
    for finding in output["findings"]:
        print(annotation(finding))
    print(f"Findings: {len(output['findings'])}. Cost: {report['total_cost_usd']:.2f} USD")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as job_summary:
        job_summary.write(summary(output["findings"]))


if __name__ == "__main__":
    main(sys.argv[1])