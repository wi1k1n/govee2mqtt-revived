#!/bin/sh
# Opens an issue listing what is new in govee2mqtt-extended since the last such
# issue, so that someone can decide what is worth taking. Changes no code.
#
# Needs `gh`, with GH_REPO set and a token that may create issues.
#   SINCE=<full commit>  list from this commit instead
#   DRY_RUN=true         print the issue instead of creating it
set -eu

other=florianhorner/govee2mqtt-extended
label=extended-watch
# Where the comparison made by hand on 2026-12-07 stopped
first=ffddf36b329bcbd7157a280bf0fea9b63f95795d

since=${SINCE:-}
if [ -z "$since" ]; then
    # Each issue records where it stopped. The last marker wins: commit subjects
    # are listed above it and are not ours.
    since=$(gh issue list --state all --label "$label" --limit 1 --json body \
        --jq '.[0].body // "" | [match("<!-- extended-head: ([0-9a-f]{40}) -->"; "g").captures[0].string] | last // empty')
fi
since=${since:-$first}
case $since in
*[!0-9a-f]*)
    echo "Not a commit: $since" >&2
    exit 1
    ;;
esac

head=$(gh api "repos/$other/commits/main" --jq .sha)
if [ "$head" = "$since" ]; then
    echo "Nothing new in $other"
    exit 0
fi

count=$(gh api "repos/$other/compare/$since...$head" --jq .total_commits)
if [ "$count" -eq 0 ]; then
    echo "Nothing new in $other"
    exit 0
fi
commits=$(gh api "repos/$other/compare/$since...$head" \
    --jq '.commits[] | "\(.sha[0:7])  \(.commit.committer.date[0:10])  \(.commit.message | split("\n")[0])"')

title="New in govee2mqtt-extended: $count commit(s), $(date -u +%Y-%m-%d)"
body=$(mktemp)
# The list stays inside a code block, so that nothing in it notifies a person or
# links to an issue
{
    echo "What is new in [govee2mqtt-extended](https://github.com/$other) since the last check."
    echo "Nothing has been changed here: someone needs to decide what is worth taking."
    echo
    echo '```text'
    printf '%s\n' "$commits"
    echo '```'
    echo
    echo "[See the changes](https://github.com/$other/compare/$since...$head)"
    echo
    echo "<!-- extended-head: $head -->"
} >"$body"

if [ "${DRY_RUN:-}" = true ]; then
    echo "$title"
    echo
    cat "$body"
else
    gh label create "$label" --color 1d76db \
        --description "Weekly list of changes in govee2mqtt-extended" --force
    gh issue create --title "$title" --label "$label" --body-file "$body"
fi
rm -f "$body"
