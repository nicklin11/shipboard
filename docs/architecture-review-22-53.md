# Architecture review: async STT queue (#22) and recording lifecycle (#53)

Reviewed `origin/main` at `0504d68` and `feat/22-async-stt-queue` at `b6b493a`
(direct child of `origin/main`; no PR existed at review time). Read-only review
of source, tests, issues #22 and #53; no runtime or source changes were made for
the review itself.

## Verification

- `python -m pytest --collect-only -q` collects 29 items, all
  `tests/test_suite.py::test_script[...]` wrappers.
- `python -m pytest -q` reports **29 passed**.
- `tests/test_async_stt_queue.py` contains seven pytest-style test functions but
  no `__main__` runner. `tests/conftest.py:7-9` excludes it from pytest
  collection, and `tests/test_suite.py:31-35` executes it as a plain script:
  `python tests/test_async_stt_queue.py` defines the functions and exits 0
  without running any test. Running it explicitly gives seven passed
  (`python -m pytest tests/test_async_stt_queue.py -q`), but the full suite/CI
  path does not do that. The new async tests are therefore absent from the
  reported 29-pass full run.

## Execution contexts and synchronization present

| Context | Role in lifecycle |
|---|---|
| Main daemon thread (`daemon.py:1015-1121`; shutdown via `cli.py:200-230`) | Key press/release, hold deadlines, max-hold check, start/finish recording, live start/reap, `_drain_injections` delivery, final `shutdown` |
| `stt-worker` thread (`daemon.py:311-320,548-571`) | Dequeues one job at a time, runs HTTP transcription, posts `_DeliveryRequest` and waits on `req.ack`, writes outcome state/notifies, cleans temp dir/lock |
| `_wake_listen` thread (`wake.py:174-297`, started `daemon.py:1019-1022`) | Continuous pw-cat/VAD/wake detection; calls `_start_record` / `_finish_record` directly and queue a wake paste tuple into `_inject_q` |
| `tap-silence` thread per tap/toggle recording (`daemon.py:826-829,832-882`) | Own pw-cat/VAD/SilenceTimer stream; calls `_finish_record(generation=gen, reason="silence")` directly |
| `shipboard-live` `LiveSession` thread (`live/hotkey.py:18-99`) | Holds recording `LOCK_PATH` flock, updates clipboard and pastes from its own thread (`live/__init__.py:86-90`) |
| `_NsRecorder` pump thread (`audio.py:20-66`) | Writes WAV frames while noise suppression is enabled |
| `shipboard-idle-beat` thread (`stt.py:131-137`) | Touches idle marker during each STT request |
| Subprocesses | Recorder, wake/tap/live audio readers, APM helper, notification/clipboard/key-injection tools |

There is no `threading.Timer`, asyncio loop, or callback timer. "Timers" are
polled deadlines in the main loop (`pending_hold`, `MAX_HOLD` at
`daemon.py:1044-1072`, `select` timeout 0.05 at `:1087`) and `SilenceTimer` fed
by blocking audio reads in the wake/tap threads.

Lifecycle state is shared across `recording`, `_session`, `_rec_gen`,
`_rec_key`/`_rec_mode`, `_live`, `_closing`, `_playback_ready_at`, `_inject_q`,
`_stt_q`, `_stt_slots`, `_stt_queued`/`_stt_active`/`_stt_jobs`, and the state
snapshot. Synchronization is `_rec_claim`, `_stt_lock`, a `BoundedSemaphore`,
`queue.Queue`, `Event`s, and `logstate._state_lock`; several fields are read or
written outside any common lock.

## Integration blockers

1. **New async tests do not run in the full suite or CI.**
   `test_async_stt_queue.py` is excluded from collection and invoked as a
   no-op script by `test_suite.py`. Issue #22's full-pytest criterion is not
   met, and the seven queue tests provide no CI protection for this branch.

2. **Recording lock is released before STT/delivery, breaking clipboard/live
   exclusion.** `_finish_record` closes `session.lock` immediately after
   stopping capture (`daemon.py:479-483`). On `origin/main`, the lock was held
   until processing and delivery finished (`origin/main:daemon.py:480-484`).
   The same lock gates live sessions (`live/hotkey.py:30-32,66`), external
   `shipboard live` (`live/__init__.py:131-136`), `process` (`cli.py:313-318`),
   `send` (`cli.py:267-269`), and one-shot recording (`cli.py:484-488`).
   Concrete sequence: recording A finishes capture and releases the lock; A
   blocks in slow STT; a live hotkey or `shipboard live` acquires the freed lock
   and updates/pastes the clipboard from the live thread; A's `_handle_delivery`
   (`daemon.py:760-774`) copies/pastes concurrently. This regresses the
   existing clipboard-conflict exclusion and #22's live/lock interaction.

3. **Cancellation/shutdown races leak resources and can strand the worker.**
   - `_finish_record` releases capture ownership before enqueueing the job. If
     it runs on the wake or tap-silence thread, main-thread `shutdown()` can set
     `_closing`, see no claimed session, snapshot `_stt_jobs` without A, put the
     `None` sentinel (`daemon.py:701-713`), and let the worker exit. The
     finishing thread can then pass its earlier `_closing` check (`:485`), reach
     `_enqueue_stt_job` (`:537-546`), and enqueue a job with no consumer; its
     temp WAV directory and reserved slot are never released.
   - A worker that has passed the cancellation check (`:621`) can put a
     `_DeliveryRequest` after `shutdown()` drained `_inject_q` (`:708`). It then
     loops on `req.ack.wait(timeout=0.1)` (`:628-631`) with no main-loop drainer
     left to acknowledge it. `shutdown()`'s two-second join returns and the
     daemon process exits with the worker stuck and cleanup (`:646-652`) never
     run.
   - In-flight HTTP can take up to the 120 s timeout floor (`stt.py:26,101-111`)
     while `shutdown()` joins only two seconds (`daemon.py:713`). SIGTERM during
     normal slow STT can therefore leave temp WAV directories behind at process
     exit. README lines 495-498 claim temp files/locks are released by the
     owning stage; that is not guaranteed on this path. The new shutdown test
     sets the blocking event after shutdown and waits for cleanup
     (`test_async_stt_queue.py:265-293`), masking the surviving-process case.

4. **Finalization and outcome writes can overwrite newer capture status; FIFO
   enqueue is not atomic with finalization.**
   - `_claim_record` clears `recording` (`daemon.py:447-457`), but
     `_finish_record` writes `capture="idle"` (`:484`), `state="processing"`
     (`:533`), or short/empty states (`:504,:516`) after stopping capture and
     releasing the lock. Main/wake can start B (`_start_record` writes
     `state="recording", capture="recording"` at `:414-415`) before A's finishing
     thread writes those fields, erasing B's active capture status and its
     trigger/started/generation metadata (`logstate.py:50-54`).
   - `_write_outcome_state` (`daemon.py:335-342`) reads `self.recording` under
     `_rec_claim`, releases it, then calls `_write_state`; a new capture started
     between those steps can be overwritten by the old job's
     copied/sent/error/idle update.
   - The capture lock closes at `:481`, but enqueue happens at `:537`, after a
     `KEEP_AUDIO_DIR` copy (`:519-521`) and synchronous notification (`:532`,
     which can block up to notify's 5 s timeout). B can start, finish, and
     enqueue before A, reversing FIFO transcription/delivery order.

5. **Exception paths can leak a slot or kill the only worker.** After
   `_reserve_stt_slot` (`daemon.py:362`), `_finish_record` has no overarching
   `try/finally` that releases the slot or guarantees cleanup/enqueue. An
   exception in the `KEEP_AUDIO_DIR` copy or a raising `_notify` (for example a
   forced notification backend misconfigured or timing out) leaves the
   recording claimed, the slot permanently reserved, and the temp directory
   uncleaned; after `STT_QUEUE_MAX` such failures, capture is permanently
   refused as "STT queue full". In `_stt_worker_loop` (`:548-571`), there is no
   outer exception containment around `_process_stt_job`; an exception escaping
   the worker's finally cleanup or notification/state calls kills the sole
   worker, leaving future jobs queued forever and holding slots/temp files.
   This conflicts with #22's per-job failure-isolation and worker-survival
   requirements.

6. **Direct and wake paste bypass pending FIFO delivery.** Key `paste` calls
   `send_keys` immediately in the main loop (`daemon.py:805-811`); wake paste
   queues a legacy tuple handled immediately by `_drain_injections`
   (`wake.py:285-288`, `daemon.py:739-758`). While job A is queued/transcribing,
   these paths can paste the previous clipboard before A's transcript is copied.
   Previously synchronous STT serialized them; only `_DeliveryRequest` waits for
   the worker/ack path.

7. **Playback readiness guard is dead.** `_playback_ready_at` is initialized
   (`daemon.py:284`) and checked (`:663`), but the assignment that existed at
   the end of `origin/main` `_process_stt_job` (`origin/main:daemon.py:485-488`)
   was removed in `b6b493a`. Existing `test_live_hotkey.py:111` sets the field
   manually, so it does not test the real transition. Either allow asynchronous
   playback jobs explicitly and document/remove the stale message/guard, or
   restore suppression.

8. **`stt_queue_max` is not part of setup/config persistence.** It is read via
   `_cfg` (`config.py:144-149`) and documented in README/example, but absent
   from `_SETUP_SECTIONS`, `_SETUP_FIELDS`, and `_field_defaults`
   (`config.py:458-523`). `setup_tui` constructs and saves values from
   `_field_defaults` (`setup_tui.py:314,350,403,446,925,953`), so saving setup
   silently drops a user's `stt_queue_max` entry.

## Justified existing complexity

- **One blocking STT worker with bounded FIFO and pre-capture admission** is
  essential for the stated behavior: slow HTTP inference must not block the
  key/capture loop; one worker preserves FIFO and model safety; reserving
  capacity before capture prevents silent post-recording drops.
- **Delivery acknowledgement and FIFO** is sound in principle. The single
  worker waiting for `req.ack` (`daemon.py:625-632`) serializes job-to-job
  delivery. The blocking main-loop delivery and missing external clipboard
  reservation are the flaws, not the queue/ack concept.
- **`_rec_claim` and `_rec_gen` are justified mitigations under the current
  multi-threaded lifecycle.** Main, wake, tap-silence, and max-hold paths reach
  `_finish_record`; atomic claim prevents duplicate stop/transcription, and
  generation checks reject stale watcher stops (`daemon.py:447-464`,
  `wake.py:257-274`, `daemon.py:873-876`). They are necessary because lifecycle
  mutation has multiple callers, not because the product requires concurrent
  lifecycle mutation.
- **Async audio/VAD/NS/live and cross-process flock** are essential: continuous
  audio readers, wake detection, live streaming, noise-suppression pump/idle
  heartbeat, and multi-process exclusion cannot all run on the key loop.

## Unnecessary complexity

- **Production compatibility shim for `_transcribe_copy`**
  (`daemon.py:35-38,585-609`, including unused `_orig_transcribe_text`). It
  changes runtime behavior when tests monkeypatch a private name, assumes the
  patched function copied the clipboard (`copied_already=True` at `:598`), and
  retries on any `TypeError` (`:591-592`). Legacy tests (`test_processing_notify`,
  `test_transcript_privacy`, `test_live_hotkey`) therefore exercise the shim and
  bypass the new `transcribe_text` + `_handle_delivery` copy path; clipboard
  copy errors in `_handle_delivery` are not genuinely covered.
- **Scattered lifecycle mutation and duplicate cleanup ownership.** Capture
  lock closes in `_finish_record` and again in worker finally (`daemon.py:481,
  489,499,511,650`); session state/temp-dir/lock lifetime is not owned by one
  stage.
- **`wait_for_stt` on `_Daemon`** (`daemon.py:668-679`) is a test helper in
  production lifecycle code and drives `_drain_injections` itself.
- **Dead playback field/guard** (blocker 7) is either stale code or missing
  design/documentation.

## Optional future improvements

- Move clipboard/paste and notification subprocess work off the main loop into
  a serialized delivery context so key/timer handling stays responsive during
  subprocess timeouts; pair this with a real cross-process clipboard/delivery
  lock.
- Separate capture ownership from clipboard/delivery reservation (or hold a
  delivery reservation while jobs are queued) and define policy for
  live/process/retry/send while STT jobs are pending.
- Include live sessions in `capture` status fields.
- Add startup/sweep cleanup for stale temp directories if bounded shutdown is
  allowed to exit while HTTP is in flight.

## Single-owner alternative and timer analysis

Lifecycle transitions can have a **single sequential owner** while audio
capture, silence/VAD/wake detection, live streaming, and STT remain
asynchronous.

Minimal design:

- Keep the daemon loop (or one owner thread fed by a command queue) as the only
  mutator of idle/recording/finalizing state, the current session, capacity
  accounting, and live start/stop/reap.
- Key handlers, wake/tap watcher threads, deadline expiries, STT completions,
  delivery acknowledgements, and shutdown submit events with a session/job token
  to the owner. Watchers still read audio and run VAD/Sherpa, then emit
  `START_WAKE` / `SILENCE_REACHED(session_id)`; they never stop recorder
  processes or mutate lifecycle state directly.
- The owner handles `start`: reserve capacity, acquire capture flock, spawn
  recorder, create session, write state. It handles `finish(session_id)`:
  validate identity, atomically claim, stop recorder, transfer the job, and only
  then release capture lock. Completion events update status only if their job
  identity matches the current owner state (or are applied in owner order).
- Keep one STT worker consuming immutable jobs from a thread-safe queue and
  posting result events back to the owner. Delivery FIFO can be owner-driven
  with an acknowledgement `Event`, or a dedicated delivery worker with an
  explicit serialized clipboard lock if responsiveness requires it. Shutdown
  must handshake with the active worker and clean queued job resources in the
  owner rather than relying on daemon-thread exit.

**Timers:** `threading.Timer.cancel()` only prevents callbacks that have not
started; it cannot revoke an already-running/dispatched callback. Calling
`cancel()` + `join()` from a key handler can block input handling or deadlock if
the callback needs owner state/lifecycle locks. Prefer storing per-session
deadlines and processing deadline events in the owner (select timeout/condition
wait to nearest deadline), or timestamped watcher events validated by session
token in the owner. Current `SilenceTimer` polling and main-loop max-hold
deadlines already fit this model; the problem is letting watcher threads execute
`_finish_record` directly.

**Synchronization that remains necessary:**

- Cross-process flock(s) for capture and, if live/external delivery is to be
  serialized, clipboard/delivery; plus the daemon single-instance lock.
- `logstate._state_lock` because multiple threads/processes still write/read
  `state.json`.
- Thread-safe handoff queues and cancellation/ack `Event`s between owner, STT
  worker, delivery, and watcher threads.
- Session/job identity checks for stale watcher/timer/result events; these
  become simple owner-side comparisons rather than lock-protected generation
  races.

**What can be removed:** `_rec_claim` as a multi-thread lifecycle gate,
`_stt_lock`-protected duplicate counters/list if only the owner updates state,
`BoundedSemaphore` if the owner tracks reserved capacity and receives worker
completion events, and `_write_outcome_state` workarounds. STT single-worker
execution and delivery FIFO/ack remain.

This is not automatically lower risk: the owner must not block on HTTP,
`stop_recording` (up to ~5 s wait in `audio.py:70-82`), notifications, or
clipboard injection, or keyboard/timer responsiveness regresses. Wake/tap
metering and live streaming still need async threads/processes and careful
cancellation/reaping; cross-process clipboard exclusion still needs a real lock
protocol. However, it removes the accidental part — multiple contexts mutating
recording lifecycle and shared status — which is the source of most blockers.

## Verdict

**#22 (`b6b493a`) is not yet suitable for integration.** Before manual
testing/integration, at minimum: make the async tests part of the full suite/CI;
fix lock/clipboard/live ordering; fix shutdown/cancellation/cleanup races and
worker exception containment; make finalization/enqueue/status transitions
atomic or owner-ordered; resolve the playback readiness regression; and
integrate `stt_queue_max` into setup/config persistence. The core direction —
decoupled capture with one bounded FIFO STT worker — is sound.

**Lifecycle refactoring toward one sequential owner is justified.** Issue #53's
single session owner with explicit resource ownership and idempotent
stop/cleanup removes accidental shared-state concurrency rather than adding
more locks around it. Keep asynchronous audio readers, wake/VAD, live streaming,
and the single STT worker, and validate against the full suite plus tests for the
races above. A minimal patch series can fix the blockers first, but sequencing
or combining #53 with #22 is architecturally preferable.
