"""The usage preflight and persistent stop for an unexpected billing source."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryFile
from typing import Any

logger = logging.getLogger(__name__)
_METERS = ("rolling", "weekly", "monthly")


def usage_rejection(body: Any) -> tuple[int, str] | None:
    meters = body.get("usage") if isinstance(body, dict) else None
    if not isinstance(meters, dict):
        return 503, "unknown"
    checks = {name: meters.get(name) for name in _METERS}
    exhausted = [
        meter for meter in checks.values()
        if isinstance(meter, dict) and meter.get("status") == "rate-limited"
    ]
    if exhausted:
        resets = dict.fromkeys(_reset_time(meter.get("resetsAt")) for meter in exhausted)
        return 429, ", ".join(resets)
    if all(isinstance(meter, dict) and meter.get("status") == "ok" for meter in checks.values()):
        return None
    return 503, "unknown"


def _reset_time(value: Any) -> str:
    if isinstance(value, str) and re.fullmatch(r"[0-9T:Z.+-]{10,40}", value):
        try:
            if datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is not None:
                return value
        except ValueError:
            pass
    return "unknown"


class BillingLatch:
    def __init__(self, path: Path):
        self.path = path
        self._write_failed = False
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # Probe file creation as well as writes, including Windows ACLs.
            with TemporaryFile(dir=path.parent) as probe:
                probe.write(b"probe")
                probe.flush()
        except OSError:
            self._write_failed = True
            logger.error("OpenCode Go billing state directory is not writable; blocking this proxy process")

    def blocked(self) -> bool:
        if self._write_failed:
            raise OSError("OpenCode Go billing state is not writable")
        try:
            self.path.lstat()
        except FileNotFoundError:
            return False
        return True

    def record_unverified(self, model_id: str, session_id: str, reason: str) -> None:
        record = {
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "model": model_id,
            "session_sha256": hashlib.sha256(session_id.encode("ascii")).hexdigest(),
            "reason": reason,
        }
        path = self.path.with_name("opencode-go-unverified.jsonl")
        try:
            # Make one append per record even when requests complete concurrently.
            with path.open("ab") as stream:
                stream.write((json.dumps(record) + "\n").encode("utf-8"))
        except OSError:
            self._write_failed = True
            logger.error("OpenCode Go unverified usage record could not be written; blocking this proxy process")

    def verify(self, usage: Any, model_id: str) -> None:
        opencode = usage.get("opencode") if isinstance(usage, dict) else None
        source = opencode.get("billing_source") if isinstance(opencode, dict) else None
        if source in ("go", "go-plus"):
            return
        if not isinstance(source, str) or not re.fullmatch(r"[a-z0-9-]{1,32}", source):
            source = "unknown"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # The file's existence is the latch. A partial write still blocks.
            with self.path.open("x", encoding="utf-8") as stream:
                json.dump({
                    "billing_source": source,
                    "model": model_id,
                    "observed_at": datetime.now(timezone.utc).isoformat(),
                }, stream)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            return
        except OSError:
            self._write_failed = True
            logger.error("OpenCode Go billing latch write failed; blocking this proxy process")
        else:
            logger.warning("OpenCode Go billing latch set: model=%s source=%s", model_id, source)
