# AI processing: explicit steps, control and who may contribute results

<!-- status: accepted -->

AI processing in Iris (search vectors, text read from images, descriptions,
faces, transcription) is derived data: the originals and the catalogue stay
valid without it. This record decides how that processing is tracked, ordered,
paused and redone, who decides what, and which results the server accepts from
whom.

## Context

Today an item is "pending" when it has no image vector, or, for a worker that
writes captions, no caption. Nothing records which steps ran on an item, with
which version, or whether a step failed. Face detection is best-effort: a
failure is printed and swallowed, and the item looks processed. In production,
an item imported with a description but no faces was never offered again,
although the detector finds its face (diagnosed on 2026-11-29: about 8,100 of
26,900 items have faces, between 15 % and 65 % depending on when they were
processed).

The only way to redo processing is to erase all AI data of a library, which
also erases the names given to people. There is no pause, only switches that
mean "no AI" (the instance's `ai_processing=off`, an account's opt-out).

Workers are device sessions. An administrator's worker serves every library
whose owner allows AI; a member's worker serves only that member's library,
but only while the instance runs AI on workers. Results are validated for
shape (lease, model, vector width, finite values, text and face limits) and
written as sent.

## Trust model

Iris is self-hosted: whoever runs the server holds its disks and its code.
Accounts trust the administrator; the server does not try to hide a library
from the person operating it. An administrator's worker downloading originals
to process them changes nothing in that relation. End-to-end encryption is a
possible future feature, outside this decision.

What the server must not do is trust one *member* with another member's
experience: results computed on a member's own computer are that member's
claim, not the instance's.

## Decision

### 1. Every AI step is recorded per item

A record per item and step (`embedding`, `ocr`, `caption`, `faces`,
`transcript`) holds: status (done, failed), the version of the step's
pipeline and model, attempts, an error category, when it ran, and **who
produced it** (this server, an instance worker, or a member's worker, with the
device id).

- An item is pending for a step when it has no record of that step at the
  step's current version.
- A step that ran and found nothing (no faces, no text) is *done*, not
  pending.
- A failure is recorded with its category, never swallowed. After a few
  attempts the item stops being offered for that step and shows as "not
  analysed", with a retry.
- Raising a step's version (a better model) makes every item pending for that
  step again, without touching the others.

Existing items are migrated by what their columns show (a vector means
`embedding` done, faces rows mean `faces` done). Items with AI but no face
record become pending for `faces`; this is the backfill for the items lost
so far, processed on workers, not on the server's CPU.

### 2. Work is ordered in tiers

1. Items with nothing: new uploads must become searchable first. Newest
   first.
2. Missing steps on processed items (faces, text): cheap and valuable.
3. Version upgrades and backfills: last, without hurry.

Within a tier, accounts take turns, as today, so a large library never holds
back another account's new photos. A worker may claim a single step (faces
only, or, while a library moves to another embedding model, that model's
vectors only for an item that has its AI), so a backfill or a model change
does not recompute everything. A worker says which it can run when it claims
(`steps=faces,vectors`); one that does not say gets whole-pipeline jobs.

### 3. Pause, consent and erase are different actions

| Action | Meaning | Who |
|---|---|---|
| Pause / resume | Stop handing out and running work, keep everything; resume continues | Administrator: the instance, or one worker. Member: their library, their own worker |
| No AI for my photos | Consent: the account's items are not processed | Member |
| Erase AI data | Remove what was derived | Member |

### 4. Redo without losing work

- **One item**: "Analyse again" on the item. Its steps become pending.
- **One step of a library**: for example "look for faces again". Faces
  already linked to a named person are kept; new faces are grouped into the
  existing people. Names are never lost by reprocessing.
- **The instance, by the administrator**: a version raise of a step (above),
  in the lowest tier.

### 5. Who decides what

- The **administrator** decides whether the instance processes AI and where
  (this server or the instance's workers), and whether it **accepts results
  from members' own workers**.
- A **member** decides whether their photos are processed at all, and may
  process them **on their own computers**. A member's worker works whether or
  not the instance processes AI itself, as long as the administrator accepts
  member results.
- **Face grouping** has its own consent per account, **on by default**. Faces
  are biometric data; turning it off stops detection and grouping for that
  account and is separate from the general AI consent.

### 6. Results from members' workers are the member's claim

A member's worker can only write to that member's library (already enforced).
Beyond that:

- The **producer of each result** is recorded (decision 1). The administrator
  can stop accepting a worker and remove what it produced.
- **AI data produced by a member's worker is not carried into shared spaces.**
  Adding an item to a space copies its description and vector today; an item
  whose AI came from a member's worker enters without them, and gains them
  when the instance processes it. Otherwise one member could make an item
  appear in most searches of a space, by a description full of words or a
  vector placed between many subjects.
- **Face thumbnails** sent by any worker are decoded and re-encoded by the
  server before being stored and served.
- **Volume limits per account** (faces, text, items per hour), besides the
  existing per-item limits.

Vectors are not normalised on arrival: every search compares directions
(cosine), so a vector's length cannot make it dominate, and normalising would
neither change results nor add protection. The 20,000-character description
limit stays.

## Deferred

- An administrator giving one account priority over others.
- Processing windows on the server (for example, not during the nightly
  backup) and pausing automatically under load.
- Spot-checking member results by recomputing a sample.

## Order

1. Results from workers: producer recorded, member AI kept out of shared
   spaces, face thumbnails re-encoded, per-account limits. It applies to the
   workers that exist today (#177).
2. Steps per item, tiers, redo of an item or a step, and the faces backfill
   (#178).
3. Pause and resume, separate from consent and erasure (#179).
4. Members' own workers independent of the instance mode, accepted by the
   administrator (#180).
5. Face grouping consent, on by default (#181).
