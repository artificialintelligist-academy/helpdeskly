#!/usr/bin/env bash
# Review the changes of a range of commits, such as origin/main...HEAD, and
# print a JSON report with the answer of the review in result.
set -euo pipefail

range="$1"

# The findings are read from the text of the answer, never with --json-schema.
# That option gives the review a tool to hand in its answer, and what it hands
# in there never comes back: the report says that it found nothing.
#
# Nobody is there to answer a permission prompt, so dontAsk denies whatever
# would need one. Without the tools that edit, the review can only read. With
# the user's settings alone, it loads nothing that the branch brings, such as
# hooks, MCP servers or skills, which Claude Code would run without asking.
exec claude --print "/code-review medium --include-nits --include-pre-existing $range" \
  --model claude-opus-5-5 \
  --tools "Read,Grep,Glob,Bash" \
  --permission-mode dontAsk \
  --setting-sources user \
  --max-budget-usd 2 \
  --output-format json