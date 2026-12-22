"""`python -m measured_ops.posting forget KEY` (ADR-0025).

After "an earlier try may have gone out": look at the channel. If the post is there, reject or
leave the run. If it is not, forget the attempt, and the next retry publishes it. Uses the
same store as the executor (`MEASURED_OPS_LOGS_URL`, else the attempts folder).
"""

from __future__ import annotations

import argparse
import sys

from measured_ops.posting.attempts import attempts_from_env


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m measured_ops.posting")
    sub = parser.add_subparsers(dest="command", required=True)
    forget = sub.add_parser("forget", help="allow a post to be sent again, once you've looked")
    forget.add_argument("key", help="the key in the error message")
    args = parser.parse_args(argv)
    try:
        attempts = attempts_from_env()
        attempt = attempts.get(args.key)
        if attempt is not None and attempt.finished:
            sys.stderr.write("that post was published: nothing changed\n")
            return 1
        if not attempts.clear(args.key):
            sys.stderr.write("no attempt with that key\n")
            return 1
    except ValueError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    sys.stdout.write("forgotten: a retry will publish it\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
