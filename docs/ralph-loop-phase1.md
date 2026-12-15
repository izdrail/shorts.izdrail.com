# RALPH LOOP: offline Phase 1 fixture

This is the orchestration foundation, not a real Shorts generator. The only installed planner is `fixture-planner@1`; the only tool is `fixture.measure_clip@1`. No real project, source, renderer, account, network provider or publishing adapter is reachable from this API. It does not change any existing project or render path. Successful fixture QA does not approve a Short or indicate hosted render readiness.

## Run locally or in isolated staging

1. Use a scratch `DATA_DIR` and the existing Shorts admin sign-in. Install FFmpeg with libx264, AAC and ffprobe (already used by Shorts).
2. Set **both** `RALPH_FIXTURE_ENABLED=true` and `RALPH_ENVIRONMENT=local` (or `staging`). Default/disabled or production environments do not install the routes, schema or worker. Do not use these flags in production. Turning the flag off at next start leaves the ledger readable to a subsequent eligible local/staging instance; its wall expiry does not reset.
3. Start the existing app with ASGI lifespan enabled. No special runner or workflow is needed. The isolated, single fixture polling loop uses the existing Shorts SQLite connection/transaction service; it does not use any project job or completion callback. It runs one bounded operation per claimed turn and stops taking new work on graceful shutdown.
4. After signing in, call `POST /api/ralph/runs` with `X-Shorts-Ralph: 1` and a JSON body such as `{"request_id":"82ec4620-9a81-4824-a186-fc37764b4666","fixture":"repair","max_steps":2,"max_seconds":30}`. Poll the returned run and events. For a new independent run use a new UUID. `portrait` tests a known good clip at the first iteration; `repair` checks a deliberately wrong landscape clip, then checks a portrait clip only if the independent result identifies the expected dimensions failure.

## API

| Method | Path | Result |
| --- | --- | --- |
| `GET` | `/api/ralph/tools` | Effective offline planner, registered tool IDs, input/output schemas, effect and attempt/timeout limits. |
| `POST` | `/api/ralph/runs` | Start an offline fixture (`202`). Exact `request_id` replay for the same signed-in principal returns the original run; changing its inputs returns `409`. One active/paused fixture run per principal. |
| `GET` | `/api/ralph/runs/{id}` | Run, durable ordered decisions, measured results and attempt receipts. |
| `GET` | `/api/ralph/runs/{id}/events?after=0` | Up to 100 events with IDs greater than the cursor and `next_after`. Pass the last cursor again to resume without gaps. |
| `POST` | `/api/ralph/runs/{id}/pause`, `/resume`, `/stop` | Apply a legal state transition or return `409`. Every write requires `X-Shorts-Ralph: 1`. |
| `POST` | `/api/ralph/runs/{id}/restart` | New run from terminal fixture config, with `parent_id`; send `{"request_id":"<new UUID>"}`. No inherited receipts or open attempt replay. |

The standalone admin cookie is required on the whole API; an integration bearer token is not accepted. Unknown run/principal pairs return `404`. Cursor events include `run.state_changed`, `iteration.planned`, `tool.started`, `tool.finished`, `tool.interrupted`, `tool.retry_scheduled` and `qa.recorded`. `detail` is scoped to the run and includes decisions/status, IDs, small reason codes and verified digest, not subprocess diagnostics or provider payloads. The detailed measurements live on step results. No output media file is retained or made downloadable; the measured clip is synthetic and removed with its temporary directory.

## Lifecycle and limits

The existing objective/iteration pattern from Leadscaptain is ported as `Repository` + `Worker` + a `Planner` contract. Registration, catalogue and dispatch resolve through the same typed `Registry`. The dedicated fixture worker is deliberate: no fixture job appears in the normal Shorts queue and rollback does not cause the existing job replay to claim fixture work.

`queued → running → completed` is the successful path. A dimensions error returns to `queued` only for the bounded correction; other failed/no-useful-work checks or exhausted transient attempts stop. Caps are 1–2 planned steps, a max wall duration of 1–60 seconds, at most two attempts per step, and at most 12 seconds per encode+probe+decode+level measurement. The worker process claims with a 16-second fenced lease. An interrupted offline measurement is safe to retry subject to the same attempt and wall budgets; a still-running stale attempt cannot commit results. Pause or stop durably revokes the current lease, and may leave an already started **local** subprocess exiting within its bound, with its late output discarded. Resume uses the same run, steps and counters. The absolute deadline still runs during pause. The fixture is not a proof of paid-provider, child job or multi-host recovery; those require separate qualification.

## Verification

The scoped automated suite uses temporary SQLite, fixed decision/test-provider adapters, and includes a real FFmpeg encoded and fully decoded fixture. On the verified development baseline the `repair` path rejected `320x180`, then passed `180x320` (9:16) at 24 fps, 2.0 s, H.264/AAC with a measured -21.8 LUFS on this FFmpeg build. That is structural proof, not factual, subtitle, visual-quality or production provider validation.

```sh
python -m pytest -q tests/test_ralph_phase1.py tests/test_auth.py tests/test_queue.py tests/test_core.py
```

Source baseline for this port: public Shorts main `c80ebccea390a6df1d97dcf25172a07c8e177f5a`. This fixture port does not include a managed integration or depend on any service outside this tree.
