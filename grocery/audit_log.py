"""Rotating JSONL audit logger for LLM interactions and cart replacement traces.

Keeps logs under ``log_dir`` (default ``/var/lib/grocery/logs`` or local ``logs``),
pruning files older than ``max_days`` (7) or exceeding ``max_bytes`` (100 MB).
"""
from __future__ import annotations
import json, os, time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

DEFAULT_MAX_DAYS = 7
DEFAULT_MAX_BYTES = 100 * 1024 * 1024  # 100 MB


class AuditLogger:
    def __init__(
        self,
        log_dir: Optional[str] = None,
        max_days: int = DEFAULT_MAX_DAYS,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ):
        env_dir = os.environ.get("GROCERY_LOG_DIR")
        if log_dir:
            self.log_dir = Path(log_dir)
        elif env_dir:
            self.log_dir = Path(env_dir)
        elif os.path.isdir("/var/lib/grocery"):
            self.log_dir = Path("/var/lib/grocery/logs")
        else:
            self.log_dir = Path("logs")
        self.max_days = max_days
        self.max_bytes = max_bytes

    def _ensure_dir(self) -> None:
        self.log_dir.mkdir(parents=True, exist_ok=True)

    def _current_file(self) -> Path:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return self.log_dir / f"grocery-{day}.jsonl"

    def log(self, event: str, data: Dict[str, Any], chat_id: Optional[int] = None, run_id: Optional[str] = None) -> None:
        try:
            self._ensure_dir()
            rec: Dict[str, Any] = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "event": event,
            }
            if chat_id is not None:
                rec["chat_id"] = chat_id
            if run_id is not None:
                rec["run_id"] = run_id
            rec.update(data)
            fp = self._current_file()
            with fp.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            self.prune()
        except Exception:
            pass

    def prune(self) -> None:
        """Delete oldest log files if older than max_days or total size > max_bytes."""
        try:
            if not self.log_dir.exists():
                return
            now = time.time()
            cutoff = now - self.max_days * 86400
            files = []
            for p in self.log_dir.glob("grocery-*.jsonl"):
                try:
                    st = p.stat()
                except OSError:
                    continue
                if st.st_mtime < cutoff:
                    try:
                        p.unlink()
                    except OSError:
                        pass
                    continue
                files.append((st.st_mtime, st.st_size, p))
            # Enforce total size cap (oldest first)
            files.sort(key=lambda t: t[0])
            total = sum(t[1] for t in files)
            while files and total > self.max_bytes:
                _mt, sz, p = files.pop(0)
                try:
                    p.unlink()
                except OSError:
                    pass
                total -= sz
        except Exception:
            pass
