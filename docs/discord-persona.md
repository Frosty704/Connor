# Discord persona

Connor can answer your Discord DMs **as you**, in your own texting style. It learns that style from your message history with your friends.

A friend you list is answered. Auto-reply is on for a friend added in the Discord tab (it was Discord Setup), and you untick Answers on their row to list them without answering: a friend with auto-reply off gets no reply and no draft, and no model call is made for them. There are no drafts for friends any more. Three things can still be held for you as a draft: a reply that raises someone's safety (Safe mode, section 3), the rest of a reply whose send failed partway, and a draft you ask Connor for ("draft a reply to ...").

The code is in `core/connor/modules/discord/persona/` and the service is named `persona`. It reads and sends through the separate `discord_bridge` service. Both belong to the **discord module** (Modules tab): turning the module off stops them, removes the Discord tools, the Discord sub-tab of Chat and the Discord tab (id `persona`, once called Discord Setup). The Modules tab's Discord section only turns the module on and off and points to that tab.

**The Discord tab**, top to bottom (`app/renderer/modules/discord-persona-tab.js`):

* **Answering on Discord**: a status line (On, Paused until a time, Off), the switch **Answer my Discord messages** (`persona_enabled`), the buttons Pause 15 min, Pause 1 h, Pause until resumed and Resume, and the background client as a status line with Show window and Hide window, its build picker and **Start it with Connor** (`bridge`). Chat's Discord sub-tab has a **Pause replies** button beside Clear context, the same pause (until resumed), and the same button resumes.
* **People Connor answers**: friends and groups in one table, Name, Answers (a friend: a box; a group: Off, When addressed or Everything), Voice (Same as Discord first, and a line under it naming the voice that really answers, from `personas.sends`), Prefix, Notes. **More** on a row opens Aliases and User ID (a group: Channel ID). Under the table: Add friend, Add group (a group seen in Chat, or by ID), and **All groups**: Also answers to, Between replies. It costs nothing to list a friend: a model is called only for a reply.
* **Voice on Discord**: **On Discord, Connor answers as** (the profile of `surface`) and what that adds to every message in tokens. It always goes by your name. What the voice is, its text and how it is taught are in the Voices tab, which shows this as a line pointing here; how much of it is sent, and the counts and strength for this place, are in the Advanced tab.
* **Held for you** and **Recent activity** (with the Voice column).

The import of messages and the build from them are in the Voices tab (`app/renderer/tabs/voices_teach.js`): **Teach it how I text** on **You**, and **Teach it from messages** on every other voice but Connor's own (section 2b). They need the Discord module running, and the box is hidden without it; it shows the moment the module starts, even if the tab was open before.

In the Advanced tab, the Voices group has **Send** for each voice, Examples, Style lines, Strength and Note for Connor's surface and for Discord's, and **Update a voice's short version by itself** (`persona.auto_compile`). Under Discord persona next to Persona safety: Reply delay (`reply_delay_s`, a random time between two numbers of seconds; the core's default is 2 to 8), Reply model, Reply effort, Think first, Burst wait and Sends per hour (`bridge_max_sends_per_hour`, the account's own cap on everything the background client sends, 0 = no limit). **There are no quiet hours and no hourly cap on replies**: what stops a reply is the switch, a pause and the friend's own Answers box. The settings `quiet_hours`, `max_auto_replies_per_hour` and `group_max_per_hour` are gone; the migration step `discord_no_reply_limits` drops a saved value (the settings backup made before it still has it).

## 1. Get your message history

Any of these inputs work. Import is format-agnostic:

| Input | Notes |
|---|---|
| Official Discord data package | Settings → Data & Privacy → **Request Data**, tick **Messages**. Discord emails a zip link. This can take up to **30 days**. Pass the zip or the extracted folder. |
| A friend's channel folder | Your package only contains *your* messages. A friend who agrees can send the folder `messages/c<channel id>/` (or `Messages/<id>/`) from *their* package. Import it, and the two sides merge by timestamp into the full conversation. If a friend's package contains DMs with anyone else, they are never imported. |
| JSON / JSONL / CSV | Supported shapes:<br>• a list of strings (all treated as yours)<br>• a list of objects with author/username/name/sender/from + content/text/message/body + timestamp/date/time/ts (ISO, or unix s/ms)<br>• nested `{messages:[...]}` (DiscordChatExporter style)<br>• `{channel: [...]}` maps<br>A DiscordChatExporter `.json` that stops before its end (an export that was interrupted, or a file cut short) is not refused: every complete message before the cut is imported, and the preview says `This export is cut off after N messages (last <date>). Export it again to get the rest.` A `.json` that can't be read at all says it looks cut off or damaged. |
| TXT | Supported line formats:<br>• DiscordChatExporter PlainText (`format txt_dce`): the banner between `=====` rules, then `[11/15/2024 5:52 AM] Author` on a line of its own and the message under it. Month-first with AM/PM, day-first on a 24-hour clock, and `yyyy-mm-dd` are all read. `{Attachments}` URLs become `[image]`, `[video]`, `[gif]` or `[link]` (a message of only that is the attachment stand-in), `{Embed}`, `{Reactions}` and `{Stickers}` are left out, and a `{Forwarded Message}` (`Originally sent: <date>` and what was forwarded) is left out whole and counted in a note, because it isn't the author's own words. A `(pinned)` after the name is not part of it. An old `name#1234` author is read as Connor reads one everywhere (the number is dropped, so it counts with `name`); a different name is never merged with anyone.<br>• `[2024-05-01 21:33] name: text`<br>• `2024-05-01 21:33 - name: text`<br>• `name: text`<br>• Discord copy-paste (`name — Today at 9:41 PM`, then message lines)<br>• plain one-message-per-line (all yours)<br>No text format ever takes a label as an author: a name that ends in a colon, or `Originally sent`, is a line of the message. |

Put the files anywhere, for example `data/persona/import/`.

1. Preview first:
   ```
   persona.import.preview {path}
   ```
   It shows the detected format, the field mapping, authors with counts, sample lines and the guessed `me`. It writes nothing.
2. Then import:
   ```
   persona.import {path, friend?, me?: "Your Name, alt_name", owner?: "me"|"them", profile?}
   ```

With `profile`, the messages belong to someone other than you: `me` names that person, their lines go to that profile's `examples.jsonl`, their measured habits to its own `style_stats`, and nothing reaches your history (section 2b). The Voices tab sends `profile` for every voice but You.

If the `me` guess was wrong, re-import with `me=`. Authors are corrected in place, and imports are idempotent. Your names are remembered for later imports. You can also set them in `settings.modules.discord.self_names`.

Only 1:1 DMs with **configured friends** (`settings.modules.discord.friends`) are imported from a data package. Server channels, group DMs and DMs with anyone else are skipped.

## 2. Build your profile

Start the build with:

```
persona.build
```

Progress arrives as `persona.progress` events. The build does the following:

1. Measures your habits deterministically: message length, multi-message bursts, casing, punctuation, emoji, laughter, slang, openers, phrases, dropped apostrophes and reply latency.
2. Sends the smart model (`settings.llm.smart_model`, Claude by default) about 45k characters of sampled snippets, both recent and random, with a few messages of context each.
3. Writes these files:
   * `data/persona/profile.md`
   * `data/persona/friends/<friend>.md` (how *you* talk to each friend)
   * `data/persona/style_stats.{json,md}`

You can edit `profile.md` freely in the Voices tab (select You), or change it with `persona.profile.set`. A rebuild never overwrites your edits silently:

* the whole old file is copied to `data/persona/backups/` first
* any section you added, with a heading the build doesn't write, moves to `data/persona/additions.md`, and stays in use

Additions are sent right after the profile and go into a compile too. Nothing is copied until a rebuild, so the text is never sent twice. Text you changed inside a section the build does write is only in the backup.

The build's reply budget is 4,000 tokens, and grows by 400 for each friend past four. A reply that still comes back cut off keeps the existing profile.

**Effort.** Next to Build (on You and on every voice) is **Effort**: how much work the build puts in. It is remembered for each voice (in its `profile.json`; yours in `modules.discord.persona_build_effort`), and the default, **Normal**, is the build exactly as described above. `persona.build {effort?}` names it for one build, and with none the remembered level is used.

| Level | Model | What it sends | Calls |
|---|---|---|---|
| **Quick** | Fast model, low effort (`llm.quick_options`: thinking off where the model has that) | about 15,000 characters of samples (a third of Normal's) | 1 |
| **Normal** | Smart model, as before: no effort field, no thinking field | about 45,000 characters of samples (on a voice, drawn up to that budget, whatever the log's length) | 1 |
| **Thorough** | Smart model, `output_config.effort` high, the model's own thinking left on | up to 180,000 characters of samples, spread over your whole history, in at most 4 parts of at most 45,000 characters each, then a small sample (12,000 characters) | up to 5 |

Thorough reads each part and writes notes on it, every note with a short real quote (**Reading part 2 of 4** in the progress line), then makes one last call that writes the profile (or the voice's text) from the four sets of notes, your measured habits and the small sample (**Writing the profile**, or **Writing the voice**). No call is bigger than a Normal one's samples. Each part's `max_tokens` is 8,192, and the last call's is the usual reply budget plus 4,000, so thinking can't use up the answer. If it does (a part comes back cut off with no notes, or the last reply stops before `</profile>`), that one call is sent once more with high effort and thinking off (`llm.quick_options`), and the progress line says so: a part that comes back cut off is asked once more, so it can be up to twice the calls shown. If there are fewer messages than Thorough can use, it says so (for example "There are only 62,000 characters of messages to read ... so it reads them in 2 parts, not 4") and uses what there is, down to one call when it all fits one part. A part that still comes back with no notes, or a last reply that is still cut off, writes nothing and keeps what was there.

**What a level reads.** Samples are bursts of your own lines, each with the lines before it as context, and no snippet is longer than 4,000 characters: a burst longer than that (one person's log can hold a burst of hundreds of thousands of characters) keeps its context and its last lines. Quick and Normal on **You** draw 14 and 40 recent and 30 and 90 random bursts per friend, as ever. On a **voice** all the lines have no friend, so those counts would stop at a hundred or so short snippets however long the log is; a voice's Quick and Normal draw the way Thorough does, every burst up to a generous count, and then again with the count scaled to the level's budget (about 15,000 and 45,000 characters), spread over the whole log. A log shorter than the budget is read whole.

**Cost.** The status line shows what each level sends, worked out from the real size of your messages, the number of calls, and the model's list price (the Fast model's for Quick, the Smart model's for Normal and Thorough, where Connor has prices), and says that **your messages go to that model's provider**. At the list prices of Anthropic's default models, for your own history the figure shown is about $0.002 for Quick, $0.06 for Normal and $0.44 for Thorough. A voice taught from a long chat log now reads up to the same 15,000 and 45,000 characters at Quick and Normal (it used to stop at about 4,000 and 13,000), so its figures are those of your own history; a short log costs less. Thorough reads about four times as much, makes five calls and leaves room for thinking, and the figure counts the largest reply every call may make, so what it really costs is lower, and most of the gap to Normal is that allowance. On You, Normal and Quick start without asking, as before; Thorough asks first, with its cost. On a voice every level asks first.

**Cancel.** While a build runs, **Cancel** stops it: a Thorough build stops before its next call (and at once when it is waiting on one), nothing is written, no backup is made, and what was already sent is paid for. `persona.build.cancel`.

**Privacy.** Only sampled snippets and statistics go to that model's provider (Anthropic by default). Your friends' messages are sent **only as context** for your replies. The prompt forbids profiling or characterising the friends, and no friend profiles are built.

## 2b. Teach a voice from someone else's messages

Any voice but Connor's own can be taught from the messages of the person it should sound like (**Teach it from messages**, in the Voices tab; on You the same box is **Teach it how I text**, section 2). The box has no Save to select: it teaches the voice that is selected.

**Import.** `persona.import {path, profile: <voice id>, ...}`. The messages are someone else's by default, and never yours unless you say so:
* In a chat log, `me` names the person the voice is about. With none named, it is the friend if one is named, else the most frequent author who isn't one of your names; ticking a name in the preview is how you choose. A file whose authors all look like you adds nothing and says so. Ticking your own name is the one way your lines go into a voice.
* In a Discord data package, **Whose messages** is **Someone else's** (`owner: "them"`, the box's default) or **Mine**. A friend's package is all that friend's; only its DMs with you are used, so Connor has to know your Discord account (it learns it from your own data package or from the Discord tab). A package that is yours is refused unless **Mine** is chosen, and nothing of it reaches your corpus or your saved account.
* The person's lines go to the voice's `examples.jsonl`, and their measured habits to its `style_stats.json` and `.md` (a later import replaces the habits with those of the newest file). Your corpus (`persona_messages`), your profile, your habits and your names are never written. The voice's box lists what was imported for it: file, whose, lines added and when (the last 20, in the voice's `profile.json`).
* **Importing the same file again replaces.** Each line an import saves carries the file's name (`src` in `examples.jsonl`; nothing else reads it). Importing a file of the same name into the same voice first takes off the lines that name added before, then adds the new ones, so a corrected import (another author ticked, a better reader) never doubles the old, and the result says `Replaced N earlier messages from this file.` Lines from other files stay. Lines saved by an older version carry no name and can't be told apart: importing that file again says so, and **Clear this voice's imported messages** (in plain view on the box once the voice has lines; `persona.import.clear {profile}`) removes every example line of the voice and its measured habits after a confirm that shows the count. A copy of the lines is kept beside the file (`examples.backup-<time>.jsonl`). The voice's text, built or hand-written, and your own history are not touched, and the lines of a card's quotes go too, because they are in the same file.

**Build.** `persona.build {profile}` writes the voice's how-they-talk text from the lines saved for it, with the same pipeline as your own build: the measured habits (from the voice's `style_stats.json`) and stratified snippets of its saved lines (each with the other person's line it answered, when the import had one; a line with none, as in a friend's package, which holds only that friend's own messages, stands alone) go to the Smart model, which writes the text under the same headings. It reads only that voice's folder:
* A hand-written text is copied to the voice's `backups/` first, and any section the build doesn't write stays, in its Additions, as for yours. A text written by an earlier build is replaced.
* The text is then saved as a text edit in the Voices tab is: its size is counted again and its short version is made again by itself (unless **Update a voice's short version by itself** is off in Advanced, or the short version was edited by hand).
* `connor`, a voice that doesn't exist and a voice with nothing imported are refused with a plain sentence, and nothing starts.
* **Effort and cost.** The same **Effort** as on You (section 2): Quick, Normal (the default) or Thorough, remembered for this voice. Normal is one call to the Smart model, sized from the voice's own lines, up to about 45,000 characters (`persona.status {profile}` `efforts` says how many calls, characters and tokens each level makes): the box states the cost of the level chosen before the build, with a price at the model's list price where Connor has one, and asks first. **The person's messages, and the line each one answered, are sent to that model's provider** (the Fast model's for Quick, the Smart model's otherwise); the confirmation says so. Reading and importing cost nothing. On You Normal and Quick ask nothing, as before; Thorough asks.
* No friend notes are written for a voice.

## Profiles

The Voices tab (id `personas`; it was the Personas tab) makes and edits the voices and decides who Connor sounds like: **Connor speaks as**, a line saying who answers on Discord (chosen in the Discord tab, under **On Discord, Connor answers as**), the list of voices (Name, Used by, State, New from text, New from file, Delete), and for the selected one its name, one text box for how it talks, its spoken voice, Try a message, and a closed Details section (Card, Examples, Additions, How they talk, Check, the lint flags). While the Discord module runs, it also has Teach it how I text on You and Teach it from messages on every other voice but Connor (section 2b). The Voices tab is part of the core, so it works with the Discord module off. The code is in `core/connor/personas/`.

Each surface picks a profile, with the same options. Both can pick the same one. `personas.*` commands are in docs/protocol.md.

| Option | Connor: `settings.persona.connor` | Discord: `settings.modules.discord.surface` |
|---|---|---|
| `profile` | `connor` | `me` |
| `detail` | `card` | `full` |   (what that surface sends of its voice: Advanced > Voices, per place. A voice's own Send never changes it; see Send below)
| `examples` | 0 | 8 |
| `anchors` | 0 | 3 |
| `strength` | `full` | `full` |
| `name_mode` | `adopt` | `keep` |   (fixed: a character says its own name on Connor, and Discord keeps yours. There is no control; the migration step `voices_detail` sets a saved value that differed)
| `note` | empty | empty |

These defaults are today's behaviour, byte for byte: `core/tests/personas/golden_prompts.json` was taken before profiles existed, and nothing about your install changes until you pick something else. The one deliberate change since, the reply's `safety` field and the auto-reply rule on jokes (section 3), was edited into that file by hand, line by line. That file is Safe mode; Unfiltered's prompts are `golden_prompts_unfiltered.json`, which a test checks is the safe file with exactly the Unfiltered lines swapped (section 3, Persona safety).

**Profiles.** `connor` is `general.persona`, with no folder. `me` is your existing `data/persona/` files. Others live in `data/persona/profiles/<id>/`: `profile.json`, `master.md`, `card.md`, `additions.md`, `examples.jsonl`, and `friends/`, `style_stats.*` and `backups/` when they have them. Deleted ones go to `data/persona/trash/`. A profile a surface or friend uses can't be deleted.

**Migration.** On the first start, a copy of `profile.md` goes to `backups/profile-before-profiles-<time>.md` and `.profiles_migrated.json` records it. It runs once, and running it twice is safe. Nothing else moves, and `profile.md` is never written. To roll back, remove the new settings keys.

**A voice changes wording only.**

| Rule | Held by | A persona can't remove it because |
|---|---|---|
| Confirmations (closing apps, shell, power, sends; each set to Ask, Go ahead unless I say no or Don't ask in the General tab) | `ctx.confirm` in the tool | It's outside the model |
| Draft guards, including "asked if bot" clearing the text | `generate_reply` | It runs on the reply, in code |
| Telling the truth about being an AI, no file names or ids spoken, spoken style, no invented facts | The prompt | Layered, below |

The layers for the prompt rules:

1. A compile treats its source as material, not instructions.
2. Lint flags suspicious lines in masters and cards for you to read. It never deletes, and "thinking machine" is an honest false positive.
3. The wrapper says voice shapes wording only and the rules win. A voice can't close its `<voice>` block or open a heading of its own.
4. On Connor the voice sits before How to answer, and on Discord after the rules, where your profile sits. Those rule texts are never changed, and tests pin them on every surface and profile kind.
5. A name goes through `clean_name`, so a profile's name can't carry an instruction.

A prompt layer is not a proof. Auto-reply friends keep their rule: they always get a reply, whichever profile answers, except, in Safe mode, a reply about someone's safety (section 3, safety hand-off), which is held for you in code, not in the prompt.

**Name.** One name per voice: it is what the voice is called and what it says (`name` and `speaks_as` are saved together by the Voices tab). With `name_mode: adopt`, a profile on Connor says its own name, and `{name}` in the prompt becomes `speaks_as`. The wake word, speech vocabulary and labels stay Connor's, and the prompt says the user may still call it that. If sincerely asked, it says it's an AI, and the wrapper names it "an AI" in the adopted name too. On Discord, adopt means it goes by that name in the chat, and the honesty rule stays as written, naming Connor.

**Master and card.** A master can be long. A card is a compiled summary of about 130 words in fixed lines: `WHO`, `SPEECH`, `WORDS`, `NEVER`, `LINES`, and `TEXTING` for a profile built from messages. Connor's surface drops `TEXTING`, so one card serves both.

* The card sits in the cached part of the prompt, so it stays cheap. It's only re-sent when the profile changes.
* Editing a voice in the Voices tab saves it a few seconds after typing stops and compiles again by itself (a compile still waiting for an earlier save is replaced), and the old card serves until the new one is written, so a reply never waits. A failed compile leaves it marked out of date. Deleting the voice cancels a compile that is waiting or running, and a compile asked for by hand checks the voice is still there before it writes, so a deleted voice never comes back. Each one is one call to the Fast model, priced by the size of the text: the Voices tab works out the figure for each voice from its token count and the Fast model's list price (for example "about $0.0008 for this voice"), says so plainly for a provider Connor has no prices for, and shows no call at all for a text of 400 tokens or less. `persona.auto_compile` (Advanced > Voices) turns it off; the Update button in Details then makes it on request.
* A master of 400 tokens or less is its own card, with no model call and no compile step. Lint still flags it.
* A card you edited is never replaced silently: saving a master leaves it and marks it stale, and Compile asks, then keeps a backup.
* Your own profile is never compiled unless you ask.

Measured with `core/tests/personas/voice_live_check.py` on `claude-haiku-5-5`, with an invented character. A 744-token master compiled to a 248-token card, and the wrapper is 135, so the card adds 383 cached tokens per message, or 415 with `adopt`. That replaces today's line of about 49 tokens. A full master adds its own size plus the wrapper. Cards vary: the research report's ran 284 to 357. A compile of that size is about 1,100 tokens in and 250 out, a few hundredths of a cent at that model's list price.

**With no history.** A profile with no measured habits gets none of the measured parts: no examples block, no habits, no laughter or emoji guidance, and no laughter or emoji filters, which would otherwise strip a character's laughter by a rate that was never measured. The recent conversation and older moments stay, because they belong to the friend, not the style.

**Its own replies are not yours.** Discord reads a reply Connor sent in your name back as one of your own lines. Connor knows what it sent, so it marks those stored lines (`persona_messages.by_connor`, set when they are read back and, for older ones, at start-up by matching what `persona_log` says was auto-sent or sent from a draft). Marked lines stay in the chat, the Discord sub-tab and `discord_search_history` exactly as before, but nothing learns your style from them: not the measured habits and laughter rate, the emoji habits, the retrieved example lines, nor a profile build. The older moments found by search keep them as part of what was said. In the request they read `ME (sent by you)`, with one line saying so, so the model can tell its earlier replies from your words; your own lines still say `ME`. The mark only ever gets set: no text is rewritten or deleted, a line of yours is marked only if it matches, word for word and within minutes, one Connor sent (each sent line explains one stored line, the closest in time), and a build after this change measures only your words (the habits already saved in `style_stats.json` stay until you build again). A GIF, image or card has no text to match, so one that came back as text isn't marked, and a line Connor sent just before a restart and read back after it is marked on the next start. Matching removes the chat's prefix, and any earlier one, from both the logged and the stored line, so a reply sent with the tag in its text or under an old prefix is still marked. A sent line that still can't be matched (not read back, or edited past recognition) stays unmarked, and until then it is still read as yours: it can teach your style and turn up as an example. An approved draft counts as Connor's even if you edited it. In a group the mark is the line's `via` (`auto` or an approved `draft`); a group's lines never reach your style anyway.

**Repeating itself.** The chat the model reads shows every reply the account sent, auto-sent ones included, as ME lines (Connor's own marked as above), so a reply that always opens on the same word or ends on the same emoji sees that habit in every line it is shown and keeps it. When three of ME's last four messages in a chat share an opener or a closing emoji, the request says so and tells the model not to continue it, on every profile, in DMs and groups. For a profile other than yours, an opener or closing emoji that three of the last four share is also cut from a reply that still says something without it (a reply of only that word or emoji is kept). Only a lead word that stands as its own sentence or address (`Name.` or `Name,`) counts as an opener and is cut: a first word the sentence needs (`not`, `don't`, `I`) is never cut, and never counted, and neither is a word that carries meaning on its own even when punctuated (`No.`, `Yes,`, `Wait.`, `Sorry.`, `Please,`; a short English list, `MEANING_WORDS` in `generate.py`), since cutting it could flip the reply. Your own profile is only told, never cut. It is a nudge, not a rule: a master that asks for a name or an emoji on every message still pulls the other way, and the fix for that is its text, or sending the short version.

**What each reply was made from.** Every log row for a generated reply (sent, draft, held, skipped, aborted, in DMs and groups) records the profile id and the detail it sent (`card` or `full`) in its `meta`, for working out where a voice's habits come from.

**Which voice answered.** `persona.log` rows carry that as `profile` and `detail` (what was sent, from the voice's own Send, so it stays right after that moves; only when a reply was written: an `incoming` row, a `skipped` row for a friend with auto-reply off, and every row written before the meta was kept have neither). The Discord tab's Recent activity shows it in a **Voice** column, `You` for your own profile, else the profile's name from `personas.list` (the id if the profile was deleted since), then `short card` or `full text`. Chat's Discord sub-tab shows it beside the "auto sent" badge of a DM reply (`as You`, and in the badge's tooltip), from the history items (`profile`, `detail` on `auto_sent` items) and from the live `persona.sent` event. A row without it shows nothing, never "unknown". A group's replies show it in Recent activity only: the sub-tab's group lines come from the group's stored messages, which don't keep it.

**Per friend.** `friends[].profile` overrides the surface for one friend, in the people table. It uses that profile's usual shape: `me` as it is today, anything else as its card with no retrieval, so one friend can't turn a `me, full` surface into a whole master on every message. A deleted profile falls back to `me`, and to `connor` on Connor's surface. A profile with nothing written does the same. The Send chosen for the voice a conversation asked for goes with it to whoever answers.

**Send.** How much of a voice is sent to a friend's or a group's conversation is the voice's own setting, `settings.persona.voice_send[<profile id>]`. It replaces the per-row Detail those rows used to have, so only those conversations read it (`resolve(..., conversation=True)` in `voice.py`, called for a friend and a group in the Discord persona service). **The Connor surface and the Discord surface never read it:** each sends what its own `detail`, `examples` and `anchors` say, exactly as before, and those stay in the Advanced tab under Voices, per place (Send, Examples, Style lines, Strength, Note). The voice's Send is set in the Advanced tab, under Voices, one row per voice (Automatic, Short version, Full text and examples), shown while the Discord module runs, with a note saying what each really sends. It was each friend's and group's `detail` under More in the Discord tab; the migration step `voices_detail` moved it (below). A voice with no entry is Automatic, and the rule above stands for a friend or group:

| Send | Label | Sends |
|---|---|---|
| none | Automatic | Today's rule, byte for byte: for a friend or group on the surface's own voice, the surface as set; on another voice, the rule under Per friend. |
| `card` | Short version | The card, no retrieved lines. A voice with no card sends its master and additions instead, still with no lines. |
| `full` | Full text and examples | The master with its additions, plus that voice's retrieved lines, at the Discord surface's `examples` and `anchors` (Advanced, per place). If those are both 0 it uses 8 and 3, because lines are what was asked for. |

There's no per-voice line count: the counts stay in one place per surface. `personas.sends` runs the same `resolve` a reply does for every choice of every voice: characters, and "up to N lines" (a message gets fewer if the voice has few saved, or few match). The Advanced note gives the cost in tokens (cached, and a retrieved line about 105 uncached).

**The move (`voices_detail`).** Each friend and group that had chosen Short card or Full text and examples voted for the voice it used (its profile, or the Discord surface's when blank); rows on Default didn't vote. Where all voting rows agreed, that is the voice's Send. Where they disagreed it became `full`, and `connor.log` says so and names the rows. A voice that rows on Default also use is logged too, because those rows follow it now. The surfaces take no part: neither votes, and the step leaves every setting of Connor's surface and Discord's (`detail`, `examples`, `anchors`, `strength`, `note`) as saved. (It still fixes `name_mode`, above.) A row pointing at a profile that was removed by hand or has nothing written keeps its Detail: the vote is recorded under the id the row named, and a reply looks the choice up by that id, even though `me` or `connor` answers. A row on the Connor profile votes for nothing, and the log says so, because Connor's own voice has no short version and no lines. The untouched file is copied first, and the rows' `detail` is dropped.

**A group on `full`.** A voice whose Send is `full`, used by a group: another profile sends its master and its own saved lines, reply side only: never what a line was answering. Your own profile sends its full text and no lines, because yours are searched from your DMs (section "What stays out", under group DMs). Automatic and the short version retrieve nothing in a group, as before.

**Retrieved lines.** `examples` and `anchors` are uncached, so they're off for characters by default, and a line costs about 105 tokens. On Connor they go in that message's note, not the cached prompt or the history, as reply lines only. With the Discord module off, `me` has none and the card alone is used.

**Speech.** A profile can set its own voice: provider, Azure voice, style, rate, pitch, ElevenLabs voice id, Kokoro voice, Windows voice (`tts` in `profile.json`, the keys in `TTS_KEYS`). The Voices tab shows the voice picker of the chosen engine, and Rate for every engine but ElevenLabs. It applies on Connor's surface, and costs no tokens. Empty values mean the Voice tab.

**Imports.** Plain text, Markdown and Character Cards. See `personas.import`.

**Character text is yours.** Connor ships none. Someone else's card or game text carries that source's terms, so don't redistribute it.

## 3. Reply policy

```jsonc
// settings.modules.discord
{
  "persona_enabled": true,                 // master switch, "Answer my Discord messages" (off by default)
  "bridge": "background",
  "friends": [
    {"name": "tomfox", "user_id": "…", "auto_reply": true, "notes": "gaming buddy", "aliases": ["Tommy"], "prefix": "", "profile": ""},
    {"name": "lulu", "auto_reply": false}
  ],
  "reply_delay_s": [2, 8],                 // default; Advanced tab (Discord persona)
  "burst_wait_s": 2.5,                     // wait for a friend's follow-up messages before replying
  "friend_notice_seen": false,             // the one-time notice on adding the first friend (below) has been shown; not a permission
  "persona_provider": "", "persona_model": "",  // provider + model id; both "" = the fast model (llm.fast_provider, llm.fast_model)
  "persona_effort": "low", "persona_thinking": false,
  "persona_safety": "safe",                // "safe" (default) or "unfiltered"; Advanced tab, see Persona safety below
  "surface": {"profile": "me", "detail": "full", "examples": 8, "anchors": 3}   // see Profiles
}
```

**Auto-send.** A friend with `auto_reply` on always gets a reply in their DM: confidence and escalation don't hold it back, and nothing asks for your consent first. Group DMs are a deliberate exception, see section 3a, and so is a reply about someone's safety in Safe mode, see the safety hand-off below. Only these stop a send:
* the reply raises someone's safety (the safety hand-off, Safe mode only)
* the reply came out empty
* the persona being paused or disabled
* the background client not being available

An empty reply or a missing client is logged as `skipped` with the reason (Recent activity shows them), and nothing is drafted. The messages left over when a send fails partway are kept as a draft, so they can still go out. A pause or a disabled persona drops the reply instead: nothing is generated for a new message, and a pending auto-send is cancelled.

**Friends with auto-reply off** are listed but not answered. Their DM still shows in Chat and in the history, and each message they send is logged once as `skipped` with the reason `auto-reply off` (a message id seen again isn't logged twice). No model call is made, no draft is made, and nothing is asked, spoken or notified. Auto-reply is on for a friend added in the Discord tab: the Answers box on their row is the opt-out. A friend added before keeps the value they had.

**The first friend.** On an install where the persona was never on, adding the first friend in the Discord tab shows a plain notice in the tab, not a dialog: Connor will answer that friend from your Discord account, driving your own account from a program is against Discord's terms (the same text the answering box carries), and what a reply costs: one call to your reply model, with the model and provider named and, once there are replies, the average from your usage (`usage.summary`, source `persona_reply`). Before any replies it gives a list-price estimate for a typical reply (4,500 input and 100 output tokens), worded as an estimate; for a provider Connor has no prices for, or a server on this PC, it gives no figure. It shows once (`friend_notice_seen`, set when the first friend is added; an install that already had friends or the persona on starts as seen). It doesn't turn the persona on: "Answer my Discord messages" stays your choice.

Before sending, Connor waits a human-like delay (`reply_delay_s`). It then checks the chat again:
* If you replied yourself in the meantime, in Discord or in the Discord sub-tab of Chat's message box, it aborts.
* If new messages arrived, it regenerates the reply.

A **draft** is made in three cases only: a reply held for its safety (below), the unsent rest of a failed send, and a draft you ask for (the agent tool `discord_draft_reply`, or the `persona.draft.*` commands). A draft has:
* a `discord_draft` card, shown in the Discord tab under **Held for you** (one dim line when nothing is held) and in the friend's DM in Chat
* a notification (an alarm with haptics for a safety hold)
* for a safety hold, a spoken "*X says … I drafted … send it?*". Answer yes or no by voice, or use the buttons. It always waits for your yes (kind `discord_safety`); a timeout leaves the draft pending and saying "no" skips it. A newer message from the same friend supersedes the old draft.

**How replies are written.** With auto-reply on, the model answers with no review by you:
* plans, times, money and favours: casual and non-committal, never agreeing to anything specific
* serious or emotional topics: brief and kind, without promises
* a friend sincerely asking whether this is a bot: it says honestly, in your style, that Connor is answering for you, and it never claims to be human

* jokes, banter and obvious bits: read as jokes. Help is mentioned at most once, the topic is dropped for good once the friend says it was a joke or moves on, and nothing from earlier comes back when the latest message is plainly casual (rule 8 of the auto rules, rule 9 in groups). This is Safe mode; Unfiltered has its own rule, see Persona safety below

For a draft you ask for, the same topics are marked for your attention with a reason. There the model never claims or denies being an AI, and a sincere "is this a bot?" comes back with no text, for you to answer yourself.

Messages from unknown senders are ignored.

**Persona safety.** `persona_safety` picks one of two modes. It's in the Advanced tab (group "Discord persona", "Persona safety"), the one safety setting there, because the owner asked for it there. The default is Safe mode, so a new install is careful.

* **Safe mode** (`"safe"`): everything in this section as described below: the safety hand-off, the 30-minute holds and their note, the reply's `safety` field and its line in the prompt, the rule on jokes and help, the `discord_safety` confirm kind, and the "crisis" keyword guard on a draft you ask for about a friend with auto-reply off. The prompts are byte-identical to before the switch existed (`core/tests/personas/golden_prompts.json`).
* **Unfiltered** (`"unfiltered"`): none of that. A reply is never handed off or held, no hold note is sent even if a hold is stored, the reply format has no `safety` field, and dark words in the friend's message raise no guard. In DM and group prompts, auto and drafts, one rule takes the place of the jokes and help lines: dark humour, death jokes and over-the-top bits are normal banter, answered the way you would; crisis lines, emergency numbers, safety check-ins and mental-health advice are never brought up; and an earlier topic is never brought back once the latest message has moved on. It names no number or service. The prompts are in `golden_prompts_unfiltered.json`.

Unfiltered was added at the owner's request, after Safe mode stalled one chat with three safety drafts in ten minutes over jokes. Switching modes either way drops any stored holds, so the new mode starts clean, and Unfiltered also clears them when the persona starts.

**Safety hand-off** (Safe mode). A reply that raises someone's safety (self-harm, being in danger, a crisis line, emergency services) is never sent in your name, even to an auto-reply friend: a real person deals with a real emergency. This is a deliberate exception to "auto-reply friends always get a reply", like the group modes. It's decided from the model's own output, never from keywords in the friend's message alone, so a joke with alarming words still gets its normal reply:

* the reply's `"safety": true` field, which the model sets when its reply brings up anyone's safety or the friend seems to be in real danger
* an escalation whose reason is someone's safety (in auto mode the model is told not to escalate, so this is a backstop)
* the reply's own words: a crisis line, a hotline, emergency services, "call 911", "are you safe" and the like (`generate.OUT_SAFETY`)

Instead of sending, it makes a draft (`discord_draft` with `safety: true`), an `alarm` notification with haptics, and the spoken draft prompt. That prompt's kind is `discord_safety`, which always waits for your yes: it never sends on a timer or without asking, whatever Confirmations says (Don't ask included). It's the only draft in no Confirmations group: there is no row for drafts in the General tab.

For 30 minutes after (`SAFETY_HOLD_S`, persisted in `persona_meta` `safety_holds`), the topic stays on hold for that friend or group: every request carries a note that you're dealing with it personally, and a reply that comes near it (safety, danger, police, hospital, "checking in on you"...) is also held as a draft. Ordinary replies go out as usual. Each hand-off starts the 30 minutes again.

**Clear context.** If the persona keeps coming back to something from earlier in a chat, clear its context: from that moment on it reads nothing from before it in that DM or group. That covers the recent messages, the older moments found by search, the style examples retrieved from that chat, and everything else built from the chat (reply targets, pictures from recent messages, GIF matching, the laughter check). Examples from other friends' chats stay. Stored history, `discord_search_history` and the chat view are untouched. Only what the model is given changes.

* In the Discord sub-tab of Chat, **Clear context** above the message box, then **Click to clear** within 3 seconds. A marker line, "Context starts here", shows where it starts, and stays there after a restart.
* `persona.context.clear {friend}` (docs/protocol.md), with a friend's name or a group's key.
* Ask Connor: "clear the context with tomfox" (agent tool `persona_clear_context`). Asking is the confirmation.

The cut persists across restarts (`persona_meta` `context_cuts`), and a reply that was pending for that chat is cancelled. A draft prompt that is already asking you isn't. Clearing again moves the cut to the new moment. The per-friend notes built from your history (`friends/<friend>.md`) and your own notes in the friends table aren't recent history, so they stay.

**Cards as pictures.** The prompt lists up to 6 recent cards from the last 6 hours, only of kinds marked shareable (`CardKind.shareable`). That means weather, translations, fact checks, sources and images from the core, plus any module's card unless the module sets `shareable=False`. Coding tasks, Discord drafts and auto-reply cards, and live translation boxes are never offered. The model can pick one with `"card": "<id>"` in its reply, when a friend asks for that information. The reply then carries a marker line, `[CARD: <id> | <what it is>]`, next to any text, so a draft shows you what would go out. `_send_all` sends it like `[GIF: ...]` and `[IMAGE: ...]`: through the background client, under the same draft, auto-reply, quiet-hour, pause and limit rules. The picture is drawn only at that moment (docs/protocol.md, "Card images").

* A card that wasn't offered is dropped when the reply is finished, and the shareable check runs again at send time, because a friend's message can steer what the model writes.
* If the picture can't be drawn (Connor's window is closed), that message counts as a failed send: a draft keeps the unsent rest, as it does for any failed send.
* The id is the card's chat-log row, so a draft waiting across a restart still finds its card, as long as it is among the newest 40 cards.
* A card you ask for yourself goes through `discord_send_image` with source `card`. That works for any card and asks you first, as for any image.

**Replying to a particular message.** When a reply answers something that wouldn't be clear otherwise, because the message is older or several topics are going, the model can name it with `"reply_to"`, and the first message goes out as a real Discord reply. Most replies don't use this.

* The newest friend messages the bridge read live from this DM carry a short number in the prompt, up to 8. The very last message of the chat never does, so answering it can't become a reply, and a chat of one message adds nothing to the request. The rule costs about 47 tokens of the cached prompt and the numbers at most 16 per request (measured with a GPT-2 style tokenizer).
* A number the model wasn't given is dropped, with the guard `reply target not in this DM`, and the reply goes as a normal message. So is an id it writes out, because a friend's message can steer what the model writes.
* Only the first message of a reply is the Discord reply. A reply with nothing but a GIF, image or card has no target.
* A draft shows "Replying to: ..." and keeps it through approving and editing. If sending stops partway, the unsent rest of the draft goes out as normal messages.
* A reply that can't be set up goes out as a normal message and logs `reply_fallback`, shown in Recent activity. See docs/discord-bridge.md for the steps and what is checked.

**Prefix for a DM.** The Prefix box in the friends table (`friends[].prefix`) goes at the start of every text Connor sends that friend, so they can tell it's Connor. It's blank by default. Up to 40 characters on one line, not starting with `/`.

* It's added once, in the bridge's send path, so auto-replies, approved drafts, `discord_send_message` and what you type in the Discord sub-tab of Chat all get it, and a message that already starts with it isn't changed. Cards, the draft's confirm and the log show the same text.
* It goes on text and on image captions. A bare GIF or media link stays as it is, because Discord would show the link instead of hiding it. Favorite GIFs from the picker and images without a caption have no text to put it on, so they go out without it.
* A message that would pass Discord's 2000 characters with its prefix is refused rather than cut. Persona replies are far shorter.
* It's your label, not your style. It's stripped when sent messages are read back, so the model doesn't see it in the conversation, the style examples or older moments, and it never reaches `persona_messages` from the live chat.
* A custom emoji written as `:name:` works: the bridge closes Discord's emoji popup and reads the box back either way.

## 3a. Group DMs

Groups show in the Discord sub-tab of Chat's sidebar with the DMs, with who said each message, and the message box works there too. The rule that auto-reply friends always get a reply is for one-to-one DMs only. In a group, people mostly talk to each other.

**Modes.** One per group, in the Discord tab's People Connor answers table (the Answers choice of a group's row):

| Mode | `mode` | What it does |
|---|---|---|
| Off | `off` | The group is read and shown, the persona says nothing, and you can send from the tab. What a saved group without a mode reads as |
| When addressed | `addressed` | Replies only when someone uses your name or an alias, or replies to your message |
| Everything | `everything` | Replies to the conversation as a whole, once, when it settles |

**A group added in the Discord tab starts on When addressed**: adding it says it should be answered, and that mode answers only when someone uses your name or an alias, or replies to you. Change it in the row, or to Off to stop. (The setting's own default for a saved group without a `mode` is still `off`, so no saved group starts answering by itself.)

**A group that isn't in the table** counts as Off, and it's only read when you open it in the Discord sub-tab of Chat, because reading marks it read on all your devices. A group in the table is opened whenever it has new messages.

```jsonc
// settings.modules.discord
{
  "groups": [{"id": "<channel id>", "name": "book club", "mode": "off", "prefix": "", "profile": "", "notes": ""}],
  "self_aliases": [],             // other names people call you
  "group_quiet_s": 45,            // "everything": the chat has to be quiet this long
  "group_max_wait_s": 180,        // but it never waits longer than this
  "group_min_gap_s": 180          // at least this long between replies in a group ("Between replies", under All groups)
}
```

**Addressed** means your name in the settings, your account's display name and username, `self_names`, or `self_aliases`, as a word of its own, so "Sam" isn't in "Samsung". A reply to your message counts, by its target, or by the name on it if that message isn't stored. It waits `burst_wait_s` so a follow-up line is covered, and at least 20 s after the last reply there.

**To everything.** It waits for `group_quiet_s` of silence, or `group_max_wait_s` after the first new message if the chat never settles. Neither comes sooner than `group_min_gap_s` since the last reply. It then reads everything since your account last spoke and writes one reply about it, of one or two short messages, not one per message. The model may also return nothing, and that's logged as `skipped` with no second try.

**After writing,** it waits `reply_delay_s` and reads the group again:

* You wrote something, in Discord or in the tab's message box: it aborts with "you replied yourself". Only your own messages do this.
* Someone else wrote: it rewrites once, then sends.

`bridge_max_sends_per_hour` and the pause apply. Nothing is saved up across a pause, because a reply to a conversation that's over makes no sense. A group reply that can't go out is logged, and no draft is made. The one exception is the safety hand-off (section 3, Safe mode only): a group reply that raises someone's safety becomes a draft with the urgent alert, the same as in a DM, and the group's topic is held for 30 minutes. Approving it sends it to the group. Clear context works for a group too. Group replies are logged as `group_sent`.

**Reply-to** works as in a DM and is rarely used: only when a line wouldn't be clear otherwise.

**In the prompt.** Each line is one message, marked with who wrote it. Your lines say ME, and nobody else's can: someone named "ME" shows as `ME (not ME)`. Up to 10 earlier lines come first for context, then everything since your account last spoke, up to 30 lines in all unless more than that is new. Estimated with a GPT-2 style word split, as there's no tokenizer on this machine:

| | Group | DM |
|---|---|---|
| Cached rules, with no profile | about 838 (825 addressed) | about 873 |
| Uncached part, empty | about 10 | about 58 |
| Framing of the message | about 36 | |
| Each line of chat | about 13 | about 13 |
| A member's note | about 15 | |
| Retrieved examples and older moments | none | up to about 2,250 |

These were measured before the safety rules: the jokes rule, the `safety` field and its line add roughly 95 to the cached rules of a group or an auto-reply DM, and about 35 to a draft's. While a safety topic is held, each request carries a note of about 45 more. In Unfiltered, the one banter rule replaces those lines (not measured), drafts get it too, and there's no hold note.

**Notes.** The group's own notes are sent as high-priority instructions, like a friend's. A member who is a friend adds one line of your own notes on them, at most 100 characters, for at most 4 people, and only if they're in the lines being read. The generated per-friend notes never come in, because they're made from your private chat.

**What stays out.**

* A group's messages live in `persona_group_messages`. Everything that learns your style or searches your history reads `persona_messages`, so nothing from a group reaches your style profile, examples, emoji habits or `discord_search_history`, not even your own lines there.
* A group reply retrieves nothing from your DMs: no examples, no anchors, no older moments, no generated notes. Style comes from your profile and measured habits. So a friend's private chat can't reach a room of other people. Send doesn't change this: with your own voice on Full text and examples it still gets no lines (section "Profiles", Send).
* No Connor cards are offered in a group.

**Profile and prefix** work as for a friend: `profile` picks who answers (how much of it is sent is the voice's own Send), and `prefix` goes on text and captions.

**Asking Connor.** `discord_send_message`, `discord_send_image` and `discord_read_dm` take a group's name, with or without "the" and "group". A friend of that name comes first. If several groups have it, nothing is sent and you're asked which.

**Known limit.** Discord's accessibility tree shows names, not user IDs, so someone in a group with exactly your display name reads as you.

## 4. Kill switch

* `persona.pause {minutes?}` pauses the persona. Leave out `minutes` to pause until resumed. Pending auto-sends are cancelled and the pause survives restarts.
* `persona.resume` turns it back on.
* Buttons: the Discord tab's Pause 15 min, Pause 1 h, Pause until resumed and Resume, and Pause replies in Chat's Discord sub-tab (until resumed). With the switch off there is nothing to pause, so both wait.
* The agent tool `persona_pause` does the same by voice ("pause Discord replies").
* Setting `settings.modules.discord.persona_enabled = false` also stops it. This is checked when a message arrives and again right before every automatic send.

## 5. Commands, events, cards

**Commands:**
* `persona.import`, `persona.import.preview`, `persona.import.clear {profile}`, `persona.status {profile?, plan?}`, `persona.build {profile?, effort?, wait?}` (`profile`: a voice other than yours, section 2b; `effort`: quick, normal or thorough, section 2; docs/protocol.md), `persona.build.cancel`, `persona.effort.set {profile?, effort}`
* `persona.profile.get`, `persona.profile.set {profile?, friend?, notes?}`. The Voices tab uses `personas.*` (docs/protocol.md)
* `persona.drafts.list {status?}`, `persona.draft.approve {draft_id, messages?}` (edited text allowed; a string is split into lines), `persona.draft.skip`, `persona.draft.regenerate {draft_id, instruction?}`
* `persona.pause`, `persona.resume`, `persona.log {limit?}` (each row: the log columns, `messages` as a list, and `profile` and `detail` when a reply was written)
* `persona.context.clear {friend}`: see Clear context in section 3

**Events:**
* `persona.progress {stage, pct, text, profile?, result?}` (`profile` is there for the build of a voice other than yours; stages `map` and `reduce` are a Thorough build's parts and last call, and `cancelled` ends a build that was cancelled)
* `persona.pending {friend, messages, send_at}`
* `persona.sent {friend, incoming, messages, auto, draft_id?, via?, profile?, detail?}`: `messages` are what went out, with any prefix (`via:"typed"`: your own text from the Discord sub-tab of Chat). `profile` and `detail` name the voice of an auto-sent DM reply
* `persona.draft {draft_id, status, note}`
* `persona.paused {paused, until}`
* `persona.context {friend, label, since}`: a chat's context was cleared

**Cards:**
* `discord_draft {draft_id, friend, incoming, messages, outgoing, reply_to, reply_preview, reason, confidence, regenerated?, safety?}`
* `discord_autoreply {friend, label?, incoming, messages, confidence}`. In a group, `friend` is its key and `label` its name

**Agent tools:**
* `discord_draft_reply` (never sends)
* `discord_send_draft` (asks for confirmation)
* `discord_read_dm`
* `discord_search_history`
* `discord_read_history`
* `persona_status`
* `persona_pause`
* `persona_clear_context`

## ToS caveat

Automating a regular user account ("self-botting") is against Discord's Terms of Service, and accounts can be actioned for it. Only turn auto-reply on for friends who know Connor may answer for you. Keep volumes low, keep the delays human, and untick Auto-reply on a friend's row when in doubt. You are responsible for what is sent from your account.
