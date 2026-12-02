"""Check a published task's immutable evidence without posting anything."""

import argparse
import json
from pathlib import Path
import subprocess

from .github import Evidence, GitHubReader


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--evidence-root", required=True)
    parser.add_argument("--task", required=True)
    parser.add_argument("--commit", required=True)
    args = parser.parse_args()
    evidence = Evidence(args.repository, args.branch, args.checkout, args.evidence_root)
    try:
        evidence.verify(GitHubReader(), args.task, args.commit)
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        print(json.dumps({"verified": False, "reason": str(exc)}))
        return 1
    print(json.dumps({"verified": True, "repository": args.repository,
                      "branch": args.branch, "task": args.task, "commit": args.commit}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
