#!/usr/bin/env python3
"""Tells a person on Discord that the factory stopped, and why. systemd runs it
after every stop (ExecStopPost) and sets SERVICE_RESULT and EXIT_STATUS."""
from __future__ import annotations

import os

import lib


def reason() -> str:
    if lib.is_halted():
        return f"{lib.HALT_FILE.read_text(encoding='utf-8').strip()}\nIt stays off until you run `factory on`."
    if os.environ.get("SERVICE_RESULT") == "success":
        return "the computer or the service was shut down. It starts again with the computer."
    if os.environ.get("EXIT_STATUS") == "1":
        return "its settings are wrong. `factory status` says what. It stays off until you run `factory on`."
    return "it crashed. It tries again in a minute, and stays off after three crashes in ten minutes."


if __name__ == "__main__":
    lib.tell_person(f"🛑 **The factory stopped:** {reason()}")
