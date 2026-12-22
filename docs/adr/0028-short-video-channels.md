# ADR-0028: One video, sent to TikTok, Instagram and YouTube too

- Status: accepted
- Date: 2026-12-22

## Context
A video could go to LinkedIn through Buffer (ADR-0027). He wants the same one on TikTok,
Instagram Reels and YouTube Shorts.

## Decision
1. **One job and one approval per channel.** Each preview names one channel and says exactly
   what goes there. A yes for one is never a yes for another.
2. **`youtube` is a platform**, next to `tiktok` and `reels` (Instagram).
3. **`title` is part of the approved content**, 100 characters and no `<` or `>`. Every check
   reads it with the text. YouTube is held without one.
4. **These three are held without a video.** The check states the length and shape Buffer can
   send by itself, because nothing here opens the file.
5. **`BufferPublisher` sends what each network requires and nothing more**: a reel shared to
   the feed; a public YouTube video in Education, not made for kids.
6. **The worker logs the channels its key reaches at every start**, so adding one needs no
   other tool.

## Consequences
- Buffer turns a video outside its limits into a reminder on his phone. That is not visible
  here: the outcome says Buffer has it, and he looks at the channel.
- The field names were read in Buffer's reference through a search tool. A wrong one is
  refused before anything is posted. The first post on each channel is watched.
