#!/usr/bin/env bash
# Prints a Markdown link for each PR: `- [repo#123 - Title](https://github.com/owner/repo/pull/123)`
#
# Usage: git-pr-generate-markdown-link.sh [PR_URL|PR_NUMBER|BRANCH ...]
#
# With no arguments, uses the PR for the current branch of the repo in the current directory.

set -e

if ! command -v gh >/dev/null 2>&1
then
	echo "Error: gh (the GitHub CLI) is not installed" >&2
	exit 1
fi

# Square brackets in the title become round ones, since escaped brackets still render badly inside link text.
# A backslash is doubled, so a trailing one can't escape the link's closing bracket.
template='"- [" + (.url | split("/")[-3]) + "#" + (.number | tostring) + " - "
	+ (.title | gsub("\\\\"; "\\\\") | gsub("\\["; "(") | gsub("\\]"; ")")) + "](" + .url + ")"'

if [ "$#" = 0 ]
then
	gh pr view --json number,title,url --jq "$template"
	exit
fi

failed=0
for pr in "$@"
do gh pr view "$pr" --json number,title,url --jq "$template" || failed=1
done
exit "$failed"
