"""Small app-server stdio fixture with resumable, pending, and interruptible turns."""

import json
import os
import sys
from pathlib import Path


def send(**message: object) -> None:
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


def finish(thread: str, turn: str, status: str = "completed") -> None:
    send(
        method="turn/completed", params={"threadId": thread, "turn": {"id": turn, "status": status}}
    )


def main(log: Path) -> None:
    threads = turns = 0
    pending = {}
    for line in sys.stdin:
        message = json.loads(line)
        method = message.get("method")
        identifier = message.get("id")
        params = message.get("params") or {}
        with log.open("a", encoding="utf-8") as file:
            file.write(json.dumps({"pid": os.getpid(), **message}) + "\n")
        if method == "initialize":
            send(id=identifier, result={"userAgent": "sevn-fixture"})
        elif method in {"thread/start", "thread/resume"}:
            threads += 1
            thread = params.get("threadId", f"fixture-thread-{threads}")
            send(id=identifier, result={"thread": {"id": thread}})
        elif method == "turn/start":
            turns += 1
            turn = f"fixture-turn-{turns}"
            thread = params["threadId"]
            send(id=identifier, result={"turn": {"id": turn, "status": "inProgress"}})
            prompt = "".join(part.get("text", "") for part in params["input"])
            # A test picks the reply by writing it between << and >>.
            _, marked, said = prompt.partition("<<")
            reply = said.partition(">>")[0] if marked else "fixture reply"
            if marked:
                send(
                    method="item/reasoning/textDelta",
                    params={"threadId": thread, "turnId": turn, "delta": reply},
                )
            send(
                method="item/agentMessage/delta",
                params={"threadId": thread, "turnId": turn, "delta": reply},
            )
            if "approval" in prompt:
                request_id = f"approval-{turn}"
                pending[request_id] = (thread, turn)
                send(
                    id=request_id,
                    method="item/fileChange/requestApproval",
                    params={
                        "threadId": thread,
                        "turnId": turn,
                        "itemId": "fixture-change",
                        "reason": "approve fixture",
                    },
                )
            elif "hold" not in prompt:
                finish(thread, turn)
        elif method == "turn/interrupt":
            send(id=identifier, result={})
            finish(params["threadId"], params["turnId"], "interrupted")
        elif method == "turn/steer":
            turn = params["expectedTurnId"]
            send(id=identifier, result={"turnId": turn})
            finish(params["threadId"], turn)
        elif method is None and identifier in pending:
            finish(*pending.pop(identifier))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
