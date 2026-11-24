# Scripts

Small tools that use the toolkit as a library. They are not part of
the `gmail-toolkit` command (nothing in `src/` imports them); they
are kept here the way `diagnostics/` keeps its one-off scripts. Run
them from the project root, in the project venv.

## archive_missing.py — sender backup check-and-fetch

Checks one sender's live Gmail against the local archive and fetches
only what's missing, so a sender can be deleted from Gmail with the
backup already proven — instead of trusting a `--limit N` archive run
to have reached everything. (Gmail's list can return the same
Message-ID more than once, so a `--limit` run can spend its whole
limit on duplicates and never reach the older messages: seen live
2026-11-24, 37 listings for 20 unique 000webhost messages, where the
first `--limit 20` run only reached the newest 10.)

```powershell
python scripts\archive_missing.py [--from DOMAIN-OR-ADDRESS] [--exports-dir exports] [--limit N] [--yes]
```

With no `--from` it prompts: `From (domain or address): `. Type a
domain (`000webhost.com`) to search `from:000webhost.com`, or a full
address (`clients@000webhost.com`) to search that sender only.
`--yes` skips both confirmations; `--limit` caps the live messages
considered.

### The two-stage review

1. **List first (cheap).** The script lists the live matches (5 units
   a page) and prints the live count before fetching anything else.
   If the count is over 500 it warns that the header check costs ~5
   units per message and asks whether to continue.
2. **Compare, then confirm.** It fetches only the `Message-ID` and
   `From` headers per message, compares each one against the local
   archive with the same dedup the archive path uses, and prints:
   live messages (Gmail IDs), unique messages (by Message-ID),
   already archived, missing, and duplicates within live. If
   anything is missing it prints the estimated archive cost (~10
   units per missing message: full + raw fetch) and asks
   `Archive K missing message(s)? [y/N]` before fetching anything.
   Declining either prompt exits 0 with `Aborted — nothing archived.`

A message with no `Message-ID` header cannot be proven archived
from headers alone, so it counts as missing; the archive step's own
dedup is the backstop and skips it with the proper reason if it is
already present.

### What it fetches

Exactly the missing messages (first Gmail ID per missing
Message-ID), via `archive_message_ids` with `save_eml=True` and no
labelling — the same dedup, slicing, quota pacing, and retry as
`archive recent`. The script installs the quota limiter exactly as
the CLI does before any API call; a standalone script does not get
the CLI's limiter automatically, and without it the header check
would go out unpaced.

### Example run shape

```text
Live messages matching from:000webhost.com: 37
Fetching Message-ID headers for 37 message(s)...
Live messages (Gmail IDs): 37
Unique messages (by Message-ID): 20
Already archived: 10
Missing: 10
Duplicates within live: 17
Estimated archive cost: ~100 units (10 message(s) x ~10 units).
Archive 10 missing message(s)? [y/N] y
10 archived, 0 skipped.
```
