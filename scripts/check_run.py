"""Check a rehearsal run: per case id pass/fail with a reason (see `dwelly.mock.checks`).

    uv run python scripts/check_run.py                      # mock on 127.0.0.1:8090, DB from DATABASE_URL
    uv run python scripts/check_run.py --only 1,5,10
    uv run python scripts/check_run.py --transcript run.json

Same as the `dwelly-check-run` command; exit code 1 when any rule fails.
"""

from dwelly.mock.checks import main

if __name__ == "__main__":
    main()
