"""Persistent background job manager: progress, cancellation, retry, recovery after restart."""
from __future__ import annotations
import contextvars
import json
import logging
import time
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from app.database.db import Database

log = logging.getLogger(__name__)


class JobCancelled(Exception):
    pass


VIDEO_ADMISSION_PAUSED = "Local video generation is paused."
VIDEO_SCENE_TIMEOUT = "The local video job timed out."


class JobVideoSceneBlocked(ValueError):
    """A known LTX outcome must not generate a new GPU job automatically."""


VISUAL_REVIEW = "Review the current news illustrations before rendering."
NEWS_TIMING_REVIEW = "Edit the narration to use the source date or neutral wording before rendering."


IMAGE_CAPACITY_HOLD = "Illustrations are paused because the configured image worker could not take the request. Your script is saved. Retry this project when capacity is available."


class JobImageCapacityHold(RuntimeError):
    """A read-only preflight blocked GPU work. Only an explicit retry may recheck."""


class JobNeedsReview(ValueError):
    """The reviewed render inputs need user attention. Retrying will not change them."""
    def __init__(self, message: str, *, news_timing: bool = False, visual_review: bool = False):
        super().__init__(message)
        self.news_timing = news_timing
        self.visual_review = visual_review


class JobBusy(Exception):
    """The job is running; stop it first."""


_current_job: contextvars.ContextVar[tuple[Database, str] | None] = contextvars.ContextVar("current_job", default=None)


def cancel_requested() -> bool:
    """True when the job running in this thread was asked to stop. Long subprocess waits poll this."""
    cur = _current_job.get()
    if not cur:
        return False
    j = cur[0].get_job(cur[1])
    return bool(j and j["cancel"])


class JobContext:
    def __init__(self, db: Database, job_id: str):
        self.db, self.job_id = db, job_id

    def progress(self, stage: str, pct: float, msg: str = "") -> None:
        self.check_cancel()
        self.db.update_job(self.job_id, stage=stage, progress=round(pct, 3))
        if msg:
            self.db.append_log(self.job_id, f"{stage}: {msg}")

    def log(self, msg: str) -> None:
        self.db.append_log(self.job_id, msg)

    def check_cancel(self) -> None:
        j = self.db.get_job(self.job_id)
        if j and j["cancel"]:
            raise JobCancelled()


Handler = Callable[[dict, JobContext], None]


class JobManager:
    def __init__(self, db: Database, max_workers: int = 1):
        self.db = db
        self.handlers: dict[str, Handler] = {}
        self.pool = ThreadPoolExecutor(max_workers=max(1, max_workers), thread_name_prefix="job")
        self._futures: dict[str, object] = {}
        self._lock = threading.Lock()
        self.on_finish: Callable[[dict], None] | None = None  # called with the job row once it is done, failed or cancelled

    def register(self, kind: str, handler: Handler) -> None:
        self.handlers[kind] = handler

    def join(self, timeout: float | None = None) -> None:
        """Wait until every submitted job has run to completion, on_finish hook included.

        The hook runs inside the job's own future, so a finished future means the hook (and any
        drain it triggers) is done too; a plain "no active jobs" check can return while the hook
        is still between marking the job done and its trailing drain. Raises whatever a job raised."""
        while True:
            pending = [f for f in list(self._futures.values()) if not f.done()]
            if not pending:
                return
            for f in pending:
                f.result(timeout=timeout)

    def submit(self, project_id: str, kind: str, params: dict, max_attempts: int = 2) -> str:
        jid = self.db.create_job(project_id, kind, params, max_attempts)
        self._enqueue(jid)
        return jid

    def submit_integration_create(self, **reservation) -> str:
        pid, jid, _created = self.db.reserve_integration_create(**reservation)
        self.dispatch_pending(jid)
        return pid

    def dispatch_pending(self, jid: str) -> bool:
        """Dispatch a durable queued job once, even if the first executor submission failed."""
        with self._lock:
            future = self._futures.get(jid)
            job = self.db.get_job(jid)
            if not job or job["status"] != "queued" or (future and not future.done()):
                return False
            try:
                self.db.update_job(jid, stage="queued", error=None)
                self._futures[jid] = self.pool.submit(self._run, jid)
            except RuntimeError:
                self.db.update_job(jid, stage="waiting_dispatch", error="Worker dispatch failed; retry this job")
                self.db.append_log(jid, "integration worker dispatch failed; durable job is waiting for retry or restart")
                log.exception("cannot dispatch integration job %s", jid)
                return False
        return True

    def _enqueue(self, jid: str) -> None:
        with self._lock:
            self._futures[jid] = self.pool.submit(self._run, jid)

    def _finished(self, jid: str) -> None:
        j = self.db.get_job(jid)
        if self.on_finish and j and j["status"] in ("done", "failed", "cancelled"):
            try:
                self.on_finish(j)
            except Exception:  # noqa: BLE001 - a hook must never break the queue
                log.exception("on_finish hook failed for %s", jid)

    def _run(self, jid: str) -> None:
        job = self.db.claim_job(jid)
        if not job:
            return
        if self._run_inner(jid, job):
            self._finished(jid)

    def _run_inner(self, jid: str, job: dict) -> bool:
        handler = self.handlers.get(job["kind"])
        ctx = JobContext(self.db, jid)
        _current_job.set((self.db, jid))
        attempts = job["attempts"]
        try:
            ctx.check_cancel()
            if handler is None:
                raise RuntimeError(f"no handler for job kind {job['kind']}")
            handler(json.loads(job["params"] or "{}"), ctx)
            self.db.update_job(jid, status="done", stage="done", progress=1.0)
        except JobImageCapacityHold as exc:
            if not self.db.hold_job_for_image_capacity(jid, IMAGE_CAPACITY_HOLD):
                self.db.request_job_cancel(jid, stopped_process=True)
            else:
                self.db.append_log(jid, f"media: {exc}; no automatic retry")
        except JobNeedsReview as exc:
            message = (NEWS_TIMING_REVIEW if exc.news_timing else VISUAL_REVIEW if exc.visual_review
                       else "Draft changed. Reload and review it before rendering.")
            self.db.update_job(jid, status="failed", stage="needs_review", progress=0, error=message)
            self.db.append_log(jid, "render held for fresh draft review; automatic retry disabled")
        except JobVideoSceneBlocked as exc:
            if (self.db.get_job(jid) or {}).get("cancel"):
                self.db.update_job(jid, status="cancelled", stage="cancelled", progress=0)
            else:
                self.db.update_job(jid, status="failed", error=str(exc))
                self.db.append_log(jid, f"media: {exc} No automatic retry.")
        except JobCancelled:
            self.db.update_job(jid, status="cancelled", stage="cancelled", progress=0)
            self.db.append_log(jid, "cancelled by user")
        except Exception as exc:  # noqa: BLE001 - recorded with traceback
            tb = traceback.format_exc()
            log.error("job %s failed: %s\n%s", jid, exc, tb)
            self.db.append_log(jid, f"ERROR attempt {attempts}: {exc}\n{tb[-1500:]}")
            if attempts < job["max_attempts"] and self.db.retry_job_after_error(jid, str(exc)):
                self._enqueue(jid)
                return False  # only the final attempt reports completion
            if (self.db.get_job(jid) or {}).get("cancel"):
                self.db.request_job_cancel(jid, stopped_process=True)
            else:
                self.db.update_job(jid, status="failed", error=str(exc))
        return True

    def cancel(self, jid: str, *, notify_queued: bool = False) -> bool:
        status = self.db.request_job_cancel(jid)
        if status == "cancelled" and notify_queued:
            # The same transaction blocked the worker claim. Only this route owns the completion callback.
            self._finished(jid)
        return status is not None

    def delete(self, jid: str) -> bool:
        """Delete a queued or finished job. A running job must be stopped first (JobBusy)."""
        j = self.db.get_job(jid)
        if not j:
            return False
        if j["status"] == "running":
            raise JobBusy(jid)
        if j["status"] == "queued":
            self.db.update_job(jid, cancel=1, status="cancelled")  # a worker that already picked it up exits at once
        self.db.delete_job(jid)
        with self._lock:
            f = self._futures.pop(jid, None)
        if f is not None:
            f.cancel()
        return True

    def active_jobs(self, project_id: str | None = None) -> list[dict]:
        return [j for j in self.db.list_jobs(project_id, 500) if j["status"] in ("queued", "running")]

    def stop_project(self, project_id: str, wait: float = 0) -> int:
        """Ask every active job of the project to stop; optionally wait until none is running. Returns jobs signalled."""
        n = 0
        for j in self.active_jobs(project_id):
            n += bool(self.cancel(j["id"]))
        end = time.time() + wait
        while wait and time.time() < end and any(j["status"] == "running" for j in self.active_jobs(project_id)):
            time.sleep(0.2)
        return n

    def retry(self, jid: str) -> bool:
        j = self.db.get_job(jid)
        if not j or j["status"] not in ("failed", "cancelled") or j["stage"] == "needs_review":
            return False
        self.db.update_job(jid, status="queued", cancel=0, error=None, attempts=0, stage="queued")
        self._enqueue(jid)
        return True

    def recover(self) -> list[str]:
        """After a restart: jobs left running/queued are re-enqueued (their stages are idempotent and cached)."""
        ids = []
        for j in self.db.unfinished_jobs():
            if j["cancel"]:
                self.db.request_job_cancel(j["id"], stopped_process=True)
                continue
            self.db.update_job(j["id"], status="queued", stage="recovering")
            self.db.append_log(j["id"], "recovered after restart")
            self._enqueue(j["id"])
            ids.append(j["id"])
        return ids

    def wait(self, jid: str, timeout: float = 600) -> dict:
        f = self._futures.get(jid)
        import time
        end = time.time() + timeout
        while time.time() < end:
            j = self.db.get_job(jid)
            if j and j["status"] in ("done", "failed", "cancelled"):
                return j
            time.sleep(0.2)
        raise TimeoutError(jid)
