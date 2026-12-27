#!/usr/bin/env bash
# Review the changes of a range of commits, such as origin/main...HEAD, and
# print a JSON report with the findings in structured_output.
set -euo pipefail

range="$1"
folder="$(dirname "${BASH_SOURCE[0]}")"

# Nobody is there to answer a permission prompt, so dontAsk denies whatever
# would need one. Without the tools that edit, the review can only read. With
# the user's settings alone, it loads nothing that the branch brings, such as
# hooks, MCP servers or skills, which Claude Code would run without asking.
exec claude --print "Run the code-review skill with the arguments: medium $range
Then return every finding it reports, without changing or adding any." \
  --model claude-opus-5-5 \
  --tools "Read,Grep,Glob,Bash,Skill" \
  --permission-mode dontAsk \
  --setting-sources user \
  --max-budget-usd 2 \
  --output-format json \
  --json-schema "$(cat "$folder/findings.schema.json")"