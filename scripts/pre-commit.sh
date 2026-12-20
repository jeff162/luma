#!/bin/sh

# ruff is not run here, only by `npm run lint`: it is the one check that needs something installed (an
# optional dev dependency), and it checks the whole tree rather than the staged files.

echo "Running project lint (staged files only)..."

# Get staged files
FILES=$(git diff --cached --name-only --diff-filter=ACM)

FRONTEND_FILES=""
BACKEND_FILES=""
DOC_FILES=""
MANIFEST_CHANGED=""

for FILE in $FILES; do
  case "$FILE" in
    backend/pyproject.toml|backend/requirements.txt|backend/requirements-test.txt|backend/requirements-dev.txt)
      MANIFEST_CHANGED=1
      ;;
  esac
  case "$FILE" in
    frontend/*)
      FRONTEND_FILES="$FRONTEND_FILES $FILE"
      ;;
    backend/*.py)
      BACKEND_FILES="$BACKEND_FILES $FILE"
      ;;
    docs/*.md|README.md|CONTRIBUTING.md)
      DOC_FILES="$DOC_FILES $FILE"
      ;;
  esac
done

STATUS=0

# Personal data — every staged file, not just source: a real account name or card last-4 leaks the same
# whether it lands in a fixture, a comment or a doc. Fails without a local term list, which may be empty (see
# scripts/check-personal-data.js for why that list is not in the repository).
if [ -n "$FILES" ]; then
  echo "Checking for personal data..."
  node scripts/check-personal-data.js $FILES
  if [ $? -ne 0 ]; then STATUS=1; fi
fi

# Terminal text — the whole staged list rather than a bucket, because the files this watches are not
# all under backend/ or frontend/, and the checker filters to its own set anyway. A character above
# U+007F in a message a Windows console prints arrives as mojibake there (scripts/check_shipped_ascii.py).
if [ -n "$FILES" ]; then
  echo "Checking terminal text for non-ASCII..."
  node scripts/run_shipped_ascii_check.js $FILES
  if [ $? -ne 0 ]; then STATUS=1; fi
fi

# Frontend
if [ -n "$FRONTEND_FILES" ]; then
  echo "Checking frontend comments..."
  cd frontend || exit 1
  node scripts/check-comments.js $FRONTEND_FILES
  if [ $? -ne 0 ]; then STATUS=1; fi
  cd ..
fi

# Backend
if [ -n "$BACKEND_FILES" ]; then
  echo "Checking backend comments..."
  node scripts/run_backend_comment_check.js $BACKEND_FILES
  if [ $? -ne 0 ]; then STATUS=1; fi

  echo "Checking backend timestamps..."
  node scripts/check-backend-timestamps.js $BACKEND_FILES
  if [ $? -ne 0 ]; then STATUS=1; fi
fi

# Dependency manifests — pyproject.toml and its requirements mirrors are edited by hand, and a change to
# one alone fails CI. Compares the staged versions, so it judges what this commit would contain.
if [ -n "$MANIFEST_CHANGED" ]; then
  echo "Checking backend dependency manifests..."
  node scripts/run_dependency_manifest_check.js
  if [ $? -ne 0 ]; then STATUS=1; fi
fi

# Documentation — a renamed heading leaves a contents list or the docs index pointing at nothing. The
# check reads every document rather than the staged ones, since the index is built from all of them.
if [ -n "$DOC_FILES" ]; then
  echo "Checking documentation contents..."
  node scripts/check-doc-contents.js
  if [ $? -ne 0 ]; then STATUS=1; fi
fi

if [ $STATUS -ne 0 ]; then
  echo ""
  echo "❌ Commit blocked: lint failed"
  exit 1
fi

echo ""
echo "✅ Lint passed"
exit 0
