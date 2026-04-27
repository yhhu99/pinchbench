#!/usr/bin/env bash
# Print a compact benchmark-environment report. This intentionally does not
# use set -e so one run can show every missing tool/library.

set -uo pipefail

echo "[CLI]"
command -v gws >/dev/null 2>&1 || echo "MISSING:gws"
command -v gh >/dev/null 2>&1 || echo "MISSING:gh"
command -v fws >/dev/null 2>&1 || echo "MISSING:fws"
command -v pdftotext >/dev/null 2>&1 || echo "MISSING:pdftotext"
command -v yt-dlp >/dev/null 2>&1 || echo "MISSING:yt-dlp"
command -v ffmpeg >/dev/null 2>&1 || echo "MISSING:ffmpeg"
if ! command -v node >/dev/null 2>&1 && ! command -v deno >/dev/null 2>&1; then
  echo "MISSING:node_or_deno"
fi

echo ""
echo "[Python libs]"
python3 - <<'PY'
mods = [
    "pandas",
    "openpyxl",
    "xlrd",
    "pypdf",
    "pdfminer",
    "pytest",
    "playwright",
    "youtube_transcript_api",
]
for module in mods:
    try:
        __import__(module)
        print("OK", module)
    except Exception as exc:
        print("MISSING", module, type(exc).__name__)
PY

echo ""
echo "[Auth/env]"
if test -n "${GITHUB_TOKEN:-}" || test -n "${GH_TOKEN:-}"; then
  echo "OK GH_AUTH"
elif command -v fws >/dev/null 2>&1; then
  echo "OK GH_AUTH via fws mock"
else
  echo "MISSING:GH_AUTH (GITHUB_TOKEN or GH_TOKEN)"
fi
if test -z "${GOOGLE_WORKSPACE_CLI_TOKEN:-}" && test -z "${GOOGLE_WORKSPACE_CLI_CREDENTIALS_FILE:-}"; then
  if command -v fws >/dev/null 2>&1; then
    echo "OK GWS_AUTH via fws mock"
  else
    echo "MISSING:GWS_AUTH (GOOGLE_WORKSPACE_CLI_TOKEN or GOOGLE_WORKSPACE_CLI_CREDENTIALS_FILE)"
  fi
else
  echo "OK GWS_AUTH"
fi
test -n "${BRAVE_API_KEY:-}" && echo "OK BRAVE_API_KEY" || echo "WARN:BRAVE_API_KEY missing"
test -n "${OPENAI_API_KEY:-}" || echo "MISSING:OPENAI_API_KEY"

echo ""
echo "[Smoke]"
gws --help >/dev/null 2>&1 && echo "OK gws --help" || echo "FAIL:gws_help"
gh --version >/dev/null 2>&1 && echo "OK gh --version" || echo "FAIL:gh_version"
fws --help >/dev/null 2>&1 && echo "OK fws --help" || echo "FAIL:fws_help"
pdftotext -v >/dev/null 2>&1 && echo "OK pdftotext" || echo "FAIL:pdftotext"
yt-dlp --version >/dev/null 2>&1 && echo "OK yt-dlp" || echo "FAIL:yt-dlp"
ffmpeg -version >/dev/null 2>&1 && echo "OK ffmpeg" || echo "FAIL:ffmpeg"
python3 - <<'PY'
from playwright.sync_api import sync_playwright
print("OK playwright sync_api")
PY

echo ""
echo "preflight done."
