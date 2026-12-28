# agent-approvals

AI agents ask a person for approval as cards in a Slack channel. The person presses a button, or replies in the card's thread with anything they want. That answer is typed straight back into the agent session that asked, whether that's Claude Code, Codex or Antigravity. If that session isn't running, nothing starts it: the answer waits until the agent is back and checks for it.

```
agent ──approvals submit──▶ card in #approvals ──▶ you: ✅ / ❌ / reply in the thread
  ▲                                                        │
  └──── "[Approvals] AP-0013 ... approved it" ◀── listener ┘   (waits if the session isn't running)
```

- **One card per request, shaped to how you'll judge it.** Its type (creative, public reply, budget, purchase, money, player message, price, experiment, store or web page, content, email in your name, account action) says what the action is. Its shape says how you answer: a yes or no; today's screen beside the after, swipeable, with the change outlined; a set of related changes with a yes, a change or a no on each row and Approve all; a pick between options shown side by side; a batch with Pick which; words in your name you can edit before they go. Every card says what a yes covers and what happens with no answer.
- **The card keeps going after the yes.** The agent posts each step on it (built, waiting at Apple, live, the first read) until the thing is really out, and a condition only you can clear shows as waiting on you, on the card and in the morning list. These redraw the card in place, without a notification.
- **The card names the thing it decides.** The decision, a Process V2 stop and the original Slack request each get their own line when available.
- **An email or reply card says whom it goes to.** `recipients`, the address or handle exactly as the place writes it (a player's thread, account or review id, never their address), is shown on the card under From, and the pod dashboard moves the person whose route it is when the card is done. Where no listed place fits, `other` says where and whom in a few words. A card from before has none, and nothing guesses it from its words. Its line on your phone and in the daily list says where its words go from that field ("💬 On X", "⭐ On the App Store") in place of its type's emoji, so a message on X filed as an email card no longer reads ✉️.
- **One thread per request.** Your replies are feedback, and each reaches the agent within seconds as its own message, even mid-task, so a correction is never held back. The agent's questions and its next versions arrive in the same thread, and the first post always shows the newest version with working buttons.
- **Answers reach the agent that asked.**
  - A running session gets the answer typed into its terminal pane.
  - A pod member is its tab: the tab labelled for it in its pod's workspace, with a session running in its folder, as the pods' own `./pod list` shows. Whatever starts it again (its pod, a move to another account, a fresh session typed in by hand, a new tab), its answers, its deputy's or reviewer's role and its email replies go to the session in that tab. Another copy of its role, or a chat opened in its folder elsewhere, shares its folder and its name and gets none of them. With nothing running in its tab its answers wait, and nothing starts it.
  - A session that isn't running is never started for an answer: you decide when an agent runs. The thread says the answer is waiting, and the agent picks it up with `approvals inbox` when it's back, which the skill tells it to run whenever it picks work back up. Answers that came while it was stopped aren't typed in when it returns either. Any other agent started again in a new session is not stopped: when the session that asked is gone and the same agent (the name it gave, from the same folder) runs in a newer one, on any machine, the answer is typed in there and its open cards go with it.
  - A session that moved to another account, or whose work continued in a new session after a usage limit, is found by its content, and the newest one that can still work gets the answer. Nothing is typed into a session stopped at its usage limit.
  - Answers on different cards never wait on each other: each card's answer goes to its agent as soon as it is given, whatever the agent has or hasn't acknowledged on its other cards. Answers on one card arrive in the order they were given.
  - Every answer is checked in the session's transcript and marked 📨 in Slack. 📨 means it was typed into the session, or the agent took it from its inbox, nothing more.
  - The agent then replies in the thread: after a decision, one line on what it understood and what it's doing now; after a reply or a question, its answer (`approvals answer`, verdict first) or its next version, with nothing before it. If feedback reopens the design or plan, one acknowledgement instead, with no new version. If nothing comes within 10 minutes, the thread gets one warning, so a delivery never looks like a handled answer; the reply stays in the agent's inbox and is not typed in again. Recording his answer with `approvals record` counts as a post.
  - When a card comment reached the agent through a named Pod Base receipt, the addressed seat can answer it directly with `approvals answer <card> --receipt <line> -- "<reply>"`. The reply appears on the card and, for a comment from Slack, in the card's Slack thread.
- **A morning list of what's waiting on you.** At 8 am each day the service posts one message in each approver's channel that mentions them and lists only their cards waiting on an answer, grouped by when it closes, or by when its agent needs the yes if that's sooner (today, tomorrow, later), each linked to its card. It also lists cards that closed with no answer since the last list, since you can still answer them: their buttons still work (a set's rows excepted), and the agent is told your answer came after the deadline. All day it keeps that message current: each line is struck through, with what happened, once the card stops waiting on them.
- **Answer from the list in one tap.** Under each card waiting on you are its buttons: **Approve** (a yes to all of it: every plain row of a set, every item of a batch; a choice shows its options instead, unless they're pictures or videos you need to see; a row that needs its own yes, like each store on a release card, gets its own Approve named for it), **Deny**, and **Remove**, which takes a card that shouldn't be waiting on you off the list: it closes with nothing approved, and the agent is told it's no verdict on the idea. Each tap is the same press as the card's own buttons, and its line crosses off within a second or two.
- **The same list whenever you ask.** Post anything in the channel itself, not in a card's thread ("what's waiting?"), and within seconds the service posts a fresh list at the bottom, without mentioning you. Only the newest list is kept current; the one it replaces shrinks to a link to it.
- **A second reader for money.** One agent session, the CFO, can review every budget, purchase and money card. It hears each one as it's posted, each new version and each of your answers, and puts its read in the card's thread with `approvals note`, so it sits beside the ask when you decide. Nothing waits on it, the asker's side doesn't change, and with no reviewer set up nothing changes at all.
- **A deputy for each approver.** The default approver and each named one can have a deputy: one agent session that hears every card addressed to them as it's posted and makes its own call on each, from what that person has taught it: approve it for them, send it back to its maker, or leave it for them, with one or two sentences of why. A learning (something taught, written down) is its approver's alone to approve. The deputy's approve reaches the asking agent as their yes for the whole card (every row, the ones marked as needing their own yes included; on a card that asks for a pick it takes the pick the card names, and says so), the card says "🤖 Auto-approved" with its why, and a **Take it back** button turns it into their no at any time, even after the agent is done. Right after the 8 am list, one message sums up the calls since yesterday morning; the default approver's has a button to turn auto-approval on or pause it. Which cards to approve is the deputy agent's own judgment; the tool only carries the call. The agents that post cards change nothing they do. A leader can have their deputy quiet: it works as before, and its words and summary aren't shown in Slack.
- **Agents learn it from a skill.** The `approvals` skill teaches when to ask (only when a yes is required, and once), how to write a card someone can decide from at a glance, and what to do with each kind of answer.

## Requirements

- macOS (a launchd service) or Linux (a systemd user service). The command itself is plain Python.
- [uv](https://docs.astral.sh/uv/).
- A Slack app, with:
  - Socket Mode on, and an app-level token with `connections:write`;
  - Interactivity on, which Socket Mode carries;
  - the bot event `message.channels` (`message.groups` for a private channel), so a reply in a thread is read within seconds rather than on the next pass through every card's thread;
  - bot scopes `chat:write`, `chat:write.customize`, `channels:history` (`groups:history` for a private channel), `channels:read`, `reactions:write`, `files:write`, `files:read` and `users:read`;
  - for cards sent to the approver's team, bot scopes `im:write` to open direct messages and `im:history` to read their threads;
  - the bot invited to every approver's channel.
- To deliver into agent sessions: [Herdr](https://herdr.dev), with agents running in Herdr panes. Without it, answers wait in each agent's `approvals inbox`.

## Install

```bash
git clone git@github.com:aelaguiz/agent-approvals.git
cd agent-approvals
make install MACHINE=laptop
```

`MACHINE` names this machine, once; it's kept in `~/.approvals/machine.json`. The first run creates `~/.approvals/config.json` from [config.example.json](config.example.json) and stops. Fill it in, then run `make install` again. That run:
- installs the `approvals` command with `uv tool install`;
- copies the skill into `~/.agents/skills/approvals` (Codex) and `~/.claude/skills/approvals` (Claude Code);
- starts the `com.agent-approvals.listener` service (`agent-approvals` on Linux);
- runs `approvals doctor`.

`make verify_install` checks all of it.

| Setting | What it is |
| --- | --- |
| `channel` | The default approver's channel id. |
| `approver` | The default approver's Slack user id, whose button presses and replies count on their cards. |
| `approver_name` | What cards and agent messages call the default approver. |
| `approvers` | Optional. Named approvers, each with their own `approver`, `approver_name` and `channel`. See [More than one approver](#more-than-one-approver). |
| `team` | Optional. Up to five people who can answer cards for the default approver. Each short name gives a Slack `user` id and display `name`. Each person's hours (the days they work, from and to, in their time zone) come from the pod dashboard's record, where they set them; a person with none set there gets messages at any time and a 9:00 to 18:00 weekday return clock. A hub that keeps its team in these settings, with no `record_url`, can give an entry `quiet` hours, which also hold weekend messages, and weekday `work` hours, in the workspace's `timezone`. |
| `team_answers_any` | Optional boolean, `false` by default. Set to `true` to let the default approver and everyone in `team` answer any card in this workspace. |
| `handoff_hours` | Working hours after scheduled delivery before an unanswered card goes back to the approver. Defaults to 3. |
| `list_as` | Optional. `{"name": "Approval desk", "icon_url": "https://example.com/desk.png"}` gives the morning list, lists asked for, and the deputy's summary their own name and picture. Unset: the app's usual name and picture. |
| `bot_token_file`, `bot_token_key` | The env-style file holding the bot token, and the variable name in it. |
| `app_token_file`, `app_token_key` | The same for the Socket Mode app token. |
| `timezone` | For deadlines shown on cards and the morning list's 8 am. |
| `default_herdr_session` | Where the listener opens panes when an agent's own Herdr session is gone. |
| `video_share_command` | Optional. A command that publishes a video and prints `URL: <link>`. Without it, videos go into the card's thread, where Slack plays them. |
| `page_share_command` | Optional. Publishes journey folders and related-card pages. The command takes `--title`, `--description` and the folder path and prints `URL: <link>`. Set it on the hub for related-card pages. |
| `page_slug_flag` | Optional. The share command's flag for a stable page address, for example `"--slug"`. The hub passes the flag and the group's saved random slug. With the flag unset, card buttons follow the address returned on each rebuild. |
| `test_approver` | For test runs only. A user whose `[test reply]` posts count, and only on TEST cards. |
| `hold_minutes` | Optional, read on the hub only. With a deputy appointed, a new card isn't posted until the deputy leaves it for its approver, a person answers it from the dashboard, or this many minutes pass with no call (never more than half the time left to the card's deadline). A card the deputy approves or sends back is never posted. Unset or `null`: every card is posted as it is filed. |
| `hold_over` | Optional, read on the hub only. Days on which no open card should close, such as a holiday: `{"from": "2026-12-24T00:00-06:00", "to": "2026-12-28T00:00-06:00", "until": "2026-12-28T18:00-06:00"}`, each with its UTC offset. An open card due to close from `from` until just before `to` closes at `until` instead, and so does the return of a card handed to a teammate. A closing time the card's maker set (`deadline_hours`, or minutes when it was submitted) stays. Cards already open and cards posted later are both moved, with no message. Unset: nothing moves. |
| `alarm` | Optional. `{"channel": "<Slack channel id>", "wake": ["<program>", "<arg>"]}` posts delivery alarms to that channel and runs the command with the alarm on standard input. A leading `~` in the program path is expanded. For a hub that reads cards from the record, the channel also receives an outage alert after 180 seconds of failed reads and a recovery when reads resume. These two messages go directly to the channel without running the wake command. |
| `id_prefix` | Optional. What request numbers start with; `AP` unless set. Each Slack workspace needs its own. |
| `folders` | Optional. Agents working in these folders, or inside them, use this workspace. See [More than one Slack workspace](#more-than-one-slack-workspace). |
| `record_url`, `record_token_file`, `record_token_key` | Optional. The pod dashboard's address, and the env file and key holding the token its `POD_DASHBOARD_HUB_TOKEN` is set to (`APPROVALS_RECORD_TOKEN` or `POD_DASHBOARD_HUB_TOKEN` in the environment, or a raw `record_token` in a machine's own settings, also work). When set, the hub keeps every card in the dashboard's record instead of in `requests/`, and works from the record's answers: see [When the record keeps the cards](#when-the-record-keeps-the-cards). |
| `public_record_url` | Optional. Public URL of the pod dashboard used when linking to video attachments on dashboard comments in Slack; defaults to `record_url`. |
| `pod_command` | Optional. Path to the `./pod` executable used to resolve seats running from external seat homes (`~/pod-homes/<pod>/<member>` or `$POD_HOMES_DIR/<pod>/<member>`). Overridden by `POD_COMMAND`; when omitted, `pods.py` discovers a workspace `<repo>/pod` whose `pods/<pod>` owns the seat. |
| `hub`, `hub_url` | Optional. The machine that holds the records and the Slack connection, and where the others reach it. See [More than one machine](#more-than-one-machine). |

Tokens stay in their own files (or in `SLACK_BOT_TOKEN` / `APPROVALS_RECORD_TOKEN` environment variables in a container); the config only points at them.

When someone saves a new draft learning in Pod Base, its leader gets a DM from their deputy's Slack app, unless that deputy is quiet. Then no DM goes, and the draft waits on Pod Base's Learnings page. The DM shows the draft, **Use it**, **Drop it**, and a link to the learning in Pod Base. The hub edits that DM when the words or decision change. A later learning approval card about the same draft takes over the original message with the card's words and controls, including "Reply here to change it." Learning cards filed without a queued draft still get their own deputy DM, except while the deputy is quiet, when Pod Base refuses the card.

Each workspace's hub reads its deputies' bot tokens from `APPROVALS_DEPUTY_SLACK_TOKENS`, a JSON object keyed by approver target (`""` for the workspace approver). The apps need interactivity and the `chat:write`, `im:write` and `im:history` bot scopes. The hub uses DM history to recover a post if Slack's response was lost before Pod Base kept its timestamp. The hub logs delivery failures and retries the outstanding draft. Button presses reach the Pod Base record through the deputy app's Slack callback.

### When the record keeps the cards

With `record_url` set, the pod dashboard's record is where every answer lands, and the hub carries each one out:

- **The hub doesn't connect to Slack.** The Slack app's Socket Mode is off, and its interactivity and events go to the record's own address. The record takes every press and pop-up answer, keeps it, and only then answers Slack; it refuses in the words the buttons always used, in the presser's thread. It opens each pop-up from the ones kept with the card's version, so a pop-up opens while the hub is stopped.
- **The hub carries out every answer the record took**, oldest first, with the same steps a press runs (the card redrawn, the list crossed off, the asker told), as it hears each card change on the record's stream of changes. The write that carries one out names it, so the record marks it carried out once, and refuses it once. Passes can run at once (the one the stream starts and one an answer given on the hub starts), with no order across them; a pass that finds an answer another pass already carried out or refused tells nobody anything about it. When the hub starts, it carries out whatever was taken while it was stopped. If its own steps refuse an answer (the card moved on in a way the record's rules don't cover), the presser is told in Slack, as before, and the record marks the answer refused with those words.
- **Every version is kept with its pop-ups**: the card as asked, Change, Edit the words, each quote and picture's own, and Pick which once for each number of ticks. The first write of each version draws them; on start the hub draws them for any version without.
- **The hub's own deadlines and hand-backs, the deputy's calls and answers recorded with `approvals record` go through the record too**, which refuses them in the same words the commands always printed. `approvals call` and `approvals record` on any machine send theirs to the hub, which has the record take it and carries it out before the command returns.
- **Who decides, the team and the deputy are the record's**: `approver`, `approver_name`, `channel`, `approvers`, `team` and `team_answers_any` are read from it, and every other machine asks the hub for them. Each teammate's hours are the record's too: their working hours on their days, in their own zone, with the rest of the day quiet. Only the approver switches auto-approval, with the button on the morning summary; the hub redraws the summary when the record says it changed.
- **A thread reply is read at once** when the record says a line was said on the card (the record keeps a card's Slack thread on the card itself), and otherwise on the usual pass through every card's thread, which reads the most recently active cards first, so after a restart the cards in conversation are read in the first minutes, not after the older ones.
- **A comment typed on the card on the pod dashboard is his reply in the thread.** The record takes it first (a `comment` answer, with the page's key, so trying again never makes a second one). The hub posts it in the card's thread as "💬 Amir replied on the card:" with his words quoted, uploads any attached pictures to Slack under the words, and appends a link back to the card on the dashboard (`public_record_url` or `record_url`) for attached `.mp4`/`.mov` videos rather than uploading video as an image. It takes that post's Slack id as the reply's (so 📨 lands on it and the dashboard shows the line once), and hands it to the asker exactly as a reply in the thread, saying "on the pod dashboard". Slack refusing the post refuses the comment, and the record keeps Slack's words for the page. The post is made once per comment: the hub marks the comment as being posted in its own folder before posting, keeps the post's id there until the record has the reply, and a pass that finds the mark leaves the comment alone. If the hub stopped between posting and keeping the id, or Slack never answered the post, the next pass looks in the card's thread for the hub's own post of those words since the mark, takes it if it is there and posts only if it isn't; until then the comment waits, neither refused nor posted again.

From an active agent seat, use `approvals hand REQ-0001 --to bob --by-directive DIR-100 --hours 4` to hand a card to a teammate under the approver's directive. Use `approvals take-mine REQ-0001 --by-directive DIR-101` to return it to its approver. Neither command decides the card. Both take multiple card numbers, accept a `--reason` of up to 500 characters, and can preview the action with `--dry-run`. Without `--hours`, a handoff uses the workspace's usual working-hour window.

The commands wait up to 15 seconds per card for the record to confirm the outcome. They exit 0 if all succeeded, 1 if any were refused, or 2 if none were refused but at least one is still pending.

### More than one approver

One Slack workspace can send cards to several approvers through the same app and listener. The top-level `approver`, `approver_name` and `channel` remain the default. Add other approvers under short names in `approvers`, using their Slack user and channel ids:

```json
{"approvers": {"lead": {"approver": "UOTHER", "approver_name": "Team lead", "channel": "COTHER"}}}
```

`approvals submit card.json --to lead` sends the card to that approver; for a set, the same `--to` applies to every card. An unknown name is refused with the workspace's available names. The agent's own repository says which decisions go to whom. A `"to": "lead"` line in the card file does the same. If it disagrees with `--to`, or the files in a set name different people, nothing is sent. With neither, the default approver gets the card.

Each card keeps its approver's short name as `target`; old cards without it still use the default. Its posts, updates and thread use that approver's channel. On a card with a named target, only that approver's buttons, pop-ups and replies count when `team_answers_any` is off. Each approver gets a separate morning list; posting in their channel asks for their list. Each approver's deputy gets notices for that approver's cards; `approvals deputy --for <name>` appoints a named approver's. Removing a named approver from config while their cards still exist makes commands on those cards fail with an error rather than send them to the default.

Set `"list_groups": ["Emails", "Fixes"]` on a named approver in the hub's `approvers` configuration to give their list
those headings instead of closing days, over as many messages as every waiting card needs. `approvals sort "Emails" AP-0001 AP-0002`
puts cards under one; their deputy is asked to sort each card, and an unsorted card shows under Other.

Set `"compact_layout": true` on a named approver in the hub's `approvers` configuration to show a single picture
above the proposal summary in Slack, followed by the card's quoted words. Original gallery images stay in the thread, and the full card remains available
from the dashboard link. This applies to open cards and travels with the hub's approver list.

### A card sent to the approver's team

With `team_answers_any` on, the default approver and anyone in `team` can use the buttons and pop-ups or reply in the channel thread on any card, even when it went to someone else. Only the card's own approver can remove it, take back a deputy approval, use **Back to me** or **Hand to**, switch the deputy on or off, or ask for a fresh list in the channel.

With `team` set in [the workspace config](config.example.json), the deputy can leave a card for the default approver with `approvals call AP-0001 --his --also riley --why "<why>"`. Both people read the same why. The approver keeps the card in the channel and can answer immediately. A card only a named approver should answer goes back with `--bounce` instead, and its maker sends it again with `approvals submit --to <name>`. If Riley has hours, the deputy's direct message waits until Riley's next working hours, in Riley's time zone, unless the call adds `--urgent` to send it on the next sweep.

The default approver can use **Hand to Riley** on the channel card or the morning list. The card moves to **With your team** and leaves the count of cards waiting on the approver. Riley can answer as soon as it is handed over. The direct message also waits for Riley's working hours if Riley has hours. The return clock starts at scheduled delivery and counts only time inside Riley's working hours, on Riley's days. The card's deadline extends if needed to give the approver its usual window after the return. An unanswered card returns with a mention in its Slack thread. If Riley answers one row or replies and the agent answers without posting a new version, the open card stays with Riley past the return time. **Back to me** restores the card to the approver's list and Riley can still answer; pressed before the message reached Riley, it means the message never goes out.

On a handed `AP-*` card, Riley can choose **Send to Amir** and include an optional one-line note. Amir sees the note on the card and in its thread, and the deputy is told. **+1 workday (1 left)** adds eight working hours once per card. One working hour before return, Riley gets a Slack DM with those same controls for the cards coming due. A warning held by quiet hours leaves one full working hour after it goes out. On automatic return, Riley gets a receipt in the original DM thread. Cards sent as an extra copy by the deputy still use **Not mine**.

Riley can use the card's buttons and reply in either thread. The first answer stands, and an answer from Riley names Riley and counts as the approver's for the card as written. When `team_answers_any` is off, sending a card back ends Riley's access. A revision keeps an unreturned hand-off with Riley and starts a fresh clock. The deputy makes a new call for each version and can use `--also` only if it has no current send. The morning summary shows team sends when auto-approval is on, and `approvals history` shows hand-offs, deliveries and returns.

A card addressed to a named approver (`submit --to <name>`) has **Assign** instead of **Hand to**. Its approver picks the default approver or another named approver, adds a note if they want one, and the card moves to that person's own approvals channel and list with who assigned it and the note. It leaves the first approver's list and stays with the new person: nothing brings it back on a timer, and its deadline is extended if needed so they have at least one full working day. Their answer counts as the card's answer. **Not mine** or **Back to me** returns it. The asker is told who has the card each time and has nothing to do.

Set `"remind_open": true` on a person's `team` entry in the hub's workspace config to give them a private reminder each time they decide a card in Slack. It appears in the same thread and links to their other open cards, oldest first, with how long each has waited. A row decision counts too. If the dashboard record supplies the team, match the person's short name and Slack `user` in the hub's config.

The open direct-message thread also shows the asking agent's answers, acknowledgements and questions, along with the approver's replies, once a hand-off is delivered or a teammate responds to a deputy's send. The listener checks open direct-message threads on a 15-second schedule.

### More than one machine

Agents on several machines can share one approvals channel, each getting its answers in its own session.

- **One machine is the hub.** Name it in `hub`, with the address the others reach it at in `hub_url` (`http://<hub>:8790`), and give every machine the same config. Slack hands each button press to only one connected listener, so only the hub connects. It keeps the records, watches the threads, posts the morning list, and serves the records to the other machines over HTTP on `APPROVALS_HUB_PORT`, `PORT`, that URL's port, or `8790` (with an unauthenticated `GET /healthz` probe).
- **Every machine runs the service.** On the hub it does everything. On the others it asks the hub every 5 seconds for answers waiting on the sessions there and types them in, the same way the hub does for its own.
- **Each card names the machine it was asked from**, the name `make install MACHINE=<name>` gave, and follows the agent when it runs a command from another machine. An answer the named machine can't deliver because the session isn't there goes to whichever machine has the session's transcript.
- **Only machines that can post as the bot reach the hub.** They post to Slack themselves, and the hub accepts calls signed with a key derived from the bot token. A workspace whose bot token this machine can't read gets no service here, and its commands stop with that error before saving anything.
- **When the hub is down,** commands on the other machines fail with that error, and answers wait until it's back.

### More than one Slack workspace

One install can serve several Slack workspaces, each with its own bot, default approver and optional named approvers. Agents use the same skill and the same command in all of them, and never choose a workspace themselves.

- **Add a workspace** by giving it a folder inside `~/.approvals`, such as `~/.approvals/acme/`, with its own `config.json`: its channel, approver and token files, an `id_prefix` of its own (`AC`), and the `folders` its agents work in. Its bot needs its own Slack app, set up as in [Requirements](#requirements); a bot that another program also connects to with Socket Mode would receive some of the button presses meant for this one. Then run `make install`.
- **Each workspace runs its own service**, `com.agent-approvals.listener.<folder name>`, with its own records and log in its folder. The main workspace keeps `~/.approvals` and `com.agent-approvals.listener`.
- **The command picks the workspace.** A command about a request goes to the workspace whose prefix its number carries, wherever it's run. Otherwise an agent working in one of a workspace's `folders`, or inside one, uses that workspace; everything else uses the main one. Setting `APPROVALS_HOME` to a workspace's folder overrides both.

## Use

Agents use the skill. To try it by hand:

```bash
approvals guide email                          # before writing: what the leaders have taught, then how to write an email card
approvals read card.json                       # have a fresh reader check the card without posting it
approvals submit card.json --agent "Pricing"   # posts the card, prints AP-0001 and a link
approvals submit card.json --to lead           # sends it to the workspace's named approver
approvals submit a.json b.json c.json --agent "Revenue"   # a set: three cards together, each its own decision, marked "1 of 3"
approvals submit card.json --thread 'https://example.slack.com/archives/CEXAMPLE/p1800000000000001'   # the message this card answers
approvals ask AP-0001 "Mexico at MX$899 or MX$999?"
approvals revise AP-0001 card-v2.json          # next version, in the same thread
approvals revise AP-0001 card-v2.json --answer "No. The new look picker dropped the ask; it goes back in this build."   # after his reply: the answer, then one line saying the card changed
approvals reopen AP-0001 --reason "The store confirmed the price is available"   # bring a settled card back, then revise in place
approvals ack AP-0001 "Got it: setting both prices now"   # the agent's own acknowledgement, in the thread
approvals withdraw AP-0001 "We are no longer proposing a price change"   # take down a proposal the agent no longer stands behind
approvals status AP-0001 "Brazil live; Mexico waiting for Google's review" --next   # keep the card true after the yes
approvals status AP-0001 --part-of "Prices that fit each country"                    # set what a posted card belongs to, in place
approvals status AP-0001 --yes-by "2026-12-24 12:00"   # the yes is needed before the card closes: the morning list goes by it; submit and revise take it too
approvals status AP-0001 --continues AP-0099    # link earlier context without posting a new version
approvals done AP-0001 "Set both prices; read them back from the store"
approvals inbox --agent "Pricing"              # answers that came while the agent wasn't running, or couldn't be typed in
approvals inbox --peek --session <session id>  # prints only the number waiting for this recorded session; hands nothing out
approvals fork <session id>                    # register a new fork, whose family is its first session id
approvals fork <new session id> --same-as <earlier session id>  # keep a moved or continued fork in its family
approvals fork                                # list registered ids, one session and family per line
approvals record AP-0001 --approved --words "yes do it" --where "phone call"   # everyone who sees it sees who recorded it; the owner gets the decision if another session did
approvals record AP-0001 --approved --by riley --words "yes, send it" --where "<the message's link>"   # a teammate already said yes to these words, so nobody taps
approvals repoint <old session> <new session>   # hands a fresh session the old one's open cards; a pod member needs none, its tab decides
approvals list --open
approvals doctor
approvals review --types budget,purchase,money --agent "CFO"   # this session reviews those cards; again from a new session moves it there; --off ends it
approvals note AP-0001 --file read.md          # any agent's note, in the card's thread under its name
approvals deputy --agent "Approver"            # take the appointment from this session
approvals deputy --pending                     # read missed reviews from the standing deputy's registered tab
approvals deputy --for riley --agent "Riley's deputy"   # the same for a named approver
approvals deputy --live                        # after a pause, the deputy's approve is the approver's yes again (--dry-run pauses it: calls are recorded and nothing is approved; --off ends the role; alone, says who holds it). With the record keeping the cards, only the approver switches it, from the morning summary
approvals call AP-0001 --approve --why "Inside the test's cap, like every top-up he has approved"   # the deputy's call (or --his, to leave it for him)
approvals history --agent "Pricing" --type price --days 30   # cards newest first, each with what happened on it in order; --calls: only cards the deputy called
approvals names --days 3                       # recent Part of names, card counts, senders and newest titles
approvals pictures AP-0001                     # saves the newest version's pictures into a folder and prints their paths
```

`approvals read a.json b.json` reads cards together; `--with claude` or `--with codex` chooses the reader. Set
`reader_rules` to a Markdown file, optionally followed by `#` and a heading, and `reader_knows` to what the
approver already knows. Both settings are optional, and the command needs no Slack credentials.

When the dashboard record is configured, `guide` and `read` also try to record the card type and seat, with a card ID when available. A failed recording leaves the command's output and result unchanged.

If you give your name using `--agent` on `submit`, pass the same option to `read` so both commands use the same name.

`approvals show AP-0001` puts `approved_by` near the top of the card's JSON. For an answer an agent recorded it names the agent and whose words they were. `read` gives the cold reader the recorded decisions on any cards the draft cites and prints them after its read. `submit` and `revise` check that a draft credits a deputy or teammate who gave a cited approval and does not call the approver's own yes a deputy approval. An unreadable citation prints a warning.

`approvals history` shows the version and row that received each answer. It prints the selected answer from that version when the record establishes it, alongside the stored decision. History reports when the exact control label is unavailable and quotes written answers separately.

The dashboard record supplies the card's **Owner** line for every version. A seat on a temporary team signs its replies with its role and team, for example “Technical lead, Feature lead's temporary team.” A standalone card has no owner line and uses the agent name for replies. The launcher can still supply `APPROVALS_FROM` for the agent's reply address.

If a revision times out after saving, rerun the original `approvals revise` command from the same machine, with the original draft and media. It resumes publication of that saved version using the receipts of any completed Slack posts. If a Slack upload or post itself timed out without a receipt, the command reports the uncertain step and stops. Check the existing thread. A changed draft or another authorized author can still create a subsequent version normally. To deliberately create another version with the same draft after checking the thread (including from a different machine), use `approvals revise --new-version`.

When an open card already asks the same question, revise it. A different question about the same record is its own card and needs no override. Submitting the very same card again shows the card already open instead of posting a second.

If a settled card already exists about the same record, reopen it and revise it in its original thread instead of opening a duplicate card. A card asked from a role in the pod dashboard belongs to that role: whoever is in it now reads the answers, revises the card and reopens it, with nothing to hand over. A distinct ask about the same record is its own card and needs no override.

Whatever creates a fork registers it in the workspace's folder and registers each later session id with `--same-as` when it moves or continues. A registered fork cannot collect or redirect answers belonging to an unregistered session or another fork family, even when their histories and agent names match. Within one family, the usual copy and continuation checks still apply; two unregistered sessions behave as before. Registry reads are cached for 15 seconds. `inbox --peek --session` asks the hub for a count without collecting answers; an operator's `inbox --all` still collects all waiting asker answers.

### The sender's name and picture

Put `.approvals.json` in an agent's working folder or a parent folder to give its Slack posts a name and picture:

```json
{"post_as": {"name": "Design team", "icon_url": "https://example.com/design.png"}}
```

The nearest file wins. No file, or a nearest file without `post_as`, keeps the app's usual sender. The name must be nonempty and at most 80 characters; the picture must be an HTTPS URL. A malformed sender refuses the command. `list_as` in the workspace config uses the same shape.

Each command uses the sender from its own working folder, so a reviewer's note carries the reviewer's sender. The card keeps the asker's sender for posts the service makes in the conversation it came from. File uploads and the service's delivery notes keep the app's usual name. All messages still belong to the approvals app, so their buttons reach the same listener.

### The Slack thread a card answers

Use `--thread <message link>`, or `"thread": "<message link>"` in the card JSON, to name the Slack message the card answers. `--thread` overrides the JSON on every card in a set. The link must be an HTTPS message link in the same Slack workspace, with an optional `thread_ts` query. The command finds that message's thread root.

The full card opens with a link to the conversation and, when readable and written by a person, a short quote of the message. The conversation gets a small card with its current state and a link to the full one. A plain yes-or-no card has the same answer buttons there; picks, rows and batches link to the full card. New versions, answers and status changes update the small card, and your replies on the full card are copied into the conversation once.

If the app cannot read the conversation, the full card still carries its link. The command says that the thread will not show the card and tells the agent to link it there itself.

A card is JSON. [skills/approvals/references/cards.md](skills/approvals/references/cards.md) describes every field, type and kind, with an example of each; `approvals guide <type>` prints that type's section under the names of the leaders' learnings.

The card and cold reader show what you are deciding before **Why**. The JSON fields stay the same.

Every first version needs `stands`: the whole it is a piece of, the approver's latest words and open conversation on it, and his state. A missing or malformed field asks the sender to find out where he stands; `still-shaping` refuses the card before posting. Only `yes-to-the-whole` shows a **Your yes:** line on the card. Revisions can leave `stands` out and show the first version's claim. The reader and deputy both see the sender's claim; the reader also judges whether the card should exist yet.

Every `approvals revise`, including `--answer`, needs `answers` in the new card JSON. Quote the approver's reply that asked for the change, as in `"answers": "\"Did the new look picker drop the ask?\""`, or start with `correction:` and name the fact on the card that was wrong. The field must be a non-empty string of at most 400 characters. It's saved with the version and shown to the cold reader. Only `changes` is shown on the card.

### Show a user journey

Use `journey` to show today and the proposed change, screen by screen. Give one entry or a list of up to four, one per kind of user. Each entry needs `who` (up to 200 characters) and can name its paths with `today` and `after` (up to 40 characters each). They default to “Today” and “With the change”.

- Use `steps` for an ordered path of one to eight steps. Each step has `today`, `after` or both. Either side can show a screen or `{"ends": "What happens when this path stops"}` (up to 200 characters). An `after` can also be `"same"` when `today` is a screen. On each step with another step after it, give `then` as the action that gets the user there, up to 80 characters. Use `{"today": "...", "after": "..."}` when the actions differ.
- Use `places` for one to six separate comparisons. Give each place a `name` (up to 60 characters) and a screen on both sides. Each comparison stands on its own.
- Each screen needs `image` (a local picture file), `label` (what the user sees, up to 150 characters) and `source` (real or mock, which phone and build, up to 150 characters). Mark a changed screen with `"new": true`.
- Every entry shows what happens today and at least one screen with the change. Use `ends` when the path doesn't exist today.

The journey counts as media for a card that needs it. It can sit above a `gallery` on the same card. Slack shows one map per entry, and the thread has the maps and full-size journey pictures. With `page_share_command` set, **See it big** opens the version's page. Click a screen for the full-screen viewer, or link straight to it with `#big=0` for the first entry or `#big=0:1` for its second step. Use the arrow keys, Space, B and Esc, or swipe on a phone.

### See related approval cards together

Use the same **Part of** name on cards from the same ask. The hub treats names as equal when they differ only in whitespace or case and keeps each target channel and TEST cards separate. When two or more cards have journeys published with picture references, **All 5 in Library search** opens their shared page. It shows cards waiting on the approver first, then up to 20 cards settled in the past seven days, newest first. A short list links to other cards still waiting without a published journey.

The page shows each card's state, latest status and screens, with one viewer across all cards. A link like `#big=AP-0001:0:1` opens the second screen of that card's first entry. Use **Answer on the card** to return to Slack.

`approvals names [--days N]` lists the names used in the past three days by default. When a draft or new card has no other recent card under its name, `approvals read` and `approvals submit` print the recent names for its channel and card type (real or TEST) on standard error. Use `approvals status AP-0001 --part-of "Library search"` to move an existing card.

## How it works

[docs/design.md](docs/design.md) covers the cards, the thread, how each answer is routed back to its session, and what happens when a session has closed or moved.

- **Records:** one JSON file per request in `~/.approvals/requests/`, on the hub.
- **Log:** `~/.approvals/logs/listener.log`, on each machine.
- **The lists:** the default approver's newest list and what it lists in `~/.approvals/digest.json`, and `~/.approvals/digest-<name>.json` for each named approver, on the hub.
- **The reviewer:** which session reviews which card types, in `~/.approvals/reviewer.json`, on the hub.
- **The deputies:** which session each approver's is and whether auto-approval is on, keyed by the card's target (`""` for the default approver), in `~/.approvals/deputy.json` on the hub.
- **Fork families:** each registered session and its first fork session id, in `~/.approvals/forks.json`, on the hub.
- **Restart the service:** `launchctl kickstart -k gui/$(id -u)/com.agent-approvals.listener`, or `systemctl --user restart agent-approvals` on Linux.
- Another workspace's records, log and service are the same paths in its own folder, and `com.agent-approvals.listener.<folder name>`.

## Test

- `make test` runs the unit tests.
- [docs/testing.md](docs/testing.md) describes the live end-to-end test, with real agents and Slack, and its latest results.

## Uninstall

```bash
make uninstall
```

This removes the services, the skill and the command, and keeps your records and config.

## License

[MIT](LICENSE)
