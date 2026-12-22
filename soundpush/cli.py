"""Entry point: parse args, run one pass or loop forever."""

import sys
import time

from dotenv import load_dotenv

from .engine.config import parse_args
from .engine.logs import fmt_secs, log_note, log_warn
from .engine.runner import run_pass
from .engine.targets import TargetAuthError, TargetDirectoryIncompleteError


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    load_dotenv()  # so CLI defaults can read .env; run_pass reloads per pass
    if args and args[0] in {"admin", "bootstrap-admin"}:
        from .admin_cli import main as admin_main

        raise SystemExit(admin_main(args[1:] if args[0] == "admin" else args))
    opts = parse_args(args)
    while True:
        try:
            run_pass(opts)
        except KeyboardInterrupt:
            log_note("interrupted - stopping")
            sys.exit(130)
        except (TargetAuthError, TargetDirectoryIncompleteError) as e:
            log_warn(str(e))
            if not opts.loop:
                sys.exit(2)
        except Exception as e:
            if not opts.loop:
                raise
            log_warn(f"pass failed: {e!r}")
        if not opts.loop:
            break
        try:
            log_note(f"next pass in {fmt_secs(opts.interval_s)}")
            time.sleep(opts.interval_s)
        except KeyboardInterrupt:
            log_note("interrupted - stopping")
            sys.exit(130)
