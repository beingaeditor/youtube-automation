# ReplyDesk: YouTube comment automation (phase 1)

ReplyDesk watches one creator-owned video and handles two recurring viewer requests:

1. **Questions.** It answers in the comment thread using only creator-approved FAQs and video notes, posted word for word.
2. **PDF requests.** When a viewer comments a trigger (`GUIDE!`, "send me the worksheet", and so on), it replies with access instructions:
   - long-form videos get the creator-approved download link;
   - Shorts get the exact channel-profile link label to tap.

The creator configures the campaign, reviews the rules, and presses Start. Demo mode posts supported replies automatically. Default live mode holds each draft for approval. The review queue also shows unsupported questions, PDF problems and uncertain sends.

Python 3.10+. Quota-reset handling uses the system time-zone database or the Python `tzdata` package on Windows. The walkthrough optionally uses `pypdf` to inspect the demo PDF.

## YouTube clipping

Run from this directory with Python 3.10+ and FFmpeg and ffprobe on `PATH`. FFmpeg needs the `libx264` and AAC encoders. Install `yt-dlp` and put a supported Deno or Node.js version on `PATH` for YouTube. Install `faster-whisper` for automatic selection. The first transcription with a named model downloads its weights. You can also pass a local model directory as `model_size`. [yt-dlp setup](https://github.com/yt-dlp/yt-dlp#dependencies) · [Faster Whisper setup](https://github.com/SYSTRAN/faster-whisper#usage)

```powershell
python -m pip install -U "yt-dlp[default]"
python -m pip install faster-whisper
```

### Create a highlight from the campaign video

In live mode, save the client's YouTube video and select **Campaign → Create best clip**. ReplyDesk uses that video, looks for the strongest self-contained moment, and exports one MP4. It shows the source interval and the reason for the choice alongside **Download MP4**. Allow time for the download, transcription and encoding. If speech gives no usable cut, ReplyDesk looks for sustained visual activity. Source videos that already fit in a short clip can be kept whole.

The dashboard uses the `small` Whisper model by default. Set `REPLYDESK_CLIP_MODEL` to a model name or local model path before starting ReplyDesk to override it. For a campaign video that requires YouTube sign-in for download, set `REPLYDESK_CLIP_COOKIES` to the path of a local Netscape-format cookie file.

### Use the clipping API from the app

Call `replydesk.clips` from a worker in the company app. Ingestion returns a `Source` with an absolute local path and duration in seconds. Keep that path with the job and reuse the same `Source` for all clips. Use `open_source` to reopen it after a restart. `select_manual` takes `HH:MM:SS[.ffffff]` timestamps or numeric seconds. `export_clip` returns the path, requested start and end, and ffprobe's actual MP4 duration in seconds.

If an authorized video requires sign-in, pass a local Netscape-format cookie file as `cookies_file`.

```python
from replydesk.clips import export_clip, ingest_source, select_manual, suggest_clips, transcribe

source = ingest_source(authorized_youtube_url, "data/clipping/sources")
manual = select_manual(source, "00:12:15.500", "00:12:47.000")
print(export_clip(source, manual, "data/clipping/exports"))

# Automatic mode, using the same local source. Review the proposed cuts before exporting.
proposals = suggest_clips(source, transcribe(source))
for proposal in proposals:
    print(proposal.start, proposal.end, proposal.reason)
# Export any approved proposal with export_clip(source, proposal, "data/clipping/exports").
```

For one automatic export, call `create_best_clip(source, "data/clipping/exports")` from `replydesk.clips`. Selection uses word timestamps, sentence boundaries, pauses, and English transcript cues for questions, demos, and results. The proposal API returns up to three non-overlapping 25–45 second cuts. A short or sparsely spoken video can yield fewer proposals.

---

## Setup and launch (Windows PowerShell)

```powershell
cd "C:\Users\samee\Documents\ChatGPT\youtube automation\replydesk"
```

Run the offline test suite:

```powershell
python -m unittest discover -s tests -v
```

Run the acceptance walkthrough. It writes `data\walkthrough\REPORT.md` and exits non-zero on any failure:

```powershell
python -m replydesk walkthrough
```

Start the credential-free demo dashboard, then open http://127.0.0.1:8765:

```powershell
python -m replydesk serve --mode demo
```

In the dashboard:
1. **Campaign:** review what you are authorising, tick the box, and press **Start campaign**.
2. **Demo console:** click an example comment, then **Add comment**. The background poller (every 15 s) picks it up, or press **Poll now**.
3. **Activity** shows each decision, its source, and what was observed. **Review queue** shows exceptions only.
4. Use **Pause**, **Resume**, the fault buttons (quota error, timeout after a successful send) and **Reset demo** (long-form or Short) to try the edge cases.

Useful CLI commands (demo):

```powershell
python -m replydesk inject "GUIDE please, and when does the example start?"
```

```powershell
python -m replydesk poll --mode demo
```

```powershell
python -m replydesk status --mode demo
```

### Data separation

| What | Where |
|---|---|
| Demo database + simulated YouTube | `data\demo\replydesk.sqlite`, `data\demo\youtube_sim.sqlite` |
| Walkthrough (wiped on each run) | `data\walkthrough\...` |
| Live database | `data\live\replydesk.sqlite` |
| Live OAuth token | `%USERPROFILE%\.replydesk\live-token.json` (outside the project) |

`data/`, `*.sqlite`, client secrets and token files are git-ignored. Tokens are never printed or logged.

---

## Local acceptance and client pilot

The November 26 pre-change checklist at commit `4f0543c` totals **7 passed and 6 failed** across 13 cases. Cases 2, 4, 7, 8, 10 and 13 failed. This historical checklist is separate from the unit tests and simulated walkthrough.

For local review, run the demo and try a worksheet request, an unrelated camera-link request, a decline, and Pause. On Windows, quota-reset handling needs the Pacific time-zone database; install `tzdata` if your Python installation lacks it.

## Live mode (client test pending)

1. In Google Cloud Console:
   - create a project and enable **YouTube Data API v3**;
   - configure the OAuth consent screen;
   - create an OAuth client of type **Desktop app**;
   - download its JSON to a location outside this folder.
2. Authorise as the creator. This opens Google consent and requests only `https://www.googleapis.com/auth/youtube.force-ssl`:
   ```powershell
   python -m replydesk auth --client-secrets "C:\path\outside\repo\client_secret.json"
   ```
3. Start the dashboard in live mode:
   ```powershell
   python -m replydesk serve --mode live
   ```
4. Under **Video & schedule**, enter your channel ID, video ID and type, then add your answers and triggers, then **Save**.
5. On **Campaign**, review the authorisation and press **Start**. Start calls `channels.list?mine=true` and `videos.list`, and refuses unless the signed-in channel owns the video.
6. To erase the live campaign and withdraw access, stop all live dashboards and polling processes, then run:
   ```powershell
   python -m replydesk revoke
   ```

### What the creator authorises

- **Google consent screen:** the `youtube.force-ssl` scope. Google describes it as "See, edit, and permanently delete your YouTube videos, ratings, comments and captions". It is the only scope `comments.insert` lists.
- **ReplyDesk's own authorisation screen** shows and records (config hash plus timestamp) the following:
  - the channel and the video;
  - the start time;
  - every approved answer, word for word;
  - every trigger and its destination;
  - sample public reply wording for both long-form and Short.

  Editing any rule while active pauses the campaign until the creator re-authorises.

### Policy hold: live replies currently wait for approval

The official YouTube API Services Developer Policies (checked 2026-11-26, https://developers.google.com/youtube/terms/developer-policies) include:

- **III.I.2:** you must not automate comments "without the user's prior specific and express consent".
- **III.C.3:** users "must have final control over the data that will be published".

**Unresolved issue:** does one up-front campaign authorisation (specific rules plus exact wording, shown before Start) count as "prior specific and express consent" for each later automatic reply? Google may instead read III.I.2 as needing consent per action. I could not settle this from the documentation.

**What the code does about it:**
- In live mode, every reply the engine would post automatically is created as **held**. It appears in the review queue as `live_hold` with the composed reply, and is posted on one click.
- Routing, answering, PDF matching, deduplication and reconciliation still run automatically.
- The demo runs the full automatic path.

To lift the hold after you resolve the question (for example with Google or counsel), set `REPLYDESK_LIVE_AUTO_SEND=1` before `serve --mode live`. It is deliberately not a UI toggle. Code: `replydesk/app.py:19`, `replydesk/engine.py:25`.

### Other live considerations (from the official docs)

- **Quota:** default 10,000 units/day, resetting at midnight Pacific. `commentThreads.list` = 1 unit, `comments.insert` = 50 units, so roughly 200 replies/day before polling cost. Raising quota requires an API Compliance Audit (III.D.3). On `quotaExceeded`, the engine stops polling and sending until the reset (`engine.py:31`).
- **Retention:** API data must be deleted or refreshed within 30 days (III.E.4.c). `python -m replydesk purge --days 30` clears viewer text and names but keeps comment IDs and decisions, so duplicate prevention still works. Schedule it daily for live use.
- **Privacy:** the sign-in command presents the local privacy notice, also accessible at `/privacy`. Before client deployment, publish operator contact details, verify retention for all stored identifiers, and arrange cleanup for consent withdrawn in Google settings. The local revoke command erases live campaign records even if the token is missing. If Google revocation fails, rerun it.
- **OAuth app verification:** I did not confirm whether `youtube.force-ssl` is classified sensitive or restricted, or the refresh-token lifetime for apps left in "Testing" status. Expect re-authorisation prompts until the app is verified or published.
- **Spam policy:** repetitive or templated comments and links that drive traffic off YouTube are risk areas (https://support.google.com/youtube/answer/2801973). Mitigations:
  - replies are only sent to viewers who asked;
  - one automatic reply is queued per comment, and the creator may send a separate follow-up for an unresolved question;
  - Shorts replies contain no links.
- **Text field:** `textOriginal` is only guaranteed for the comment's author, so the client requests `textFormat=plainText` and reads `textDisplay` for viewers' comments.

---

## Review handoff: where things live

| Concern | Implementation |
|---|---|
| **Polling** (interval, pagination, gaps, own-comment filter, start time, quota and backoff) | `replydesk/engine.py:70` `Engine.fetch`: a head walk from the newest page stops once it passes the newest stored comment. A walk cut short by an error or the page cap records a gap (continuation token + timestamp floor). Every walk is saved as open before the first fetch, and each page's comments are committed in one transaction with that walk's new position (`Store.commit_page`), so a worker killed mid-scan leaves an exact record of what remains. Gaps survive restarts and are resumed until they reach their floor. A rejected token is re-walked from the top. Interval loop: `replydesk/server.py:20` `Poller`. API call: `replydesk/youtube.py:83` `LiveYouTube.list_threads` |
| **Question answering** | `replydesk/answerer.py:99` `answer_clause`: canonical content terms (synonyms + stemming). It auto-answers only when one approved phrasing covers **every** fact word in the question (score ≥0.6). A related question with an uncovered word ("end" vs "start") goes to review, naming that word. Otherwise the question is unsupported, with the missing words named. Clause splitting: `replydesk/textnorm.py:43` |
| **Trigger matching** | `replydesk/matcher.py:64` `classify_clause`: per clause and trigger, returns `problem` > `declined` > `request` > `mention`. Covers bare keyword plus fillers, configured phrases, request verbs and question-form requests. `match_pdf` at `matcher.py:103` |
| **Combining intents into one reply** | `replydesk/router.py:50` `route`: both intents evaluated independently; resolved parts become one reply (answer first, then PDF instructions); unresolved parts become review items |
| **PDF delivery** | `replydesk/router.py:21` `pdf_instructions` (long = `{url}`, Short = `{profile_label}`, no links). Config validation that Shorts wording has no URL: `replydesk/config.py`. Demo PDF: `replydesk/demo.py:71`. Served at `/files/…`, simulated profile page at `/demo/channel` (`server.py`) |
| **Duplicate prevention** | `replydesk/store.py:40` comment ID primary key; `store.py:76` `UNIQUE(comment_id, purpose)` on the outbox; `store.py:266` `save_decision` only routes comments still `new` (atomic); `store.py:331` `claim` (BEGIN IMMEDIATE + lease; stale `sending` becomes `unknown`); `store.py:233` poll lease |
| **Pause, uncertain delivery, and stale replies** | The sender checks active status when recording each send attempt. An already-started send can still complete. After an ambiguous send it checks the thread. If it cannot confirm delivery, a person checks the thread before deciding whether to reply. Changed rules or video can rebuild, cancel or hold queued replies. |
| **Authorisation, start/pause/resume, review replies** | `replydesk/service.py:70` summary; `:107` `_verify_ownership` (shared); `:122` start; `:140` pause; `:147` resume (re-auth and ownership re-check if rules changed; failure leaves it paused); `:174` `review_reply` refuses a reply unless the comment's video is the campaign's current, authorised video; `:50` config edits auto-pause |
| **YouTube boundary** | `replydesk/youtube.py`: `LiveYouTube` (official API over HTTPS, error mapping at `:146`) and `SimYouTube` (`:166`, demo only, same JSON shapes, persistent, fault injection) |
| **OAuth** | `replydesk/oauth.py:79` loopback + PKCE consent; `:124` refreshing token provider; `revoke` |
| **Tests** | `tests/test_routing.py` (matching, answering, related-question and polarity cases, composition, Shorts); `tests/test_engine.py` (end-to-end, pagination, restarts, overlapping threads, timeouts, crash mid-send, quota, pause race, re-auth, first-round review regressions, live hold, retention, live error mapping); `tests/test_crash_recovery.py` (worker hard-killed after page one, fresh worker recovers all 102 comments); `tests/test_scan_upgrade_video.py` (page-cap continuation across restarts and arrivals, rejected tokens, upgrade of a populated original-schema database from `tests/fixtures/schema_d248a65.sql`, video binding) |

### Review fixes (after commit d248a65)

Four P1 findings from review are fixed. Each has a regression test that fails on the original code and passes now (`tests/test_engine.py` class `ReviewFindings`; `tests/test_routing.py` related-question tests).

| Finding | Fix |
|---|---|
| Resume after changing the video skipped the ownership check | Start and Resume share `_verify_ownership`. A missing video, another channel's video, or an API error leaves the campaign paused with the new rules unauthorised. |
| A queued reply could publish an obsolete PDF link | Each outbox row stores its `config_hash` and `video_id`. Before sending: a different video holds the reply for review; older rules rebuild it from the current rules, or cancel it with a review if it no longer applies. In live mode a rebuilt reply needs fresh approval. |
| A failed poll could permanently skip comments | Superseded by the gap design in the second round (below). |
| "When does the worked example end?" was answered "starts at 02:10" | Auto-answer requires one approved phrasing to cover every fact word in the question. Cost words (paid, price, fee) are no longer synonyms of "free". The demo answer no longer starts with "Yes", since it is approved for both "is it free" and "do I have to pay". |

### Review fixes, second round

Three more P1 findings are fixed. Their tests are in `tests/test_scan_upgrade_video.py`; on the original commit they fail the same ways the reviewer described.

| Finding | Fix |
|---|---|
| A capped poll never reached the next page (polls imported 100, 0, 0 of 101) | Scans now persist their continuation as **gaps**: a page token plus the timestamp floor below which coverage is complete. Each poll runs a head walk (newest comments first) and then resumes gaps, each with its own page budget. Floors are timestamps, so page tokens shifting as comments arrive cause re-reads, not skips. Tested with a 1-page cap: the comment counts go 100, then 101, across worker restarts; with 150 arrivals mid-backlog, all 400 comments are stored. |
| Replies queued before the upgrade could still publish an obsolete link | On open, the database migration recovers each queued reply's rule version (from the version that routed its comment) and video (that version's config hash covers the video ID). Rows that still cannot be verified are held with an `unverified_reply` review, and the send path holds any reply whose origin is unknown. Tested with a populated original-schema fixture, and once by hand on a database created by the original release: the queued GUIDE reply was recovered, and after the link changed, the new link was posted. |
| A review from video A could post after switching to video B | Comments and reviews now record their own video. `review_reply` refuses unless that video is the campaign's current, authorised video, and stamps the reply with the comment's video, not the campaign's. The send path compares the comment's video with the current one and holds on mismatch. |

### Known limitations / next steps
- Matching is deterministic and rule-based, which keeps it explainable and credential-free. Unusual phrasings go to review rather than being guessed. Adding phrasings in **Approved answers** is how the creator widens coverage.
- The full-coverage rule is strict on purpose. A question with an extra meaningful word the approved phrasings lack goes to review, even when the answer would have been right.
- A comment that appears late with an older timestamp (for example, held by YouTube and approved afterwards) can fall below the scan floor and be missed. Handling YouTube's held-for-review comments is not implemented.
- One campaign per data directory. Multi-video campaigns and website scraping (the existing `definedge_*` files) are later phases.
- Creator replies from the review queue are posted by the engine, so they also wait while the campaign is paused.
- The live client has unit coverage for parsing and error mapping only. **No call to the real YouTube API has been made.**
