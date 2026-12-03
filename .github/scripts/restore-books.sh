#!/usr/bin/env bash
# Unpacks the newest dist-books archive from the books-data release into dist/.
# A repo without the release yet is left alone; any other failure is fatal.
set -euo pipefail

tag=books-data
err=$(mktemp)

if ! assets=$(gh api "repos/$GITHUB_REPOSITORY/releases/tags/$tag" \
  --jq '.assets | sort_by(.created_at) | .[].name' 2>"$err"); then
  if grep -q "HTTP 404" "$err"; then
    echo "No $tag release yet; nothing to restore."
    exit 0
  fi
  cat "$err" >&2
  exit 1
fi

latest=$(grep -E '^dist-books-[0-9]+\.tar\.gz$' <<<"$assets" | tail -1 || true)
if [ -z "$latest" ]; then
  echo "The $tag release holds no dist-books archive." >&2
  exit 1
fi

gh release download "$tag" --repo "$GITHUB_REPOSITORY" --pattern "$latest" --dir "$RUNNER_TEMP" --clobber
mkdir -p dist
tar -xzf "$RUNNER_TEMP/$latest" -C dist
echo "Restored $(find dist/books -mindepth 2 -maxdepth 2 -name meta.json | wc -l | tr -d ' ') books from $latest."
