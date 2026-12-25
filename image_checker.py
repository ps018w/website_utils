#!/usr/bin/env python3
"""Compatibility entry point for the renamed website_checker.py."""

import asyncio
import sys

from website_checker import ROOT, amain, build_parser, load_env_file


if __name__ == "__main__":
    print(
        "Note: image_checker.py is deprecated; use python website_checker.py",
        file=sys.stderr,
    )
    load_env_file(ROOT / "config.env")
    sys.exit(asyncio.run(amain(build_parser().parse_args())))
