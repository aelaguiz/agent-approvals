# Cards

Two things shape a card. Its **type** says what the action is: read the section for your type below for what the approver judges and what the card must include. Its **kind** is how he'll judge it and answer it: a yes or no, a journey, a row each, a pick, a batch. The kinds are combinations of the fields below and work with any type. The examples show the shape; your facts come from your own work. The `stands` claims and quoted words in these examples are illustrative, not records of the approver's decisions.

Contents: [Fields](#fields) · [What goes on the card](#what-goes-on-the-card-and-what-goes-in-the-thread) · [Kinds](#kinds-how-he-judges-it-and-answers-it) · [creative](#creative) · [reply](#reply) · [budget](#budget) · [meta_action](#meta_action) · [purchase](#purchase) · [money](#money) · [player_message](#player_message) · [price](#price) · [experiment](#experiment) · [page](#page) · [content](#content) · [email](#email) · [account](#account) · [learning](#learning)

## Fields

| Field | What it is |
| --- | --- |
| `type` | One of the types below. It sets the card's icon, its button labels and its default deadline. |
| `meta_audit` | The five-block audit required for [Meta ad actions](#meta_action). It shows which ads change, the money at stake, the rule that decides the call, and the proof behind it. |
| `title` | The action, said plainly, as the approver would say it out loud. |
| `why` | Required. Drawn first under the title. The title says what a yes authorizes; `why` gives the judgment you gained by doing the work, as the skill's "Why is this worth doing?" says. For a test, what its result decides. Under 400 characters. |
| `facts` | `[label, value]` pairs. Each is drawn as its own block with its label above it, so keep labels short ("Cost", "Who gets it", "What it takes away") and values to a sentence or two. A value that is a list puts each item on its own line starting with "- ", and they show as bullets. |
| `approves`, `does_not_approve` | What a yes says yes to, and the nearby things this card leaves out, as information for the approver. On a card with options, `approves` is kept word for word whichever one is picked, so write it for the option they pick and not for yours. Steps that finish the approved work ride on the yes. |
| `quotes` | `{"label", "text", "link"?, "link_text"?, "note"?}`, for words shown exactly: a post being answered, a draft, an email body. |
| `table` | `{"columns": [...], "rows": [[...], ...]}`, for today beside proposed, or several items compared. No empty cells: write why a value is missing. |
| `image`, `video` | An absolute local file path to the thing being approved. Videos (`.mp4` or `.mov`) stream inline on the pod dashboard with poster and duration generated on upload, and get a play link in Slack automatically. Pictures go up at their own resolution and open full size in the lightbox and Slack's viewer: send one native full-resolution screen per file (never downscaled to fit, never several phone screens on one wide slide, and never upscaled or padded out from a small or blurry bitmap — always re-capture or re-export from source, per `SKILL.md`). A labelled crop of one element shown beside its full screen sets `"small_crop": true` on that picture; a genuine single-unit wide chart or landscape frame sets `"wide_chart": true`. Neither is for a full screen or a slide. |
| `evidence` | A list of notes, links and file paths (or one block of text), posted in the card's thread: checks run, sources, research, full lists, screenshots. A file path, alone or after a label (`"Recipe: /abs/path/recipe.json"`, or a path relative to your folder), is attached so it opens in Slack. |
| `changes` | Required on a revision: what changed on the card from the version he saw, in the approver's terms ("Japan dropped, per your reply"). It opens the new card, and after his reply it is the line under your answer, so it is how he learns what is new. An answer to his question goes in `--answer`, not here. |
| `answers` | Required on every revision, including with `--answer`. Quote the approver's reply asking for the change, or write `correction:` followed by the fact that was wrong on the card. Use a non-empty string of at most 400 characters. The version keeps it for the cold reader. It does not appear on the Slack card. |
| `deadline_hours`, `yes_label`, `no_label` | Optional overrides. Name buttons for what happens ("Release all 3", "Send as you", "Run the read"). |
| `part_of` | Required. The initiative the card belongs to, in the approver's words for it, or `null` when it stands alone. Shown under the title. Cards with the same name, word for word, share one page and a button to it; `approvals names` lists the names in use, and a card that comes out of an ask of his takes that ask's name. |
| `stands` | Required on the first version. `{"whole": "…", "his_latest": "…", "state": "…"}`. `whole` names the feature, plan, test or idea this is part of, or `"nothing larger"` (1 to 160 characters). `his_latest` quotes his latest words on the whole, with when and where, any open card, deck or thread, and who is working it through with him (1 to 600 characters). Over either length, the tool says to add `stands` to the card, as if it were missing: shorten it. `state` is `not-on-his-mind`, `new-to-him`, `yes-to-the-whole`, or `still-shaping` (used when work is blocked on his feedback on a deck, mocks, or design choices in flight — link the deck or mocks on the card and state the blocking choices plainly; never leave blocked work waiting outside an approval card). Only `yes-to-the-whole` shows **Your yes:** and his latest words on the card. The reader and deputy see the claim in all cases. A revision can omit it and show the first version's claim. Before attributing an earlier `AP-…` card to the founder ("you approved", "your card") in `stands` or facts, verify its resolved approver (`pd open AP-…` or `approvals show AP-…`'s top-level `approved_by` — never `calls[].by`, which names the deputy on every card) and name the deputy or teammate if they approved it. |
| `about` | Required. The id of the one thing in the pod dashboard the card decides (`"F-21"`, `"X-346"`), or the company's upkeep it is about (`"upkeep: filing"`, or `pay`, `tax`, `bill`, `contract`, `account`); a new card naming neither is turned back. The work points to the answer on the exact card version and part it covers. `pd search <its name>` finds it. A new version keeps it, so a revision can leave it out; a card about another thing is a new card. |
| `continues` | Optional. The prior card ID (`"AP-0099"`) when a new card continues a withdrawn, expired, or superseded card in a fresh thread, so the pod dashboard and Slack link back to the earlier conversation. Set in JSON on submit or in place via `approvals status AP-… --continues AP-…`. |
| `recipients` | Required on an `email` or `reply` card: whom it goes to, one entry each, `[{"place": "email", "handle": "alex@example.com"}]`, the handle exactly as the place writes it. When the card is done, the pod dashboard's record moves the person whose route is that handle, and asks you about one it can't find. The places, and what each handle is: `email` (the address alone, for anyone who is not an end user); `instagram`, `x`, `youtube`, `tiktok`, `facebook`, `reddit`, `slack` (their handle there, alone: on YouTube the channel's, also for a comment under its video; on Reddit `u/name`, or `r/sub` for a post there; in Slack `#channel`); `contact form` (a site that publishes no address: the form's web address); `support ticket` (a provider's own support desk: the ticket's web address or the page it is filed on); `forum` (the thread's web address); `email thread` (an end user who wrote to us by email: the thread's id), `player account` (an end user who never did, for a new email to their account's address or a text: their account's id in our app), `google play review`, `app store review` (the review's id), `testers' feedback` (whose note and when, or its link): an end user's address and phone never go on a card; `mailing` (one email to many: who, in a few words); `other` (none of these fits: where and whom, in a few words; it moves no one's route, and the record counts it so a place that keeps coming up is added to the list). A refusal says what that place's handle is. A new version keeps it, so a revision can leave it out. A card put up before November 22, 2026 has none, and nothing reads one from its words. |
| `if_no_answer` | What happens if the deadline passes with no answer ("it stops at 72 hours"). Shown with the deadline in the small line under the buttons and on the notification line; told back to you if it expires. |
| `journey` | For a change to what users see: the user's path today and the path with the change, screen by screen ([how to build one](#a-change-to-what-users-see-the-journey)). One entry for each kind of user, up to 4: `{"who": "…", "steps": [...]}`, or `"places"` in place of `steps`, with optional `"today"` and `"after"` to name the two paths. A step is `{"today": screen, "after": screen, "then": "what the user does next"}`; a screen is `{"image": "/abs/path.png", "label": "what the user sees", "source": "real or mock, which phone and build", "new": true}`. `"after": "same"` repeats today's screen, and `{"ends": "…"}` says in words where a path stops with no screen. A place is `{"name", "today": screen, "after": screen}`. The card shows each entry as a map with a See it big button; the screens also go in the card's thread, full size, in order. |
| `gallery` | Pictures or videos that aren't a journey (an ad's frames or clips, a chart, a room's art, an email as designed), each `{"image": "/abs/path.png", "video": "/abs/clip.mp4", "label": "…", "note": "…", "mark": [x, y, w, h]}`. Each entry takes `image`, `video` (`.mp4` or `.mov`), or both; a video entry needs no separate still `image`. The label says what it is: today or after, real or mock, which phone and build (under 150 characters). `mark` requires `image` and outlines what changed in the picture's pixels; mark the same place on the today picture so the two line up. On the pod dashboard, items keep their order and videos play inline; in Slack, one item shows full width and two to ten are a swipeable carousel, with Full size on pictures and Play it on videos. Pictures also go in the card's thread, full size. |
| `sections` | Titled groups of lines: `{"title": "What the reads found", "lines": [...]}`. A line is text, `[label, value]`, or `{"text": "…", "tag": "Updaters"}`. Start a line with ✅, ⚪ or ⏳ when that helps him read it. |
| `links` | Up to 5 `[label, "https://…"]` buttons that open a page, beside the answer buttons: the deck, the reads, the clips. A page behind one of these buttons is part of what the approver is answering. Publish a changed screen over the same link and an approved card shows something they never saw, so a changed one goes up at its own link and the card's next version points to it. Any card whose yes has someone build or change software, or change a host users reach — whatever the card is for (a saving, cleanup, policy switch, or roadmap step) — must link that change's software execution plan (`PL-…` from `PT-1`, saying how users avoid disruption on host restarts or file swaps) and requirements (`RQ-…`), second-read before the card goes up; cards changing no code or host, pure put-it-back repairs, or switches for already-built work (which link the build's plan) need no new plan, unless your repository's rules still ask one (a change on the way to a purchase or a sign-in, in a pod). |
| `parts` | Rows answered one by one: `{"title", "note", "quotes", "image", "video", "yes_label", "no_label", "options", "pick", "own_yes", "id"}`. Up to 10. The card numbers the rows, so titles don't need numbers. A row's `quotes` (`{"label", "text"}`, like their message and your reply) are drawn under its title, right above its buttons. A row with `video` (`.mp4` or `.mov`) plays inline beside its buttons on the pod dashboard and gets a Play video link in Slack: use it when each row is a clip judged on its own, like a batch of video ads. Each row gets its own buttons (Approve and No unless you name them), and a row with a picture gets a See it button. Approve all appears while two or more plain rows are open; `own_yes: true` keeps a row out of it (when auto-approval is on, his deputy's approval of the card still covers such a row). A revision keeps the answer of every row that is exactly as it was in the posted version (matched by `id`, else position). Copy answered rows from `approvals show`: a local file edited since the card went up can differ by a word, and that row's answer is lost. |
| `options`, `pick` | A choice: `{"name": "Build the history panel", "title": "a panel that opens from the session count", "image": "/abs/a.png", "video": "/abs/a.mp4"}`, and the name of your pick. The `name` is the option's button, so it says what a tap makes happen; the optional `title` is a line drawn right above the buttons, for what the button can't hold. A name that is only a key ("A", "Option 2") is refused. Use `options` only for genuine choices between two or more substantive paths — never a single proposal padded with a placeholder second option (see [Kinds](#kinds-how-he-judges-it-and-answers-it) below). When auto-approval is on, his deputy may approve the card by taking that pick, so name the one you would act on. On the card, top-level options with `image` or `video` (`.mp4` or `.mov`) sit side by side with inline playback on the dashboard and a Play it button in Slack, each with its own button — each option's `image` carries one full-resolution hero screen (never a multi-phone composite strip; put the option's other screens in `gallery`, each labelled with the option's name, or in a linked full-resolution deck); nested `parts[].options` stay buttons only (put any picture or video on the row). `no_label` adds a decline ("Neither"). |
| `items`, `pick_label` | A batch: each item its name or `[name, what differs]`. On an `email` card, `recipients` lists one for each item, in the same order, unless the card has a `table` whose `To` column gives each item's address. A yes covers all of them; Pick which opens a checklist whose button (`pick_label`, like `"Send {n}"`) sends the ticked ones. |
| `change_label` | Adds a button ("Change", "Change this fix") that opens a box for what should change; on a set, one on every row. His words reach you as feedback and go in the thread. |
| `from` | Who it goes out as ("your X account @handle"), shown first. |
| quote `edit: true`, `hint` | The words that go out. Adds Edit the words, which opens them in a box (`hint` under it); what he sends from there is his yes, with his words. One per card, under 3,000 characters. |
| quote `button` | Puts the quote behind a button with that label instead of on the card: only for words he might want but won't decide on, like the whole thread behind the line you quote. Never what a yes sends or decides, and refused on a card with rows. |
| `offer` | After a yes, asks whether to stop asking for this kind: say exactly what would stop ("first emails to creators with a free year of Pro"). His answer comes back to you. Never on money: he wants to approve each spend. |

One card is answered one way: plain yes or no, `options`, `parts` or `items`. Slack holds 50 blocks a message, so a card with too much on it is refused with a count; move detail to `evidence`, or send a set.

## One card or a set

A card is one decision he makes from what's on it, with the buttons right under what he just read. So for each thing you'd ask, the question is whether what decides it fits right above its buttons. A line or two (a store, a small change shown in its picture, a read with its cost) is a row. A reading of its own (the reply to one person, a design he judges whole, a plan, a spend whose case takes more than a few lines) is a card of its own. Proof that you did the work never settles it either way: it goes in `evidence`, in the thread. Things that belong together arrive together, as rows on one card or as a set of cards; things that don't belong together never share a card, whatever minute they're ready. Two emails to one person outside have their own answer: [Emails and replies](particular-cards.md#emails-and-replies).

Where it went each way, all from cards in November 2026:

- **A set, not rows.** Four people waiting on answers about charges, each with their message and the reply you'd send as him. On one card with a row each, the replies didn't fit in the rows, so they sat behind four Read buttons at the bottom and each row pointed to "Reply 1 below", forcing him to bounce between rows and drawers to match each draft to its buttons. As four cards sent together, each holds their words, your reply and its own Send and No, and each is answered in one look.
- **Together, not one by one.** Four small changes toward one goal came as four cards over 34 minutes. He answered them in nine as the single batch they were (two approved, one declined, one sent back for better words); related asks belong together rather than trickling in individually. Each was judged from its screen today and with the change, and a line, so they're rows on one card; had each needed its own reading, a set.
- **Rows.** A release's server, Google Play and iPhone. Each is a line, and he answers them differently because the stores leave him different time to catch a problem.
- **Rows, once the proof moved out.** Two reads that decide one plan. As rows of 300 words each (the method, the counts behind the counts, what each fallback costs) they were a wall; as two or three lines each (what it finds, what it changes, what it costs), with the method in `evidence`, he answers each where he reads it.
- **One yes, not four rows.** Four small checks toward one purpose at a few dollars each (even rising to around $15) do not merit four separate approve taps when they serve the same call. Combine them into one row, "Run all four", listing them inside it.
- **One card, not a set.** Ten emails from one template, only the names and links differing: one reading, so one card with `items` and the email on the card. Ten emails each written for its person are ten readings, so a set.
- **Not on this card at all.** A card asking to ship a release also carried another team's two decisions and six sections of what was in it, each line tagged with card numbers, blurring what was already built and ready to ship with what was still asking to be built. A ship card asks only to ship and says up front that everything on it is built and tested; what users get is a plain list, and another team's decision comes on that team's own card.
- **Two cards, not a set.** A price change and an ad, ready in the same minute. A set tells him these go together; unrelated cards just post one after the other, each from the agent whose work it is, so its answer comes back to that agent.

A set is one piece of work he'd decide in one sitting, so its cards share `part_of` and go out in one `approvals submit a.json b.json`. It isn't a day's queue: a set so long he'd lose which card he's on is two pieces of work.

## What goes on the card, and what goes in the thread

The card carries what decides the answer; the thread carries what proves you did the work. Here is one fact line from a card that asked to run a still ad as a short video, before and after.

Before, on the card (one of nine fact lines, 530 words in all):

```json
["What the ad platform says", "The platform does this itself. Its image animation tool turns one still into a short video: last year it said nearly 2 million advertisers were using it and a related video tool, and this spring that use was growing fast and the tool now runs in every placement. Its only performance number is for the related tool, which makes a video from several pictures: over 3% higher conversion rates in its own tests."]
```

After, on the card:

```json
["Why a video", "the platform barely shows our stills: 4 impressions in 5 hours, against 9 to 110 an hour for the videos beside it"],
["Research", "the platform's own tool turns stills into videos for about 2 million advertisers; details in the thread"]
```

And the paragraph moves to `evidence`, with the link to its source. The approver still sees why, and can open the research when they want it.

Here is a whole-card repair from `AP-5603` (shallow heads-up flop grading):

- **Not like that (645 words — 8 narrative essay paragraphs under *Today*, *With this plan*, *When the player sees it*, *Ask Max*, *Getting more onto the live line*, *What it costs*, *Left out*, *Checked*):** buries 18 numbers inside dense prose walls where the approver cannot scan cost, timing, or scope on a phone.
- **Like this (roughly half the words — a concrete title, a `why` that carries the finding and the reason to hesitate, structured `facts` bullets + native card `table`, every number & caveat intact):**
  - `title`: `"Switch shallow heads-up flops (SPR < 10) to exact seated-bot grading ($2,127/wk)"`
  - `why` (the title already says what changes): `"Today Max marks 35 of 205 sampled shallow heads-up flops a mistake (about 7,300 marks a week), and 33 of those 35 are good plays against the bot actually in the seat, so players are told they erred when they didn't. I'd grade against that bot for $2,127 a week. Until the AI speed-up lands, 46% of those grades would arrive after the hand."` (Keep any record ID strictly as a clickable link in `links`/`evidence`, never bare in prose.)
  - `facts`: short labeled entries (`Single grade everywhere`, `Cost & serving`, `Out of scope`, `Checked`) using `- ` bullets, plus a native card `table` for timing (`54%` live → `~67%` after 1.5–2.5x speed-up; `66%` by next deal; `34%` later hand/finish; Ask Max `37%` instant · `~50%` ≤10s · `86%` ≤60s at the busiest hour) — never raw Markdown pipe tables inside `facts`.

## Kinds: how he judges it and answers it

Before the fields, shape the card around how he will judge it. Picture the approver deciding: what does he have to see, and what does he have to be able to say back? Most replies pushing back on a card come from its shape, not its content: hiding before-and-after screens, forcing one-by-one taps on a uniform batch, sending plain text where users will see a designed render, or bundling separate store releases into a single yes. So:

- **If he judges it by looking or listening, put it on the card the way people will meet it.** When a `feature`, `experiment`, or `player_message` card carries visual attachments for a new or changed visual surface, link your repository's design run (such as `PROC-152`) or confirm it is a text-only/parameter edit inside an already-approved locked template — non-UI and locked-template text tweaks need no designer. User-facing copy (pushes, emails, banners, modals, or in-app screens) goes inside its real phone, email, modal, or in-app screen preview (subject, sender, CTA, length at phone width) with a 1-line `Audience · Trigger · Sender` header above the preview — where your repository has a copy procedure (such as `PROC-232` / `PROC-31`), open it before drafting user-facing copy (internal/non-player cards skip user-voice checks). An email is its designed render at phone width, a push its exact words, a still ad its image at full resolution, and a video ad, clip or motion demo the playable video itself (`video`, `parts[].video`, `options[].video` or `gallery[].video`), never static frames with a link to go watch somewhere else. When a batch of remade video ads went up as eight still frames and an external link, the approver had to stop and ask for all of them to be shared separately so he could watch them. The other edge: a file larger than the upload limit or a standalone multi-section visual report stays a link. A change to what users see is met as a path: where the user was, what they tapped, what came up. So it goes on the card as its journey (`journey`), today's path and the changed one, never as a strip of separate screens ([A change to what users see](#a-change-to-what-users-see-the-journey)). Text describing a screen makes him ask for the screen, and screens with nothing joining them make him ask for the journey. Each picture also has to be readable when he opens it full size and zooms in, because the card shows it as a thumbnail and the picture itself is all he has: upload one native-resolution capture or 2x–3x Retina export tightly cropped to the UI surface with zero dead slide margins (see `SKILL.md` for the exact resolution floors) — never downscaled to fit, never crammed with multiple phone screens on one wide slide (where each screen shrinks to an unreadable sliver, as happened on an option slide packing three phones into one wide frame and on deck slides holding six phone screens at 1,100 pixels), and never upscaled or padded out with blank margins from a small or blurry image to clear a size check (always re-capture at native 2x–3x DPR or re-export from the vector/design source). The other edge: genuinely wide single-unit visuals (a landscape ad/video frame, a chart, or one comparison table exported natively so every label reads cleanly at 100%) stay whole without artificial cropping, and crisp labeled small widget/icon crops shown beside a full-screen frame stay at clean native/vector export without upscaling.
- **If he'll want to answer the pieces differently, give each piece its own answer:** a row (`parts`) when a line or two decides it, its own card in a set when it needs its own reading ([One card or a set](#one-card-or-a-set)). A row's own words (their message, your reply) go in its `quotes`, drawn above its buttons. A piece that takes something away from people or speaks in his name never rides on Approve all (`own_yes`).
- **If the call is between things, each button is one of them, said as what a tap makes happen.** Approve and No don't fit a choice between two things, and they misfire when your pick isn't the yes: a green Approve beside a red No reads as "the work dies if you follow me". Use `options` with your `pick`, on the card or on a row, and name each for what happens ("Stop at 72 h, resume if the read says so" and "Keep training"; "Only first-time users keep the credit back"). Everywhere else on the card, call each choice by that name too. A key (A, B, C, 1, 2) is a label of yours that he has to look up and carry while he reads: when a card's buttons read Pick A, Pick B, and Pick C under facts headed "Why C" and "What C takes", the approver had to decode which letter mapped to which option instead of tapping a button that plainly stated what would happen. When a choice takes more than a button holds, give it a `title`, drawn right above the buttons, and keep the button the act. The other edge is a button carrying the case: why it's your pick goes in the facts. And never use `options` on a single-proposal card by inventing a meta placeholder second option ("Hold or adjust plan first", "Request changes", "Pause/revise", "Decline") — omit `options` and `pick` so the card renders plain Approve / No (using `change_label` if you want a feedback button), because the approver already has Decline and reply.
- **If it's many of the same thing, ask once.** Ten emails to ten creators are one card with `items`: a yes sends all, and Pick which lets him hold some back.
- **If it goes out in his name, let him change the words himself.** Mark the outgoing words `edit: true`, so Edit the words opens them in a box; what he sends from there is his yes with his words.
- **If waiting costs something, say what happens with no answer and when** (`if_no_answer`). It goes on the card and on the lock-screen line, which is all he sees on his phone.

These combine: a release has what users get and a row per store; a call on spend has the reads behind it and a row per decision. The kinds below show each.

Each example is made up, modelled on a real card that failed in its old shape.

### A change to what users see: the journey

He judges a change to the product by following one user through it with his eyes: where they are, what they tap, what comes up, and what came up there before. Separate screens leave him to build that path in his head, and he can't: only you know which screen leads to which. In a single five-day stretch in November 2026, ten cards stalled because they omitted the before-and-after path, leaving the approver unable to tell what changed or understand the proposal without asking for a follow-up deck. Most of those cards had the right screens on them. What they lacked was the path. So a card that changes what a user sees carries the path, as `journey`, and he never has to ask for it.

What he gets: on the card, a map of each journey, today's path above the changed one, an arrow between screens naming the tap. Slack shows a picture no bigger than 600 by 400 pixels, so the map shows only the journey's shape: how many steps, and where the change is. Under it, See it big opens a page where every screen shows at the full height of his window, today beside the change, and the arrow keys step along the path. The card's thread gets each screen once, full size, in order.

What makes a journey whole is your repository's rule (such as its user-journey procedure). Build that journey, then put it in the card's fields:

- **`who`, an entry for each kind of user,** named as he would picture them ("a trial user who cancelled in the store and opens the app again before the trial ends"), so each path reads straight through: the person who receives the invite, the one who says no, the one who skips where the first one watches.
- **`steps` from the screen where the user really is.** Home, a push, the store's page and the store's own purchase dialog are steps like any other.
- **`then` on every step:** "Taps Change my plan", "Opens the app again", "Watches to the end".
- **Today's path drawn too, screen by screen,** for the same user. `"after": "same"` is a screen the change leaves alone: he sees today's screen again in the changed row, marked "As today", so the row still reads as a path and the screens without that mark are the change. `ends` is for a path that stops where there is nothing to show ("No push arrives, and the user never learns the daily update is ready"): he reads that sentence in the row, in place of a screen.
- **`source` on every screen:** real or mock, which phone, which build. He takes a screen for the shipped product unless it says otherwise. Its `label` is only what the user sees there; the path's name already says today or after.
- **Each screen is its own picture file.** The card draws the path and opens every screen at the full height of his window, which it can only do with the screens themselves. A board you already made, today's screens set above the after, is one picture he can't step through: hand over the screens it was built from.
- **`new: true` frames a new or changed screen from outside the picture.**

The journey is as long as the change, and that settles its shape.

**A new step or a new flow** is the whole path it sits in, from the screen where the user really is:

```json
{"type": "player_message", "title": "Offer the monthly plan to trial users who cancelled the yearly one",
 "why": "Trial users who cancel name the price. This offers the month to those who already cancelled the year, so it can't pull yearly payers down.",
 "part_of": "More trials end in a payment",
 "stands": {"whole": "Offer the month to cancelled yearly trial users", "his_latest": "\"Yes to that journey; offer the month to people who already cancelled.\" Monday in the design deck with Product; discussion closed.", "state": "yes-to-the-whole"},
 "journey": [{
   "who": "A trial user who cancelled the yearly plan in Google Play and opens the app again before the trial ends",
   "after": "With the message",
   "steps": [
     {"today": {"image": "/abs/play-cancelled.png", "label": "Cancels the trial in Google Play", "source": "Real · Google Play, a Pixel 9"},
      "after": "same", "then": "Opens the app again"},
     {"today": {"image": "/abs/home-today.png", "label": "Home, as usual. Nothing offers the month, and Pro ends with the trial", "source": "Real · Android 2.1.76, the same account"},
      "after": {"image": "/abs/message.png", "label": "\"Not ready for a year?\" shows once, over Home", "source": "Mock · the designer's", "new": true},
      "then": "Taps Change my plan"},
     {"after": {"image": "/abs/manage.png", "label": "Manage subscription: the year, with renewal off", "source": "Real · Android 2.1.76"},
      "then": "Taps Change plan"},
     {"after": {"image": "/abs/change-plan.png", "label": "Change plan: Monthly is already picked", "source": "Real · Android 2.1.76"},
      "then": "Taps Switch to monthly plan"},
     {"after": {"image": "/abs/play-dialog.png", "label": "Google Play's purchase dialog: the first charge comes when the trial ends", "source": "Real · a test account"},
      "then": "Taps Subscribe"},
     {"after": {"image": "/abs/manage-after.png", "label": "Manage subscription now reads Pro Monthly", "source": "Real · Android 2.1.76"}}]}],
 "quotes": [{"label": "The message", "text": "Not ready for a year?\nKeep Pro by the month instead and cancel any time."}],
 "facts": [["Who sees it", "trial users who cancelled and come back before the charge, once; about 36 a week in the US"]],
 "yes_label": "Put it live", "change_label": "Change",
 "approves": "this message, as shown, to trial users who cancelled.", "does_not_approve": "any price or plan change."}
```

The first version of that card showed the message and the three screens after it as four separate pictures, with no arrows and nothing of today, forcing the approver to stop and ask for the proposed user journey before deciding.

**One changed screen** is that screen in its place: the screen before it, the screen itself today and with the change, and the screen it leads to when that matters. Three users through twelve screens would bury the one thing that changed.

**The same change in several places** (a layout fix on three screens, new words wherever a button appears) has no order to walk, so it uses `places`: each place named, today beside the change.

```json
"journey": [{
  "who": "A user on a phone 320 points wide",
  "after": "With the fix",
  "places": [
    {"name": "The action row at the bottom",
     "today": {"image": "/abs/actions-today.png", "label": "Two action buttons show; the third is cut off", "source": "Real · 2.1.76, a Pixel set to 320 × 658"},
     "after": {"image": "/abs/actions-fix.png", "label": "All three action buttons show", "source": "Real · test build 21833", "new": true}},
    {"name": "The Leaderboard, before a user qualifies",
     "today": {"image": "/abs/board-today.png", "label": "The XP bar sits under the tab bar", "source": "Real · 2.1.76"},
     "after": {"image": "/abs/board-fix.png", "label": "The bar and \"8 / 30 XP\" show", "source": "Real · test build 21833", "new": true}}]}]
```

**Where it turns.** Some things he judges by looking have no path to walk: an ad, a post, a chart, a room's art, an email as designed. Those stay a `gallery`, an `image` or a `video`, and drawing a path for one invents it. A change no screen shows (a price in a table, a server setting) has none either, and neither does one he judges from its words: a release of a dozen wording fixes inside help guides is the list of what changed, and a push is its exact words. And the journey is no place for proof: the ten other phones you checked go in `evidence`.

Before it goes, walk it as him. Follow each user from the first screen to the last reading only the screens and the taps, and ask of each screen what the user did to get there, whether the screen before shows it, and whether everything on it follows from the screens before.

### A set of related changes, each with its own answer

Several changes toward one initiative, ready around the same time, each decided from its screen today and with the change, and a line. One card, a row each, so he can approve two, decline one and send one back in the same minute. The screens are one `journey` of `places`, each named as its row is.

```json
{"type": "content", "title": "Payers keep using what they paid for: 4 changes",
 "why": "Payers who use Pro in their first two weeks keep paying, and each of these is a place they stall or are told something untrue.",
 "part_of": "Payers keep using what they paid for (your ask, 7:21 am)",
 "stands": {"whole": "Four changes that keep payers using Pro", "his_latest": "\"Put the four changes together on one card for me.\" Monday in chat with Product; no other open discussion.", "state": "not-on-his-mind"},
 "facts": [["Done looks like", "payers active in more of their first two weeks, read against the 30% held back"]],
 "links": [["Open the deck", "https://docs.google.com/presentation/d/…"]], "change_label": "Change",
 "parts": [
   {"title": "Right after paying, take payers to what they came for", "note": "Everyone who starts Pro"},
   {"title": "Practice mode stops calling itself a beta", "note": "Everyone who opens Practice"},
   {"title": "The paywall stops promising \"no ads\"", "note": "Every paywall, and 14 App Store subscription descriptions"},
   {"title": "Credits stops selling Pro to people who have it", "note": "Pro users who open Credits"}],
 "journey": [{"who": "A user who has just started Pro", "places": [
   {"name": "Right after paying", "today": {"image": "/abs/after-paying-today.png", "label": "Lands on Home", "source": "Real · iPhone, 2.1.65"},
    "after": {"image": "/abs/after-paying-after.png", "label": "Lands on the feature they tapped Pro for", "source": "Mock", "new": true}},
   {"name": "Practice mode", "today": {"image": "/abs/beta-today.png", "label": "The header says Beta", "source": "Real · iPhone, 2.1.65"},
    "after": {"image": "/abs/beta-after.png", "label": "No Beta in the header", "source": "Mock", "new": true}}]}],
 "approves": "each row you approve, as shown.", "does_not_approve": "rows you decline or change, or anything else in this work."}
```

When he asks for a change on row 3, post the next version with row 3 changed and the rows he has approved left off, with one line saying those stand (and `changes` saying what is new). An approved row shown again, even one labelled as approved, reads as one more thing to answer. Rows he hasn't answered stay on. A row you keep holds its answer only if nothing in it changed, its label included, and rows with no `id` are matched by position, so give each row one from the first version.

### Cards that go together, each needing its own reading

Four replies to four people, each with their words and yours. One file per card, sent in one command so they arrive together, marked "1 of 4" to "4 of 4". Each card stands on its own: he may answer the third first.

```json
{"type": "email", "title": "Reply to a yearly charge after a cancelled trial",
 "why": "This person cancelled their trial the day before they were charged the yearly fee, and has waited 14 days for an answer.",
 "part_of": "Answer people waiting on us about a charge",
 "stands": {"whole": "Answer people waiting on us about a charge", "his_latest": "No words on this reply; checked today with Support, no open card, deck or thread on it.", "state": "not-on-his-mind"},
 "from": "your company address, in their thread",
 "recipients": [{"place": "email thread", "handle": "19a8c4f2e07b3d61"}],
 "quotes": [{"label": "Their words", "text": "I cancelled my trial yesterday and was still charged for the year."},
            {"label": "Your reply", "text": "Hi,\n\nSorry this sat so long. …\n\nSam", "edit": true}],
 "facts": [["What they've had from us", "Nothing since they wrote, 14 days ago."], ["Why trial users get charged before they can cancel", "the store takes the first payment about 8 hours before a trial ends, and our reminder gives only the date; fixing the reminder is its own card"]],
 "yes_label": "Send", "change_label": "Change",
 "approves": "sending this reply once.", "does_not_approve": "a refund from us: the store handles these."}
```

```
approvals submit reply-1.json reply-2.json reply-3.json reply-4.json
```

### A call on spend, with the reads behind it

Money where the call turns on reads. Lead with what the reads found, put the clock on it, and give each decision its own row named for what happens.

```json
{"type": "budget", "title": "Keep training the run past 72 hours, for a model with fewer gaps?",
 "why": "The read decides whether more training is worth about $200 a day: it measures how many of the model's uncovered cases more days would close.",
 "part_of": "Model v3, trained in a week",
 "stands": {"whole": "Model v3, trained in a week", "his_latest": "\"Yes, train the v3 model.\" Monday in chat with Research; no open design discussion.", "state": "yes-to-the-whole"},
 "if_no_answer": "it stops at 72 hours.",
 "sections": [{"title": "What the reads found", "lines": [
   ["✅ Quality", "about as fast as plain training (0.96 to 1.27 times)"],
   ["✅ Coverage gaps", "cut sessions with a gap by 23% and 41%, against plain training at equal hours"],
   "⏳ Do borderline cases lose accuracy? The read below answers it by about 7 am"]}],
 "facts": [["The run has cost", "about $500 at list price"]],
 "parts": [
   {"title": "The borderline-cases read · $80 to $90", "yes_label": "Run the read", "no_label": "Don't"},
   {"title": "The run past 72 hours · about $200 a day", "note": "Training on until the read: about $100 per 12 hours. Stopping and resuming: about 45 minutes.",
    "options": [{"name": "Stop at 72 h, resume if the read says so"}, {"name": "Keep training"}], "pick": "Stop at 72 h, resume if the read says so"}],
 "approves": "the read, and what you choose for the run.", "does_not_approve": "any other run or more money."}
```

### A batch of the same thing

Many asks of one kind. One card; a yes covers all, and he can hold some back. When they're emails, put the real address they go out from in `From`, and list `recipients` in the same order as `items`, one for each. The pod dashboard checks each email against both before it goes, so item 1 can only go to recipient 1. If the card has a `table` with a `To` column, it goes by that column instead.

```json
{"type": "email", "title": "Send 10 emails as you, each with a free year of Pro",
 "why": "Creators who showcase our product on camera bring their audiences, and a free year is the cheapest way to get them using it.",
 "part_of": "Creators showcase our product",
 "stands": {"whole": "Free-year offers to creators", "his_latest": "\"Yes to offering creators a free year.\" Monday in chat with Partnerships; no open discussion about the plan.", "state": "yes-to-the-whole"},
 "facts": [["What they've had from us", "Alex and Jordan had one email each in November and liked the idea. The other eight have had nothing"], ["From", "you@company.example. The same email to each, with their name and their own link, every link tested on iPhone and Android"]],
 "items": [["Alex Rivera", "Instagram Reels · follow-up"], ["Jordan Chen", "YouTube vlog"], "The Makers Podcast (Taylor)", "…"],
 "recipients": [{"place": "email", "handle": "alex@example.com"}, {"place": "email", "handle": "jordan@example.com"}, "…"],
 "quotes": [{"label": "The email", "text": "Hi {name}, …"}],
 "yes_label": "Send all 10", "pick_label": "Send {n}",
 "offer": "You've said yes to all 48 creator messages you've answered this month. Stop asking for first emails to creators with a free year of Pro?",
 "approves": "sending these emails once each.", "does_not_approve": "follow-ups or other creators."}
```

### Something going public

An ad, a Short, a Reel, a post. He judges the whole thing as people will see it, and what it costs to find out whether it works.

```json
{"type": "creative", "title": "Run a new ad: \"You're not unlucky. You were never taught why.\"",
 "why": "We need a second ad that brings paying iPhone users, and this one competes with the newscast ad for that slot.",
 "part_of": "A second ad that brings paying iOS users",
 "stands": {"whole": "The iOS creative test", "his_latest": "No words on this ad; checked today with Growth, no open design conversation.", "state": "not-on-his-mind"},
 "video": "/abs/ad.mp4", "image": "/abs/ad-first-frame.png",
 "facts": [["To read it", "about $10. It's a finalist at 0.5 or more installs per dollar"],
           ["🟠 Still open", "nobody has listened to it yet"], ["Competing with", "the newscast, for the second finalist place"]],
 "approves": "running this ad in the iOS test at its $10 read.", "does_not_approve": "more money or other placements."}
```

### Words to users, as they'll see them

A push, an email, an in-app message: the words as they land, the designed render at phone width, who gets it and when.

```json
{"type": "player_message", "title": "Tell people on a year of Pro when their iPhone trial's charge fails",
 "why": "People whose charge fails lose Pro without knowing why, and telling them keeps the ones who meant to pay.",
 "part_of": "Payers keep using what they paid for",
 "stands": {"whole": "Messages for failed trial charges", "his_latest": "\"Yes, tell users when their trial charge fails, by email and push.\" Monday in chat with Revenue; discussion closed.", "state": "yes-to-the-whole"},
 "quotes": [{"label": "The push, on their lock screen", "text": "Your trial's charge didn't go through\nYour year of Pro is still on. …"}],
 "gallery": [{"image": "/abs/email-iphone-width.png", "label": "The email, as designed · real render at iPhone width"}],
 "facts": [["Who gets it", "anyone on a year of Pro whose iPhone trial charge failed in the last 60 days"],
           ["When", "the email an hour after the failure; the push after it, 9 am to 9 pm their time"], ["Where a tap goes", "the subscription screen"]],
 "approves": "this push and email, in every language.", "does_not_approve": "other messages to payers."}
```

### A release

It asks only to ship, and says so: everything on it is built and tested. What users get is a plain list by when they get it, with no card numbers; each store is its own yes; anything else that needs a decision comes on its own card from whoever owns it.

```json
{"type": "content", "title": "Ship 2.1.65: your action shows the moment you tap",
 "why": "It puts today's feedback and fixes in users' hands. Everything on this card is built, merged and tested: a yes ships it, and nothing here asks to build anything.",
 "part_of": null,
 "stands": {"whole": "nothing larger", "his_latest": "No words or open discussion on this release; checked today with Engineering.", "state": "not-on-his-mind"},
 "sections": [
   {"title": "What users get", "lines": [
     ["Everyone, when the server deploys", "the evening reminder push stops reaching users who already finished"],
     ["Everyone who updates", "their action shows the moment they tap"],
     ["In the build, off until its test starts", "the new summary card"]]}],
 "facts": [["QA", "ship it"], ["⚠️ Known and going out", "after sign-in, Home can offer the wrong next step for half a second (#9818)"],
           ["🛑 Can't be undone", "an hourly sweep deletes finished session records older than a day"]],
 "parts": [{"title": "Server", "own_yes": true},
           {"title": "iPhone, to App Review", "own_yes": true, "note": "Manual release: when Apple approves, this row asks again."},
           {"title": "Google Play, 100%, live in minutes", "own_yes": true, "note": "QA tried Play's own build against production"}],
 "approves": "each store you approve, as listed.", "does_not_approve": "anything not in the list."}
```

### A message sent as him

The chat as it will look, sent as him, with the words his to edit.

```json
{"type": "email", "title": "Send this X message as you to Alex Rivera",
 "why": "They said they'd try it, and their free-year link no longer needs an email, so this gets them in today.",
 "part_of": "Creators showcase our product",
 "stands": {"whole": "Creators showcase our product", "his_latest": "No words or open discussion on this follow-up; checked today with Partnerships.", "state": "not-on-his-mind"},
 "from": "your X account",
 "recipients": [{"place": "x", "handle": "@alexrivera"}],
 "quotes": [{"label": "Alex Rivera", "note": "Nov 3, 11:29 AM", "text": "Appreciate you setting that up, I'll take a look and see how it works."},
            {"label": "Your reply", "text": "Good news, no email needed anymore. …\n[their own free-year link]\nNo strings on it.", "edit": true, "hint": "Their link goes where the brackets are."}],
 "facts": [["What they've had from us", "Two messages since October. They answered the last one on November 3."], ["✅ Their link tested", "App Store on iPhone, Google Play on Android"]], "yes_label": "Send as you",
 "approves": "sending this reply once.", "does_not_approve": "follow-ups."}
```

When they reply, `approvals status AP-0013 --their-answer "<their reply>"` puts it on the card.

### A choice between options

Two or three designs, clips or wordings. Each option as a picture or video with a button saying what a tap builds, your pick marked, and why in a line.

```json
{"type": "content", "title": "Pick how users see the session they just finished",
 "why": "How the last session opens decides whether users review it right afterward, which is where the feedback sticks.",
 "part_of": "Post-session review feels smooth",
 "stands": {"whole": "How the last session opens", "his_latest": "\"Put both options on one card so I can pick.\" Monday in chat with Design; that chat has no unanswered question.", "state": "not-on-his-mind"},
 "options": [{"name": "Build the history panel", "title": "a panel that opens from the session count", "video": "/abs/panel.mp4"},
             {"name": "Build the rail of past sessions", "title": "a rail of past sessions beside the view", "video": "/abs/rail.mp4"}],
 "pick": "Build the history panel", "no_label": "Neither",
 "facts": [["Why the panel", "it answers a tap users already make, and keeps every session; the rail's strength is each result at a glance"]],
 "links": [["The plan (PL-…)", "https://…"], ["What it must do (RQ-…)", "https://…"]],
 "approves": "building the option you pick.", "does_not_approve": "the other options, or releasing it."}
```

If he picks A "but I'll play it myself before it merges", that condition is `approvals status AP-0013 --on-you "you play it yourself before it merges"`.

### A test to build and read

Only where your repository's rules send a build decision to a card that links its deck, plan, and requirements list. What users see in each half, what decides it, what stops it, and what it holds up.

```json
{"type": "experiment", "title": "Build and test two screens on the onboarding paywall",
 "why": "The test decides which paywall new users see: if the test half brings more payers by day 8, it goes to everyone; if not, today's stays.",
 "part_of": "More new users pay when they first see Pro",
 "stands": {"whole": "Test two onboarding paywall screens", "his_latest": "No earlier words, cards, decks or threads on this test; checked today with Revenue.", "state": "new-to-him"},
 "journey": [{"who": "A new user who has just answered onboarding's last question", "after": "The test half",
   "steps": [
     {"today": {"image": "/abs/last-question.png", "label": "Onboarding's last question", "source": "Real · iPhone, 2.1.65"}, "after": "same", "then": "Taps Continue"},
     {"today": {"image": "/abs/paywall-today.png", "label": "Today's paywall: one screen", "source": "Real · iPhone, 2.1.65"},
      "after": {"image": "/abs/paywall-test-1.png", "label": "What Pro gives, with Continue", "source": "Mock", "new": true}, "then": "Taps Continue"},
     {"after": {"image": "/abs/paywall-test-2.png", "label": "The plans and the price", "source": "Mock", "new": true}}]}],
 "facts": [["Who", "half of new users"], ["Decides it", "payers by day 8: about 17 to 35 days, early reads at about 3 and 10"],
           ["Stops it", "about 1.1 fewer trials per 100 users shown, visible in about 9 days"], ["Holds", "this screen until about mid-December"],
           ["Replaces", "the design you sent back at 7:23 pm"]],
 "links": [["Open the deck", "https://…"], ["The plan (PL-…)", "https://…"], ["What it must do (RQ-…)", "https://…"]], "yes_label": "Build and test", "change_label": "Change",
 "approves": "building and running this test, and acting on its read within the deck's bar.", "does_not_approve": "ad spend or any other paywall."}
```

Every read then lands on the same card: `approvals status AP-0013 "Early read, day 3: no harm to trials"`.

## creative

An ad, video, image or social post going out. The approver judges it by looking: does it look and sound like us, and is it where it should be?

- **Must include:** `image` or `video` (the creative itself), and facts for where it runs and what money it uses.
- **Good facts:** the placement, the audience or country, and the budget it sits inside. Say whether it's new money. Say what was checked (for example, the text in the video is legible and the app screens are real).

```json
{"type": "creative", "title": "Run this video ad in the spring creative test",
 "why": "The spring test decides which ads we put money behind, and this one tries a promise we haven't run: learning in five minutes a day.",
 "part_of": "Ads that bring paying users",
 "stands": {"whole": "Spring creative test", "his_latest": "\"Yes to the spring creative test at $50 a day.\" Monday in chat with Growth; no open conversation on the test.", "state": "yes-to-the-whole"},
 "video": "/abs/path/ad-v3.mp4", "image": "/abs/path/ad-v3-thumb.png",
 "facts": [["Ad", "\"Learn faster in five minutes a day\" · 21 seconds · 9:16"],
           ["Runs on", "Instagram Reels and Stories · US only"],
           ["Money", "inside the test's $50 a day. No new money."],
           ["Checked", "captions legible on a phone · app screens recorded from the live app"]],
 "approves": "this ad, in the current test.", "does_not_approve": "more money, other countries, or later cuts."}
```

## reply

Words going out publicly as the approver or the brand: a forum or Reddit reply, a review reply, a comment. The approver judges the reply against what it answers: is it right, does it sound like them, and is mentioning the product appropriate?

- **Must include:** two `quotes`. First, what we're answering, with its link. Second, our exact reply. And `recipients`: whose post, comment or review it answers, as the place writes it. The places: `email` (the address alone, for anyone who is not an end user); `instagram`, `x`, `youtube`, `tiktok`, `facebook`, `reddit`, `slack` (their handle there, alone); `contact form` (a site with no address: the form's web address); `support ticket` (a provider's own support desk: the ticket's or its page's web address); `forum` (the thread's web address); for an end user, never their address or phone: `email thread` (one who wrote to us by email: the thread's id), `player account` (one who didn't: their account's id in our app), `google play review`, `app store review` (the review's id), `testers' feedback` (whose note and when); `mailing` (one email to many: who, in a few words); `other` (none fits: where and whom, in a few words).
- **Good facts:** what's already been said in the thread, what was checked, and why this one needs a yes and isn't covered by a standing rule.

```json
{"type": "reply", "title": "Post this reply on r/smallbusiness as our founder account",
 "why": "Founders asking how to reduce churn are who we're for, and a useful answer from the founder brings them to us.",
 "part_of": "People who ask how to improve find us",
 "stands": {"whole": "nothing larger", "his_latest": "No words or open discussion on this reply; checked today with Community.", "state": "not-on-his-mind"},
 "recipients": [{"place": "reddit", "handle": "u/busyfounder"}],
 "quotes": [{"label": "They asked", "text": "I can't afford a consultant. What should I focus on to stop losing subscribers?", "link": "https://www.reddit.com/r/smallbusiness/comments/abc123/", "link_text": "How to stop losing subscribers", "note": "3 hours ago · 9 comments"},
            {"label": "We'd reply", "text": "Pick one drop-off step in your funnel and fix only that for a week..."}],
 "facts": [["Already said", "two people recommended general guides; nobody suggested fixing one funnel step at a time"],
           ["Mentions the product", "yes, in the last sentence"],
           ["Checked", "the advice against two published case studies"]],
 "approves": "this exact text in this thread.", "does_not_approve": "a reworded version or other threads."}
```

## budget

Spend on ads or tests. The approver judges how much, for how long, what it buys or teaches, and when it stops.

- **Must include:** the cap before and after, and where spending stops (the date, the cap, or a result that ends it).
- **Good facts:** spend and results so far, with their comparison, and how to stop it early.

```json
{"type": "budget", "title": "Add $250 to the search ads learning budget",
 "why": "The learning budget is nearly spent, and the new ad tests it pays for are how search ads get to paying for themselves.",
 "part_of": "Search ads that pay for themselves",
 "stands": {"whole": "Search ads learning test", "his_latest": "\"Yes to running the search ads learning test.\" Monday in chat with Growth; no unresolved discussion on the test.", "state": "yes-to-the-whole"},
 "table": {"columns": ["Budget", "Today", "After a yes"],
           "rows": [["Learning cap", "$450", "$700"], ["Spent so far", "$431", "$431"], ["Stop early if cost per trial is over", "not set", "$20"]]},
 "facts": [["What it buys", "about two more weeks of new ad tests at today's pace"]],
 "approves": "up to $250 more, in this test.", "does_not_approve": "a monthly budget or other channels."}
```

## meta_action

Use `"type": "meta_action"` when asking to start, stop, pause, swap, or scale a Meta ad, ad set, or campaign. The audit is also required for cards from Meta ad processes (such as PV-28 or PV-29) and for spend cards that ask for a Meta ad action. Put the five blocks in one top-level `meta_audit` object, alongside the usual card fields.

| Block | Fields in `meta_audit` |
| --- | --- |
| 1. Scope & action | `action` is one of `start_ad`, `start_ad_set`, `start_campaign`, `stop` (including a pause), `scale`, or `change` (including a swap). `scope_crumb` names the campaign, ad set and action in up to 220 characters. `money_badge` shows the cap, spend change or savings in up to 80 characters. |
| 2. Thesis & numeric rule | `thesis` says why this action is worth taking in up to 300 characters. `rule` says the numeric bar and what happens when it is met or missed, in up to 240 characters, with at least one digit. |
| 3. Audit strip | `tiles` is exactly four objects, in order. Set each `k` to `Duration & Learning`, `Optimizes For`, `Primary Signal & Meaning`, and `Why This Signal & Risk`, respectively (up to 60 characters). Each tile needs `v` (120), `sub` (180), and `why` (220). Optional `tag` is up to 40 characters. Optional `tone` is `good`, `warn`, `bad`, or `neutral`. |
| 4. Ads included & why | `ads_included` is 1 to 12 objects. Each needs `name` (140), `ad_set` (140), `format` (80), `status` (`STARTING`, `STOPPING`, or `KEEPING`), and `why_included` (260). A `STARTING` ad needs `copy` (headline and primary text, up to 600 characters) and `media`. For other statuses, both fields are optional. `media` is one local path or a list of 1 to 4 existing local image or video paths (`.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.mp4`, `.mov`). Optional `metrics` is up to 160 characters. |
| 5. Proof table | `table` is an object with `columns` (2 to 8 non-empty strings) and `rows` (at least one list of cells, one per column). Each cell must be non-blank text or a number. Optional `caption` is up to 160 characters. Optional `highlight_row` is a zero-based row index. |

Required text fields need non-blank values. On a start, use the audit strip to show what Meta will learn for the budget, which event it will optimize for, and which signal will decide whether the test earns more money. On a stop, use the same slots to show what ran, how far the observed signal missed the bar, and why the data you already have settles the call. For a swap, include the replacement as `STARTING` and explain what happens to the current ad and Meta's learning.

Slack shows a short proof table and one image preview per ad when space allows. The full table and all uploaded creative go to the pod dashboard.

```json
{
  "type": "meta_action",
  "title": "Pause the US Android Meta ad set at its $200 cap",
  "why": "Pausing saves the remaining budget for an ad set that can bring in trials at $20 or less.",
  "part_of": "Find US Android ads that pay back",
  "stands": {"whole": "US Android ad test", "his_latest": "Checked with Growth today. No open discussion on the test.", "state": "not-on-his-mind"},
  "facts": [["When", "Pause as soon as it reaches $200 in spend."]],
  "approves": "Pausing the Broad US Android ad set and its one ad at $200.",
  "does_not_approve": "Pausing the control ad set or reallocating the savings.",
  "meta_audit": {
    "action": "stop",
    "scope_crumb": "US Android campaign · Broad US ad set · Pause 1 ad",
    "money_badge": "-$50/day saved",
    "thesis": "At the cap, this ad set is paying twice the target cost per trial.",
    "rule": "Pause at $200 if cost per trial is above $20.",
    "tiles": [
      {"k": "Duration & Learning", "v": "4 days to the $200 cap", "sub": "5 trial starts", "why": "The test had four full days to spend."},
      {"k": "Optimizes For", "v": "Trial start", "sub": "US Android", "why": "Trials are the closest buying signal this test can measure."},
      {"k": "Primary Signal & Meaning", "v": "$40 per trial", "sub": "The bar is $20 at the $200 cap.", "why": "A trial at $40 cannot pay back at the observed conversion rate."},
      {"k": "Why This Signal & Risk", "v": "Use the spend cap", "sub": "The payer cohort has yet to mature.", "why": "Trial starts can be read now, while payer revenue takes longer."}
    ],
    "ads_included": [
      {"name": "Friday Night", "ad_set": "Broad US Android", "format": "9:16 Video · 28s", "status": "STOPPING", "why_included": "It is the only ad in the ad set reaching the cap."}
    ],
    "table": {"columns": ["Spend", "Trials", "Cost per Trial"], "rows": [[200, 5, "$40"]]}
  }
}
```

## purchase

Buying a tool, subscription, credits, domains or a paid listing. The approver judges the price, whether it recurs, and whether it's worth it. It goes on a card of its own: as a row on another type of card, it never reaches a reviewer who reads purchases by card type.

- **Must include:** facts for the cost (one-time or monthly), what it's for, and which card or account it goes on.
- **Good facts:** what it adds to the ones you already have, a cheaper option you considered, any catch (a locked card, an annual commitment), and how to cancel.

```json
{"type": "purchase", "title": "Buy 3 domains that point to our site: $45",
 "why": "People who guess our address land on someone else's site today; these send them to ours.",
 "part_of": null,
 "stands": {"whole": "nothing larger", "his_latest": "No earlier words or open discussion on these domains; checked today with Marketing.", "state": "new-to-him"},
 "facts": [["Cost", "$45 one time; $45 a year to renew"], ["What they do", "each redirects to our main site"], ["Card", "the company card for web costs"]],
 "approves": "these 3 domains, up to $45.", "does_not_approve": "other domains or premium names."}
```

## money

Moving money, running payroll, paying or refusing a bill. The approver judges the amount, the accounts and the timing.

- **Must include:** facts for from, to, amount and when.
- **Good facts:** what the money is for, and how it compares to last time ("same people and amounts as the last payroll").

```json
{"type": "money", "title": "Move $20,000 from savings to operating",
 "why": "Payroll on the 15th, about $18,000, would leave operating short without it.",
 "part_of": null,
 "stands": {"whole": "nothing larger", "his_latest": "No words or open discussion on this transfer; checked today with Finance.", "state": "not-on-his-mind"},
 "facts": [["From", "savings"], ["To", "operating, which bills and payroll come out of"], ["Next out of operating", "payroll on the 15th, about $18,000"]],
 "approves": "this one transfer.", "does_not_approve": "any later transfer."}
```

## player_message

A push, email, in-app message or survey that reaches users or customers. The approver judges what people will see, how many will see it, and how often.

- **Must include:** a `quote` with exactly what they'll see.
- **Good facts:** who gets it and roughly how many, when and how often, what tapping it does, and what today's message does by comparison.

```json
{"type": "player_message", "title": "Add a first-year offer to the trial-ending message",
 "why": "People who cancel their trial almost never come back at full price, and this tests whether the price is why.",
 "part_of": "More trial users keep Pro",
 "stands": {"whole": "First-year offer in the trial-ending message", "his_latest": "No earlier words, cards, decks or threads on this offer; checked today with Revenue.", "state": "new-to-him"},
 "quotes": [{"label": "What they'd see (push, the day before the trial ends)", "text": "Your trial ends Thursday. Keep it: your first year at 40% off."}],
 "facts": [["Who gets it", "people who cancelled their trial · about 40 a week"], ["Today", "the same message at full price; 0 of 300 renewed"]],
 "approves": "this offer in this message, in English.", "does_not_approve": "other languages or other offers."}
```

## price

Prices, offers, discounts, or the words on a paywall. The approver judges each change next to what's there today.

- **Must include:** a `table` with today beside proposed, one row per thing changing.
- **Good facts:** which stores. What it's expected to bring, with its range, belongs in `why` ([Why is this worth doing?](writing-a-card.md#why-is-this-worth-doing)).

```json
{"type": "price", "title": "Lower the yearly price in Brazil and Mexico",
 "why": "Our yearly price in Brazil and Mexico sits above what local competitors charge, and that costs us payers in both. At these prices I'd expect about 2 more payers a month with money about level. A lower price is hard to raise again later.",
 "part_of": "Prices that fit each country",
 "stands": {"whole": "Yearly prices in Brazil and Mexico", "his_latest": "No earlier words, cards, decks or threads on these two prices; checked today with Pricing.", "state": "new-to-him"},
 "table": {"columns": ["Country", "Yearly today", "Yearly new"], "rows": [["Brazil", "R$399.90", "R$219.90"], ["Mexico", "MX$1,299", "MX$899"]]},
 "facts": [["Stores", "App Store and Google Play"]],
 "approves": "these two countries at these prices, on both stores.", "does_not_approve": "other countries or the free trial."}
```

## experiment

Turning a test or feature flag on or off, or changing who's in it, when everything it switches is already built. An experiment that needs app or server work before it can run — or a new message to a new user group with half held out — is a decision to build, which goes on a card only when your repository's rules send it there with its deck, plan, and requirements list ([A test to build and read](#a-test-to-build-and-read)); engineering build steps (event wiring, migrations, build settings) go in a GitHub issue, never an approval card. The approver judges what users will see, how many, and for how long.

Where your repository has its own layout or experiment-worthiness gate for experiment cards (such as `PROC-191` / `$running-experiments`), run that gate first and put its 2-line "Should this be an experiment?" answer in the first section under `why` (what specifically reverts if flat or behind, and 2–3 week reach beside smallest readable move — a No in either stops the split unless leadership explicitly asked for one), then write the card in that layout: the kind of experiment first, what each result does as one marked line a result, how it is read on one line each, and, on a card that ends an experiment or sends it to everyone, the numbers as a table.

For new experiment-start or build-and-test proposals, attach the live 2-tab formula-driven Google Sheet URL (`https://docs.google.com/spreadsheets/d/...`) with canonical inputs and formula-driven target + top-line metrics + break-even sensitivity, and say who else worked out the number. On Poker Skill the number comes from `pd open PROC-1354 steps`, and a line says that a second agent worked it out without hearing yours, or that nobody has checked it. The card goes up either way. On Cratejoy it's a non-proposing independent math auditor's PASS stamp. Experiment stops/endings/rollouts of a finished read pass automatically without a funnel model sheet, and pure backend/infra/crash-guard splits making no funnel-lift claim pass via `--no-funnel-model "<reason>"` (direct-ship bug fixes and copy/layout polish require no funnel spreadsheet).

- **Must include:** facts for what's being tested, who is in it and how many, and what users see.
- **Good facts:** what was checked. What goes wrong if nothing is done belongs in `why`.

```json
{"type": "experiment", "title": "Keep version 2.5 users in the home screen test, 50/50",
 "why": "Without this, version 2.5's users leave the home screen test when it ships, and its read loses them.",
 "part_of": "A home screen that brings users back",
 "stands": {"whole": "The home screen test", "his_latest": "\"Yes to the home screen test, half of users each.\" Monday in chat with Product; no open design discussion.", "state": "yes-to-the-whole"},
 "facts": [["Testing", "the new home screen against today's, half of users each"], ["The problem", "2.5 isn't on the test's version list, so its users leave the test when it ships"]],
 "approves": "adding 2.5 to the test at 50%.", "does_not_approve": "releasing 2.5 to the stores."}
```

## feature

A feature deck, design direction pick, or build go-ahead for a user-facing feature or surface. The approver judges what players or customers will see and do, today beside proposed, and whether the design and build plan are worth shipping.

Run `approvals read <card.json>` (or `approvals read --type feature <card.json>`) before `approvals submit`. The cold reader checks the card's words: the problem and what shows it, the stakes and what a yes covers, and that a build ask names its `PL-…` and `RQ-…`. It can't open the deck or its pictures, and it hasn't seen what he asked for, so a clean read means he'll understand the card. Whether a big design is what he asked for takes somebody who had no part in making it, with [all his own words beside the finished deck](writing-a-card.md#how-the-approver-reads-and-how-to-write-for-it). At Poker Skill the design judge does it in the last look of `PROC-152`. If you were handed the deck and can't see that anybody did, it's yours to do now, before you send the card. A small fix doesn't need that look.

At Poker Skill, `approvals submit`, and `approvals revise` when a settled card comes back, turn a feature card back unless it carries one of two fields, and neither shows on the card. `"design_run": "RUN-…"` is the piece's own `PROC-152` run, with steps 1 to 6 done and the card's `about` id named in it. `"no_design_run": "<why>"` is a sentence for a card that needs none: it changes nothing people see, it's a small fix, or it only asks which of several directions to draw. A new panel, row or picture on a screen people already use is not a small fix.

- **Must include:** the full design deck as the first button in `links` ("Open the design deck") and as the first fact, whenever the feature isn't trivial. How many screens it touches doesn't settle that. One small new panel on a screen people already use still needs its design process and its deck when it has to make someone want, choose, learn or come back to something. A cut-off word, a control put back or a piece the approver has already seen drawn needs one picture beside today's. Every feature card also includes rendered mocks or screenshots (today beside proposed), exact player-facing wording, and — whenever a yes triggers software or host changes — the linked `PL-…` plan and `RQ-…` requirements list (pure design-direction picks and fixes like those need no multi-step journey or build plan yet).
- **Good facts:** what a yes covers vs does not cover. The evidence that drove it and its real downside belong in `why`.
- **What it moves (at Poker Skill):** which goal it's for, how much of that goal you expect from it and what makes you think so, as [Why is this worth doing?](writing-a-card.md#why-is-this-worth-doing) says.

```json
{"type": "feature", "title": "Add quick rematch button on post-game summary",
 "about": "F-…", "design_run": "RUN-…",
 "why": "38% of players who finish a Sit & Go start another within 60 seconds, and today that takes three taps through the lobby. I'd put a rematch button on the summary, keeping its layout. Some players who meant to stop will tap it by reflex.",
 "part_of": "Faster session loop after finished games",
 "stands": {"whole": "Post-game quick rematch", "his_latest": "No prior cards or threads on this surface; checked today with Product.", "state": "new-to-him"},
 "facts": [["The design deck", "18 slides. 2 to 4 show a player finishing a game and starting the next one, today and with the button."], ["What it moves", "Our goal is 30 of every 100 players back the next day. It's 27, and we'd expect this to add 0.2, somewhere from none to 0.6: when we shortened the lobby in June, 3 more in 100 played again and next-day return went up 0.3."]],
 "links": [["Open the design deck", "https://docs.google.com/presentation/d/…"], ["The build plan (PL-900)", "https://…"], ["What it must do (RQ-900)", "https://…"]],
 "approves": "building and shipping the quick rematch button per PL-900 and RQ-900.", "does_not_approve": "changing tournament lobby navigation."}
```

## page

A store listing, website page, directory listing or public profile. The approver judges each field next to what's there today.

- **Must include:** a `table` with each field changing, today beside proposed. For a visual page, add a screenshot as `image`.
- **Good facts:** when it goes live. What it's worth belongs in `why` ([Why is this worth doing?](writing-a-card.md#why-is-this-worth-doing)).

```json
{"type": "page", "title": "Test a new store listing title",
 "why": "Guided-practice searches convert twice as well as our other terms, so a title naming guided practice should bring more installs per visit.",
 "part_of": "More store visitors install",
 "stands": {"whole": "Store listing title test", "his_latest": "No earlier words, cards, decks or threads on this test; checked today with Growth.", "state": "new-to-him"},
 "table": {"columns": ["Where", "Today", "Proposed"], "rows": [["Store title", "Example - Learn", "Example - Guided Practice"]]},
 "facts": [["When", "as soon as approved"]],
 "approves": "this title.", "does_not_approve": "the description or keywords."}
```

## content

Guides, lessons, articles or other content going live to users. The approver judges what's going out, whether it was tested, and where it lands.

- **Must include:** facts for what and how many, where it was tested, and where it goes.
- **Good facts:** the dates, a sample in `evidence`, and how to pull it back.

```json
{"type": "content", "title": "Publish 20 daily tips for next month",
 "why": "These keep the daily feed running for the first 20 days of next month.",
 "part_of": "A daily feed worth coming back for",
 "stands": {"whole": "Daily tips for next month", "his_latest": "No words or open discussion on this scheduled content release; checked today with Content.", "state": "not-on-his-mind"},
 "facts": [["What", "20 daily tips, one a day, the 1st to the 20th"], ["Tested", "all 20 reviewed on staging"]],
 "approves": "these 20 tips on these dates.", "does_not_approve": "changes to existing tips."}
```

## email

An email or Slack message sent in the approver's name. The approver judges the exact words and who receives them.

- **Must include:** a `quote` with the exact text, facts for From (the address itself) and To (plus Subject for a new email; a reply takes both from its thread), and `recipients`: whom it goes to, exactly as the place writes it. The places: `email` (the address alone, for anyone who is not an end user); `instagram`, `x`, `youtube`, `tiktok`, `facebook`, `reddit`, `slack` (their handle there, alone); `contact form` (a site with no address: the form's web address); `support ticket` (a provider's own support desk: the ticket's or its page's web address); `forum` (the thread's web address); for an end user, never their address or phone: `email thread` (one who wrote to us by email: the thread's id), `player account` (one who didn't: their account's id in our app), `google play review`, `app store review` (the review's id), `testers' feedback` (whose note and when); `mailing` (one email to many: who, in a few words); `other` (none fits: where and whom, in a few words).
- **When it answers somebody:** their message is a `quote` too, in full and with its time, above ours. The approver has to judge whether the reply answers what they wrote, and a line of it in `why` or a link doesn't show that. Take out an end user's email address, street address, phone and any payment details, and mark where you did. Put `"edit": true` on our reply, so nobody takes their words for the ones being approved. Add our email they were answering when theirs doesn't make sense without it. In a long thread, show their latest message in full and sum up the rest.
- **Before you write it:** look at everything this person is getting from us ([Emails and replies](particular-cards.md#emails-and-replies)). The card's first fact is what we've sent them lately and what they answered.
- **Good facts:** what the message answers, and whether a follow-up is planned.
- **Before saying "never written" or "first email" (`C-65`):** Person records do not hold October's sends. Search Amir's Sent (`gws-fc gmail users messages list` with `in:sent to:<domain>`) and read the retired outreach sheet's Log tab (`W230`) first; state on the card what was sent, when, to which address, and what came back. Only a domain with no Sent mail and no Log row is a first email (with its person created before the card).
- **Before writing in a vendor's or platform's support or review thread (`C-133`):** Open what that support case has actually sent back to us—one that returned only receipts, form replies, or a closing survey and never answered on substance is no lever. Put what the thread returned last time on the card, and do not post a card where nothing substantive came back; only a channel that has answered with substance before is worth carding, stating what it returned.

```json
{"type": "email", "title": "Send this email as you to our accountants",
 "why": "We need last year's full record, workpapers included, for this year's books.",
 "part_of": null,
 "stands": {"whole": "nothing larger", "his_latest": "No words or open discussion on this email; checked today with Finance.", "state": "not-on-his-mind"},
 "recipients": [{"place": "email", "handle": "records@ouraccountants.example"}],
 "quotes": [{"label": "The email", "text": "Hi,\nCould you send us last year's full record, including the workpapers?\nThanks"}],
 "facts": [["What they've had from us", "One email since the summer, on October 3. They answered it the same day."], ["From", "you@company.example"], ["To", "our outside accountants"], ["Subject", "Last year's records"]],
 "approves": "sending this exact email once.", "does_not_approve": "follow-ups."}
```

## account

Deleting an account, removing someone's access, or cutting a seat. The approver judges who is affected, what goes, and whether it can be undone.

- **Must include:** facts for whose account it is, who asked, what goes, and whether it can be undone. Say plainly when it can't.
- **Good facts:** how the request was checked.

```json
{"type": "account", "title": "Delete a user's account, as they asked",
 "why": "The user asked us to delete it, and we owe them that.",
 "part_of": null,
 "stands": {"whole": "nothing larger", "his_latest": "No words or open discussion on this account deletion; checked today with Support.", "state": "not-on-his-mind"},
 "facts": [["Asked", "by email, 3 days ago"], ["Checked", "the request came from the account's own address"], ["What goes", "sign-in and all progress. This can't be undone."]],
 "approves": "deleting this one account and confirming by email.", "does_not_approve": "refunds or other accounts."}
```

## learning

Something an approver taught, written down for them to approve. Their deputy sends it, addressed to them. While they have their deputy quiet, Pod Base refuses the card, and the learning waits on the Learnings page. The approver judges whether these words are what they meant: they approve, edit the words, ask for a change, or drop it. A learning is theirs alone to approve, and one they never answer stays proposed, with no closing time and no reminder.

- **Must include:** the learning in one line as the `title`, its words as the first `quote` with `"edit": true`, and `about`, the learning's ID.

```json
{"type": "learning", "title": "Bring a seller the work already done before asking them for anything",
 "why": "You said this about last week's outreach, and agents are still opening with a request.",
 "part_of": null, "about": "LN-12",
 "stands": {"whole": "nothing larger", "his_latest": "Said on the outreach thread yesterday; no other card or deck is open on it.", "state": "new-to-him"},
 "quotes": [{"label": "The learning", "edit": true, "text": "A seller who is struggling has no time, so bring them the work already done before asking them for anything."}],
 "facts": [["From", "your reply on last week's outreach"]],
 "approves": "agents working by these words.", "does_not_approve": "any message to a seller."}
```
