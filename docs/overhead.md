# Halving the recording overhead

Notes on one investigation: what was measured, what turned out to be wrong, and what fixed it. Numbers are from one laptop (i7-13700H, Windows 11, antivirus on); the method matters more than the figures.

## Starting point

Every recorded call wrote three things before the response went back to the agent: the request body, the response body, and a step row in SQLite. Bodies were content-addressed files, one per blob, written to a temporary name and renamed into place.

The published benchmark said recording added 6 ms per call.

## The guess, and the profile

The plan was a background writer: return the response first and persist afterwards. That design has real costs. The next call in the same lane needs the step's position, so writes could not simply trail behind, and a crash would lose steps the agent had already acted on.

Before building it, one recorded request was profiled with `cProfile`:

| Where | Time per step |
|---|---|
| Opening blob files | 4.7 ms |
| Renaming them into place | 2.8 ms |
| Creating the fan-out directory | 1.9 ms |
| Other file checks | 0.8 ms |
| **All SQLite work** | **0.7 ms** |

12 of the 13.5 ms spent recording a step was file-system work on two small files. SQLite, which the plan had treated as the expensive part, was under 1 ms. On this machine every new file is also scanned by antivirus, which is why creating one costs milliseconds.

A background writer would have moved that cost out of sight without removing it, and replay would still have paid it on every read.

## The fix

Bodies moved into a `blobs` table in the same SQLite database, written in one transaction with the step row.

- No file is created per step, so the dominant cost is gone.
- A step and its bodies commit together or not at all. Before, a crash between the file writes and the insert could leave either one without the other.
- Reads come from the database too, which removed the same file-open cost from replay.
- Blob paths no longer hit the Windows 260-character limit.
- Old stores still read: `get_blob` falls back to the file layout.

## The benchmark was wrong

Rerunning the published benchmark showed almost no improvement, which did not match the profile. The reason: it sent the identical request 1,000 times. After the first call both bodies were already stored, deduplication skipped the writes, and the benchmark measured the one case where recording is nearly free.

With a different request on every call, as in any real run, the old code cost about 16 ms per call, not 6. The benchmark now varies the request, and [BENCHMARKS.md](../BENCHMARKS.md) says so under "Correction to earlier numbers".

## Result

Old and new code, alternated on the same workload, median of three runs:

| | Before | After |
|---|---|---|
| Recording overhead per call (p50) | 16.1 ms | 8.3 ms |
| A replayed call, over a direct call | 4.6 to 8.3 ms | 0.7 to 1.5 ms |
| Record a 480-step suite | 6.7 s | 2.9 s |
| Replay a 480-step suite | 7.8 s | 1.4 s |

## What is left

About 8 ms, and it is not storage. Time to first token on a streamed call has the same overhead and involves no write at all, so the remainder is the extra HTTP hop: the proxy's own request to the upstream. Reducing it means a lighter HTTP client or connection handling, which has not been attempted.

## What this was a lesson in

- Profile before designing. The planned fix targeted the cheapest part of the path.
- A benchmark needs a realistic workload, not just a realistic request. Identical inputs hid the cost being measured.
- When a number stops making sense, the measurement is a suspect too.
