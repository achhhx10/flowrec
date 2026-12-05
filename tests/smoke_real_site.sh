#!/usr/bin/env bash
# Smoke test on a real public site: record a short search, compile, replay.
# Uses a throwaway profile so it never touches ~/flowrec-chrome.
set -euo pipefail
cd "$(dirname "$0")/.."

export FLOWREC_TRACES=/tmp/fr_smoke/traces
export FLOWREC_WORKFLOWS=/tmp/fr_smoke/workflows
export FLOWREC_PROFILE=/tmp/fr_smoke/profile
export FLOWREC_PORT=9471
export FLOWREC_NO_NOTIFY=1
rm -rf /tmp/fr_smoke

URL="${1:-https://duckduckgo.com/}"

cleanup() {
  ./flowrec.sh stop smoke >/dev/null 2>&1 || true
  pkill -f -- "--user-data-dir=$FLOWREC_PROFILE" >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "== record =="
./flowrec.sh record smoke --url "$URL" --shots off

echo "== drive the browser =="
.venv/bin/python - "$URL" "$FLOWREC_PORT" <<'PY'
import sys, time
from playwright.sync_api import sync_playwright
url, port = sys.argv[1], sys.argv[2]
with sync_playwright() as pw:
    b = None
    for _ in range(40):
        try:
            b = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            break
        except Exception:
            time.sleep(0.5)
    page = b.contexts[0].pages[0]
    page.wait_for_load_state("domcontentloaded")
    page.wait_for_timeout(1500)
    box = (page.query_selector("input[name=q], input[type=search], #search_form_input_homepage")
           or page.query_selector("[role=combobox] input, input[placeholder]"))
    if box is None:
        # Last resort: the first visible text input, which is what a human
        # would click too.
        for el in page.query_selector_all("input[type=text], input:not([type])"):
            if el.is_visible():
                box = el
                break
    if box is None:
        print("no search box found")
    else:
        box.fill("playwright documentation")
        page.wait_for_timeout(600)
        box.press("Enter")
        page.wait_for_timeout(2500)
    print("final url:", page.url)
    b.close()
PY

sleep 1
echo "== stop =="
./flowrec.sh stop smoke

echo "== compile =="
./flowrec.sh compile smoke --name smoke

echo "== workflow =="
sed -n '1,80p' /tmp/fr_smoke/workflows/smoke.yml

echo "== validate =="
./flowrec.sh validate /tmp/fr_smoke/workflows/smoke.yml || true

echo "== done =="
