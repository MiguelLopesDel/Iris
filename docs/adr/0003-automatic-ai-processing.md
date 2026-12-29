# Automatic AI processing: computers first, the server when none can

<!-- status: accepted -->

An instance runs AI on this server, on processing computers, or nowhere
(ADR 0002). This record adds a fourth mode, *automatic*, and changes how work
reaches processing computers in every mode where they take part.

## Context

A processing computer asks for work every few minutes when the queue is empty.
A single photo uploaded in between waits for the next ask, and an item handed
to a computer that then goes quiet (closed lid, crash, lost network) stays
leased to it for fifteen minutes. A server that can run the models but is not
meant to carry the load (a small home server) has to choose between doing all
the AI itself, at the expense of everything else it runs, and doing none.

Processing computers reach the server, not the other way round: they may sit
on the same network or behind a mesh VPN, and the server cannot open a
connection to them.

## Decision

### 1. Automatic mode

`ai_processing=auto` hands each new item to a processing computer at once and
processes it on the server only when no computer can: none is connected, every
connected one is paused or does not serve that library, or the one holding it
went quiet or fell behind. Workers keep serving in `worker` mode as before;
`server` and `off` are unchanged.

*Since then:* the `server` mode uses the same consumer of the queue. It used to
run the indexer inside the upload's own processing, a second way to catalogue a
photo; an upload tried again after the mode changed could mistake the item the
first attempt had written for a duplicate. Uploads are now catalogued in one
way, and AI in every mode only fills in items that are already there.

### 2. Push over a connection the worker opens

A worker's claim may wait (`wait`, at most about 25 s, below what proxies
allow an idle request): the server holds it open and answers as soon as work
arrives (an upload, an item taken back, a failure freed for retry), then the
worker asks again. While a claim is held, the worker is connected; between two
claims, it stays connected for a grace learned from how fast it comes back.

### 3. Two confirmations, heartbeats, and goodbye

The worker acknowledges each item once its file is downloaded, then sends
heartbeats while its models run, and finally the result. Each heartbeat lists
the items it holds and is answered with those still leased to it; the worker
asks before each batch and drops the rest. A heartbeat may report how long
the models took for which items. A heartbeat renews the leases still held, so
a slow worker does not lose an item to the fifteen-minute lease. On exit the
worker says goodbye, and its items go back to the queue at once.

### 4. Learned deadlines, never fixed ones

Hardware differs, load varies, models change. Every time limit comes from
measurements of the worker it applies to, the way TCP learns its
retransmission timeout: an exponentially weighted mean and mean deviation,
and a deadline of mean + 4 deviations. They are kept per worker, per model and
per kind of media (picture, video, other), for:

* download time per MiB (deadline of the acknowledgement);
* model time per item (deadline of the result: the sum over the items waiting);
* gaps between heartbeats (how long a silence may last);
* round trip (heartbeat cadence) and re-poll time (connection grace).

Before anything was measured there is no deadline: liveness comes only from
the connection and from heartbeats (three missed beats mean silence). The
constants in `core/ai/ai_dispatch.py` are rails (a deadline is never below
2 s nor above 6 h; heartbeats every 1–10 s), not the timing model.

### 5. Silent loses, slow keeps

A worker that stops sending heartbeats loses its items: their leases go back
to the queue, and the worker counts as unavailable until it shows life again.
A worker that misses a deadline while still sending heartbeats keeps its items:
the deadline is re-armed with twice the allowance, and the worker stops
counting as accepting until it catches up, so new work goes to someone else.

### 6. First to finish writes

When an item was taken back and processed twice, the first result is written.
A later result for an item already done is answered `already_done`, which the
worker counts as skipped, not as a failure. A worker whose item was taken back
may still deliver it while it is pending; a device never given the item is
still refused. The server drops its own result the same way when the worker was
first.

### 7. The server yields

The server's own processing (`core/ai/ai_fallback.py`) takes one item at a time,
only for libraries no computer can serve, and looks again before each; an item
claimed while a computer connected is released to it. It runs at the lowest
CPU and IO priority, waits while the machine is under pressure, caps the
threads the models may use (`ai_server_threads`, default half of the cores),
and unloads the models after `ai_server_idle_minutes` without work. The
settings page shows who processes now and why.

### 8. Compatibility by capability

No protocol number changes (`docs/compatibility.md`). A claim answer carries
`dispatch`; a worker without it (an older server) polls on its interval with
no acknowledgements or heartbeats. A worker that does not send `dispatch=1`
(an older worker) is not tracked, never counts as connected, and keeps the
fifteen-minute lease.

## Consequences

The dispatcher's state is in memory: a restarted server forgets who is
connected and what was learned, and relearns it from the next claims; leases
in the database are unaffected. The media kind comes from the file extension,
so a long video and a short one share one estimate until the catalogue keeps
durations.
