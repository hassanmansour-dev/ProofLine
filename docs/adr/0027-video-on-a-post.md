# ADR-0027: A post can carry one uploaded video, and can be in his own words

- Status: accepted
- Date: 2026-12-22

## Context
`publish_post` (ADR-0025) sends text. He also makes short videos with their captions already
written, and wants one yes to put both on LinkedIn.

## Decision
1. **`video` is part of the approved content.** `PublishParams.video` holds the object's path,
   its file name and its size, so it is in the preview and in the payload hash. The path is a
   random id in private storage that no policy lets anyone overwrite: the file he watched is
   the file that goes out.
2. **The worker holds no storage key.** The page that queues the job writes one signed,
   expiring link per video to `ops.media`. The worker's login can read that table and not
   write it. The link is never in the approval, in an error or in a log.
3. **The link is opened before anything is sent**: it must answer, be an MP4 and be exactly
   the approved size. If not, `PublishNotSentError`, and nothing is recorded as an attempt.
4. **Buffer gets the link** as the post's one asset and fetches the file itself.
5. **`text` in a content job is posted as given.** No model runs and nothing is rewritten:
   feedback on it fails with a sentence saying to queue the new version. Every check still runs.
6. **`[buffer] first_comments = false`** for a plan without them: the comment is left to him.

## Alternatives considered
- **A public bucket.** Simpler, but a video would be readable before he approves it.
- **A storage key for the worker.** It could then read and replace every file.
- **Buffer's new upload, which returns an asset id.** The better end state. Its call could not
  be read from the build environment, so it isn't guessed here.

## Consequences
- Buffer says media by URL stops on **2027-04-14**. `BufferPublisher` has to move to uploads
  before then; only that class changes.
- The same text on the same channel is still the same post, whatever its video.
- Nothing here looks inside a video. The check says so and leaves it to him.
- Stored videos are not deleted by the worker, which can't.
- Not proven: a real video through Buffer. The first one is watched.
