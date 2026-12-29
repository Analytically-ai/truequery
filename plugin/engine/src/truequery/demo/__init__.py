"""Offline SQLite demo for `truequery demo`."""

from __future__ import annotations

from truequery.demo.runner import cmd_demo, run_demo
from truequery.demo.shop import FIXED_NAME, PLANTED_NAME, make_shop, read_query

__all__ = [
    "FIXED_NAME",
    "PLANTED_NAME",
    "cmd_demo",
    "make_shop",
    "read_query",
    "run_demo",
]
