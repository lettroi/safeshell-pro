#!/usr/bin/env python3
"""SafeShell Pro - rotate the SiliconFlow API Key safely (no plaintext leakage).

Why: SiliconFlow (siliconflow.cn) upgraded its API Key system after a security
incident. All keys created before 2026-12-09 20:00 expire on 2027-01-01.
New key plaintext is shown ONCE at creation and never echoed again.

Usage (inside WSL, in this directory):
    python3 rotate_siliconflow_key.py

The script prompts for the new key with getpass (no echo, no shell history,
no log file). It NEVER prints the key in full - only a masked form.

After success, go back to cloud.siliconflow.cn and DELETE the old key.
"""
from __future__ import annotations

import getpass
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from server import connect, db  # noqa: E402

PROVIDER = "siliconflow"
VERIFY_MODEL = "Qwen/Qwen3-8B"
BASE_URL = "http://127.0.0.1:8772"


def verify_direct(new_key: str) -> tuple[bool, str]:
    """Validate the new key against SiliconFlow BEFORE touching the database."""
    req = urllib.request.Request(
        "https://api.siliconflow.cn/v1/chat/completions",
        data=json.dumps({
            "model": VERIFY_MODEL,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 4,
        }).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + new_key,
        },
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=70) as r:
            body = json.load(r)
        if r.status == 200 and body.get("choices"):
            return True, f"upstream HTTP 200 ({body.get('model')})"
        return False, f"unexpected upstream response: status={r.status}"
    except urllib.error.HTTPError as e:
        return False, f"upstream HTTP {e.code} (bad key or insufficient quota)"
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:120]}"


def check_gateway() -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(BASE_URL + "/api/v1/health", timeout=5) as r:
            return r.status == 200
    except Exception:
        return False


def verify_upstream() -> tuple[bool, str]:
    """Make one minimal real call through the gateway to prove the new key works."""
    req = urllib.request.Request(
        BASE_URL + "/api/v1/raw/completions",
        data=json.dumps({
            "model": VERIFY_MODEL,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 4,
        }).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=70) as r:
            body = json.load(r)
        if body.get("demo") is True:
            return False, "gateway returned demo mock - real upstream was not called"
        if r.status == 200 and body.get("model") == VERIFY_MODEL:
            return True, f"HTTP 200 via real upstream ({VERIFY_MODEL})"
        return False, f"unexpected response: model={body.get('model')}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:120]}"


def main() -> int:
    old = connect.get_credential(PROVIDER)
    active_before = db.get_flag_value("active_provider")
    print("SiliconFlow key rotation")
    print("  current key :", connect.mask_key(old["api_key"]) if old else "(none)")
    print("  api_base    :", old["api_base"] if old else "(none)")
    print("  active_provider (will be preserved):", active_before)
    print()

    new_key = (os.environ.get("SFP_NEW_SILICONFLOW_KEY") or "").strip()
    if not new_key:
        new_key = getpass.getpass("Paste NEW SiliconFlow API Key (input hidden): ").strip()
    # SiliconFlow upgraded its key system in Dec 2026: new keys use the "pk-" prefix
    # (owner-scoped, expiry-managed), while legacy keys use "sk-".
    if not (new_key.startswith(("sk-", "pk-"))) or len(new_key) < 20:
        print("[ERROR] key does not look like a SiliconFlow key (expected sk- or pk- prefix, len>=20).")
        return 1
    if old and new_key == old["api_key"]:
        print("[ERROR] new key is identical to the old key - no rotation performed.")
        return 1

    print("Validating new key directly against SiliconFlow BEFORE changing config ...")
    ok_direct, detail_direct = verify_direct(new_key)
    if not ok_direct:
        print(f"[ERROR] new key failed validation: {detail_direct}")
        print("        Existing config was NOT modified. Check the key and retry.")
        return 1
    print("[OK] new key validated:", detail_direct)

    try:
        res = connect.configure(PROVIDER, new_key, api_base="https://api.siliconflow.cn/v1")
    except Exception as e:
        print(f"[ERROR] failed to save credential: {e}")
        return 1

    # configure() sets active_provider to this platform; restore the original default.
    if active_before:
        db.set_flag("active_provider", active_before)

    print("[OK] saved:", res["key_masked"], "| api_base:", res["api_base"])
    print("     active_provider restored to:", db.get_flag_value("active_provider"))

    if check_gateway():
        print("Verifying real upstream call ...")
        ok, detail = verify_upstream()
        if ok:
            print("[OK] verification passed:", detail)
        else:
            print("[WARN] verification failed:", detail)
            print("       Check the key at cloud.siliconflow.cn (it may need a moment to propagate).")
    else:
        print("[WARN] gateway not reachable at 8772; skipped live verification.")

    print()
    print("NEXT: go to cloud.siliconflow.cn -> API keys, and DELETE the old key to finish rotation.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
