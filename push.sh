#!/usr/bin/env bash
set -euo pipefail

NEW_NAME="rodneytheLlama"
NEW_EMAIL="bossarodney@gmail.com"
COMMIT_MSG="Snapshot 10: Add Gemini summary writer and draft logging"

# 1. Verify we are inside the Git repository
if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "Error: Run this script inside your energy-audit-assistant repository folder."
  exit 1
fi

# 2. Ensure local Git author identity is configured
git config user.name "$NEW_NAME"
git config user.email "$NEW_EMAIL"

# 3. Remove sensitive/runtime files from Git index if they were ever tracked (keeps local copies)
git rm -rf --cached --ignore-unmatch \
  .env \
  instance/ \
  "eval/results/runs/" \
  "command output" \
  "*.db" \
  "*.db-shm" \
  "*.db-wal" \
  "*.sqlite" \
  "*.sqlite3" \
  "*.log" \
  "*.key" \
  "*.pem" \
  demo_logins.txt \
  secret_key >/dev/null 2>&1 || true

# 4. Stage all updated files (including .gitignore and your new code)
git add -A

# 5. Make sure helper scripts are not staged
git reset -- push_snapshot10.sh fix_commits.sh >/dev/null 2>&1 || true

# 6. Show what is about to be committed so you can verify no secrets are included
echo "=== Staged Files for Snapshot 10 ==="
git status --short
echo "===================================="

if git diff --cached --quiet; then
  echo "No staged changes to commit."
  exit 0
fi

# 7. Commit with formal message and push to origin
git commit -m "$COMMIT_MSG"
CURRENT_BRANCH=$(git branch --show-current)
git push origin "$CURRENT_BRANCH"

echo ""
echo "Successfully pushed: $COMMIT_MSG"
