# ADR-0031: Sources named for a piece: these first, or only these

- Status: accepted
- Date: 2026-12-22

## Context
The content agent researches by searching. Sometimes he already knows where the answer is: a
few pages, or a passage of his own. He wants to say "look at these first", or "use only these".

## Decision
1. **Three task inputs.** `sources` (up to five https links), `source_text` (text he pasted, up
   to 20,000 characters) and `sources_only`. They are checked before anything is paid for.
2. **The worker opens no link itself.** Named pages are read through the same search service
   that already supplies page text (`SourceReader`, a port beside `SearchClient`). A link is
   only ever handed to that service, so a link can't point the worker at its own network.
3. **Named text is untrusted like any page.** It reaches the model inside escaped `<source>`
   tags with code-assigned ids (ADR-0007). No prompt changed.
4. **"These first" is a matter of order and room**, not of asking the model nicely: named
   sources take the first ids and three times a search result's room, and the search fills
   only the places left. A link that can't be read becomes a gap.
5. **"Only these" searches nothing.** If a link can't be read, the task fails and says which,
   instead of writing from something else.
6. **Pasted text is never listed as a source link** in a post: it has no address.

## Consequences
- "Only these" limits what is read. The writer still writes from cited findings and the
  critic checks against them; neither is a proof that no outside fact slipped in. His approval
  stays the last check.
- A file that isn't a public page (a book as a PDF in a private drive) can't be named by link.
  Its passage can be pasted.
