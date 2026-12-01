#!/usr/bin/env python3
"""Launch NetTopoAI and its unified single-session EVE live service.

``python app.py`` starts the dashboard, runtime status polling and the
full-configuration loop. Do not start the legacy collector as a second
process, because EVE can replace the first API session for the same account.
"""
from __future__ import annotations

import argparse
import os

from dashboard.api_server import serve


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the NetTopoAI editorial web application")
    parser.add_argument("--host", default=os.environ.get("NETTOPOAI_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("NETTOPOAI_PORT", "8501")))
    args = parser.parse_args()
    serve(host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
