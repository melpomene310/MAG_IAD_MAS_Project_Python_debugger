"""Extract recorded model responses for a fresh sandbox run on a pilot task."""

import argparse
import json
from pathlib import Path


def build_replay(trace: Path, task_id: str) -> dict:
    replies = []
    with trace.open(encoding="utf-8") as events:
        for line in events:
            event = json.loads(line)
            if (
                event["task_id"] == task_id
                and event["solver"] == "mas_sequential"
                and event["event"] == "llm_call"
            ):
                replies.append(event["result"])
    if not replies:
        raise ValueError(f"No recorded MAS responses for {task_id}.")
    return {"mas_sequential": {task_id: replies}}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument("task")
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    try:
        script = build_replay(args.trace, args.task)
    except ValueError as exc:
        parser.exit(2, f"{exc}\n")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(script, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
