# ReplyDesk pipeline

ReplyDesk monitors new top-level comments on one creator-owned YouTube video. It drafts replies using creator-approved answers and PDF instructions. The local demo uses a simulated YouTube account. Live mode defaults to approving each draft before publication. [GitHub repository](https://github.com/beingaeditor/youtube-automation)

## From comment to reply

```mermaid
flowchart LR
    A[Start a campaign] --> B[Poll for comments]
    B --> C[Store unseen comments]
    C --> D[Match approved answers and PDF triggers]
    D --> E[Record the decision]
    E --> F[Queue a reply]
    E --> G[Flag for review]
    G -->|Creator approves or writes a reply| F
    F --> H[Check campaign and send]
    H --> I[Record YouTube reply ID]
    H -->|Delivery uncertain| J[Look for the existing reply]
    J -->|Found| I
    J -->|Delivery unconfirmed| G
```

1. **Configure and start.** Enter the channel and video in **Video & schedule** and add **Approved answers** or **PDF triggers**. The Campaign page shows the posting scope and reply wording. Start verifies that the signed-in channel owns the video. ReplyDesk records the approved configuration version. Editing an active campaign pauses it for re-authorisation.
2. **Poll and store.** The dashboard’s background poller or **Poll now** fetches comments. The reader uses YouTube’s `commentThreads.list` in live mode. The engine ignores comments before the configured start time and skips replies to the channel’s own comments. SQLite keys records by comment ID and saves pagination progress so an interrupted scan can resume.
3. **Route and compose.** Deterministic rules compare questions with the approved FAQs and video notes. PDF requests receive a download link for long-form videos or the channel-profile link name for Shorts. An approved answer and a PDF can share one reply. Unresolved parts go to review. A declined PDF or a casual mention receives no PDF reply.
4. **Review and send.** In the demo, supported replies enter the outbox automatically. In default live mode, drafts are held for the creator. The sender claims queued items, checks the campaign and rules, and uses `comments.insert` in live mode. The activity log records the decision, sources, send status, and reply ID when available. The creator can also send a separate follow-up for an unresolved question.
5. **Recover uncertain sends.** If a send times out, the sender looks for a matching reply in the thread using `comments.list`. If it finds one, it records the existing ID. If delivery remains unconfirmed, it asks the creator to check the thread before replying. Pause blocks attempts that have yet to start. A send already in progress can still complete.

## Run the demo

From the repository root, open the ReplyDesk folder and start the dashboard:

```powershell
cd replydesk
python -m replydesk serve --mode demo
```

Open [the local dashboard](http://127.0.0.1:8765/). In **Campaign**, review the rules, tick the confirmation box, and click **Start campaign**. In **Demo console**, select an example and click **Add & poll now**.

| Try this | Check for |
| --- | --- |
| `Can I get the PDF?` | One reply in **Activity**. In the long-form demo its link opens the worksheet. |
| `Where does the worked example begin?` | The approved answer gives `02:10`. |
| `Where can I get the link to your camera?` | An item in **Review queue** and zero automatic replies. |
| `I don't need the PDF` | An ignored comment and zero replies. |
| Click **Pause**, submit a new PDF request, then **Resume** and **Poll now** | The reply appears after resuming. |
| Under **Simulate a failure**, click **Timeout before next reply is saved**, submit a PDF request, then poll again | An **uncertain delivery** item in **Review queue** and zero replies. |
| Under **Reset demo**, choose **Reset as Short**, start again and request the PDF | The reply names the profile link and contains no URL. Reset replaces the current demo data. |

Run the automated checks from the same folder:

```powershell
python -m unittest discover -s tests -q
python -m replydesk walkthrough
```

The walkthrough uses simulated YouTube and writes `data/walkthrough/REPORT.md`. It replaces the previous walkthrough output.

## Where to look

| Layer | Files |
| --- | --- |
| Dashboard, local API and background poller | [static/index.html](static/index.html), [server.py](replydesk/server.py) |
| Configuration, ownership and approval | [config.py](replydesk/config.py), [service.py](replydesk/service.py) |
| Comment routing and reply composition | [router.py](replydesk/router.py), [answerer.py](replydesk/answerer.py), [matcher.py](replydesk/matcher.py) |
| Polling, sending, reconciliation and persistence | [engine.py](replydesk/engine.py), [store.py](replydesk/store.py) |
| Live API, simulator and Google sign-in | [youtube.py](replydesk/youtube.py), [oauth.py](replydesk/oauth.py) |

## Live handoff

The client’s YouTube pilot is pending. The [live setup guide](README.md#live-mode-client-test-pending) covers OAuth, campaign authorisation and revocation. Demo and live databases are separate. The OAuth token defaults to a location outside the repository. Before deployment, confirm the operator contact, retention and deletion procedures, and test one approved reply on a creator-owned test video.
