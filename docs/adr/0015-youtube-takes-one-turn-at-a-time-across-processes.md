# 15. YouTube takes one turn at a time across processes

Date: 2026-12-25

Status: accepted

## Context

Requests to YouTube for captions, and for the audio Whisper needs, are spaced
out: one at a time, a minimum gap plus jitter after the one before. That pace
lived in the running process, with its lock and its record of the last request.
Every poll, backfill and retry inside the server shared it.

A second process did not. A script that fetches messages again, run beside the
server, had a pace of its own, and so would a second worker or a stray copy of
the server. Each kept its own gap, and between them YouTube was asked side by
side: the burst it refuses. The refusal's cool-down was already shared through
the database (ADR 0009), but that only helps once YouTube has refused us. The
point of the pace is to not get refused in the first place.

## Decision

The turn to ask YouTube is held among every process on the same database, as a
Postgres advisory lock. A process takes it before making a request and gives it
back the gap, plus jitter, after the request ends. A process that finds another
holding it waits in Postgres's queue, and asks the cool-down again before making
its request, since the request ahead of it may have been refused. A turn whose
request is not made is given back at once.

The in-process pace stays as it was, in front of the lock, so one process waits
on the lock with one connection rather than one per queued request.

## Consequences

- Only one request to YouTube is in flight at a time, whichever process makes
  it, and none starts sooner than the gap after the last one ended.
- No table and no rows: the lock is a property of a connection. A process that
  dies holding it lets go as its connection closes, so nothing needs cleaning
  up and nothing survives a crash.
- Each process holds one extra pooled connection for as long as a request and
  its gap take; an audio download can make that minutes. It is idle while held,
  and committed, so it is not an idle transaction.
- Waiting is first come, first served among processes, so a backfill making
  request after request cannot keep a script out. That queue is Postgres's,
  which is why the wait blocks on the lock rather than polling for it.
- A hung request holds the turn for every process, not only its own. That was
  already true within a process.
- Processes on different databases, such as a scratch copy and the live one, do
  not share a turn. They are not the same installation, so that is what they
  should do.
- A restart forgets when the last request was made, as before. The lock is
  given back when the process stops, so the next request after a restart can
  come sooner than the gap.

## Alternatives considered

- **A row holding when the last request was made, locked while it is read.**
  It would survive a restart, but every request would write a row, and the
  clocks of processes in and out of containers would have to agree, or the
  database's clock read each time. The advisory lock gets the same spacing by
  holding the turn through the gap instead of recording when it started.
- **Polling for the lock instead of waiting on it.** It is simpler to cancel,
  but whoever polls at the right moment wins. A process making requests back to
  back takes the lock again before another one's next poll.
- **Run only one process that talks to YouTube.** It works only while nobody
  starts a script or a second worker, and that is exactly what went wrong.
