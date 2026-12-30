"""Publish bounded, conservative cache checkpoints during a serialized scanner lease.

The committed cache always accounts for the complete reservation, even when the
live process has not used all slots. A normal final save can release unused slots;
a lost runner cannot. No model calls, credentials or independent scanner here.
"""
import json
from pathlib import Path
import subprocess
import time


class DurableCheckpoint:
    def __init__(self, path, lease_id, ceiling, start_used, *, every=6,
                 runner=subprocess.run, clock=time.time):
        self.path = Path(path)
        # The Actions checkout uses this fixed tracked file, not arbitrary paths.
        if self.path != Path("data/spesavicino-cache.json"):
            raise ValueError("unexpected checkpoint path")
        self.lease_id = lease_id
        self.ceiling = int(ceiling)
        self.last = int(start_used)
        self.every = max(6, int(every))
        self.runner = runner
        self.clock = clock

    def _write(self, cache):
        tmp = self.path.with_suffix(".checkpoint.tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False, separators=(",", ":")))
        tmp.replace(self.path)

    def maybe(self, cache):
        state = cache["_scheduler_v1"]
        lease = state.get("activeLease", {})
        used = int(state["dailyBatchesUsed"])
        if (lease.get("id") != self.lease_id or not lease.get("started")
                or state.get("budgetDay") != lease.get("day")
                or not self.last <= used <= self.ceiling
                or used - self.last < self.every):
            return False
        # Throttle even if the Git server is temporarily unreachable.
        self.last = used
        old_time = state.get("lastRequestAt")
        try:
            state["dailyBatchesUsed"] = self.ceiling
            state["lastRequestAt"] = max(float(old_time or 0), self.clock())
            self._write(cache)
            # Commit only the tracked scanner cache; no secrets, other files or
            # force-push. If a concurrent remote update wins, the existing final
            # persistence step rebases the local commits without losing progress.
            self.runner(["git", "commit", "--only", "-m",
                         "Checkpoint SpesaVicino scan with reserved quota intact",
                         "--", str(self.path)], check=True, timeout=30,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.runner(["git", "push", "origin", "HEAD:main"], check=True,
                        timeout=45, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            print("Scanner cache checkpoint persisted; full reservation retained", flush=True)
            return True
        except (OSError, subprocess.SubprocessError) as exc:
            print("Scanner checkpoint deferred:", type(exc).__name__, flush=True)
            return False
        finally:
            state["dailyBatchesUsed"] = used
            if old_time is None:
                state.pop("lastRequestAt", None)
            else:
                state["lastRequestAt"] = old_time
            # Always restore the live actual accounting, using the same atomic
            # file-replace pattern. A process killed here leaves the conservative
            # reservation on disk, never a falsely reduced one.
            self._write(cache)
