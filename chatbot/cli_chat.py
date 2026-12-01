"""Command-line client for the same live chat API used by the dashboard."""
from __future__ import annotations
import argparse
import json
import urllib.error
import urllib.request


def main():
    parser = argparse.ArgumentParser(description="TopoNetAI GPT-6.2 Sol live chat")
    parser.add_argument("--ask")
    parser.add_argument("--url", default="http://127.0.0.1:8501")
    args = parser.parse_args()
    history = []
    while True:
        try:
            question = args.ask or input("Bạn > ").strip()
            if question.lower() in ("exit", "quit"):
                break
            if not question:
                continue
            req = urllib.request.Request(args.url.rstrip("/") + "/api/chat",
                data=json.dumps({"prompt": question, "history": history}).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=240) as response:
                result = json.load(response)
            answer = result.get("answer") or result.get("error") or "Không có câu trả lời"
            print(answer)
            history.append({"role": "user", "text": question})
            if result.get("mode") == "live:openai:gpt-6.2-sol":
                history.append({"role": "assistant", "text": answer})
        except (urllib.error.URLError, OSError, ValueError) as exc:
            print(f"Chat API error: {exc}")
        except (EOFError, KeyboardInterrupt):
            break
        if args.ask:
            break
    return 0

if __name__ == "__main__":
    raise SystemExit(main())

