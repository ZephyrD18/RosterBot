# Package restructure and second audit — December 25, 2026

Reviewed everything on `restructure-package` since `main`: the split of the single `bot.py` into the `rosterbot` package,
then a per-file review of every module and of the tests. No exploitable issue was found, and the security properties held
throughout: management commands re-check Manage Messages when they run, signup IDs from other channels are rejected,
pinging messages allow only an exact user list or one role (never `@everyone`), the raid-role safety check still blocks
every unsafe permission, and SQL values are always bound.

The restructure turns `bot.py` (3,611 lines when the restructure began) into a short entry file and ten
modules. The clock, database helper, slot table, lock registry and command preamble each now have one home. Dead legacy
code was removed, and old "finished" rosters are retired at startup through the normal cleanup path. No database column
was dropped, and the same 16 slash commands remain.

The separate Physical Ranged and Caster slots described in older sections are now **Ranged 1** and **Ranged 2**. Both
accept Bard, Machinist, Dancer, Black Mage, Summoner, Red Mage and Pictomancer, and saved rosters keep their R1/R2 keys.
Reminders (early, five-minute and `/remindraid`) now ping every standby player, not only those matching an open role,
while a slot is open and the roster is unlocked; a full or locked roster pings only signed players.

A deployment now needs `bot.py`, `requirements.txt` **and the `rosterbot/` folder**. This supersedes the upload steps in
older sections that name only `bot.py` and `requirements.txt`.

| Finding | Change |
| --- | --- |
| discord.py added a second log handler that duplicated lines and ignored `LOG_LEVEL`; a blank or padded value was reported as unknown. | The bot's logging setup is the only one, and the value is trimmed, with blank treated as unset. |
| An early reminder stayed posted if saving its state failed, so it could be sent again. | The sent messages are deleted and the error is raised, as on the five-minute path. |
| Network errors and timeouts during reminder delivery skipped the rollback, and messages that could not be removed were reported as removed or silently forgotten. | These errors now roll back, `/remindraid` asks for manual deletion, and the early reminder logs the leftover IDs. |
| After `/repairraid` moved a roster to a new message, role repair used the old copy under the old lock and could restore a removed player's role. | Role repair takes the new message's lock and reloads the roster first. |
| A failed post edit or repost gave the wrong warning or stopped the repair, and an undeletable old post was not identified. | The repair now asks for channel permissions or returns a warning and continues with roles, and the old message ID is named. |
| A blocked raid-role assignment was not queued, and waiting on another roster counted as a failure that lengthened the backoff. | The assignment is saved for retry, and waiting no longer counts as a failed attempt. |
| Setup did not warn that a non-mentionable notification role would not be pinged without Mention Everyone, and a deleted configured role was reported as a missing name. | Setup now warns, and the deleted-role message asks a manager to choose one with `/raidrole`. |
| Signup and Standby buttons on a roster awaiting cleanup said it was locked, as did Resign, which also checked closure differently from other writes. | All three report pending cleanup first and use the shared closed-roster check. |
| Clicking your own slot said it was taken, and expired job, mount and ready-check menus kept live-looking buttons. | It now says you are already signed up, and expired menus are updated. |
| Commands used unclear "completed roster" and missing-roster wording, `/help` misdescribed reminders, and `/repairraid` could claim a role retry that was never queued. | Messages and help text now match the behavior. |
| Unreachable guards, duplicate checks, a hardcoded slot count, stale comments and repeated lock/unlock code remained. | Removed or merged; the database busy timeout, previously the library default, is now set on every connection. |
| Tests missed failed-send rollback, view shutdown, full or locked roster pings, checks that reminders never mention a role or `@everyone`, manager rechecks, the exact command set, deletion commands and some repair, job and picker behavior. | Tests were added or tightened, stale names fixed, and an expected log line is now captured. |
| A network error while deleting roster posts or old reminders reached the caller instead of being handled like a Discord error. | Both delete paths now handle it: the failure is logged and the message is kept for another attempt. |
| The README did not note the one deferred import or say where files sit in an upload zip. | Both are documented, and the project layout section moved above hosting. |

Rejected, with reasons:

- A bump that cannot refresh the moved roster still deletes the old post: `/repairraid` with a blank ID restores the
  buttons and footer, and keeping the old post would leave two stale ones.
- The second view shutdown after a roster row is deleted stays as cheap cover for any path that skips the first.
- A shared context manager for lock-and-reload would add indirection without removing logic.
- A helper for "delete or mark the row, then stop views" would only wrap explicit two-line pairs that are now each tested.
- The code fence in the `/roster` export is cosmetic, because the reply is private and pings no one.
- The second start-time check in reminder processing stays: the start can pass while the channel is being fetched.
- The hand-built standby entry stays: the shared player helper produces different fields.

Verification: **267 tests pass** on Python 3.14.9 and on Python 3.12.10, where installing from the hashed lock with
`--require-hashes` and `pip check` succeed. Ruff `E9,F,B,ASYNC` passes. `bot.py` stops with a clear error without
`DISCORD_TOKEN` and fails to import without the `rosterbot/` folder, and the package registers exactly 16 commands, all of
which serialize. A copy of the existing database was upgraded twice and loaded with the same number of signup rows.
`bot.py` and the package total 3,604 lines, against 3,611 in the single file when the restructure began.

Remaining: a partly failed `/deleteroster` leaves the roster active until a manager retries or it expires two hours after
its start. A reminder that keeps failing, for example without Send Messages, is retried and logged on every pass until its
window ends. A legacy roster with no server ID, a deleted channel and no start time can keep a role removal waiting,
retried and logged every minute. If a step fails after a signup is saved, the user sees "Something went wrong" although
the change was kept. The two roster repair functions still catch only Discord errors, so a network error there shows the
generic error. Live Discord delivery, rate limits, reconnects and the hosted runtime were not exercised.

---

# Deep audit and fixes — November 2, 2026

Reviewed all of `bot.py` (including the then-uncommitted standby-picker expiry work), every test, dependency metadata, and
git history. No exploitable vulnerability was found. Neither an ordinary member nor a manager from another server can
escalate privileges, ping people who did not opt in, or reach another channel's roster. Commands re-check Manage Messages
when they run, pasted signup IDs from other channels are rejected, and every pinging message lists exact users or one
notification role. The role-safety check blocks every moderation and management permission. SQL values are always bound.
Git history contains no tokens, `.env`, or database files, and OSV listed no advisories for the 13 installed packages.

| Finding | Change |
| --- | --- |
| Only direct dependencies were pinned; sub-dependencies could drift on every host restart, unverified. | `requirements.txt` is now generated from `requirements.in` with exact versions and SHA-256 hashes for every package (Python 3.12–3.14). |
| Failed cleanup and role retries repeated every minute with no backoff. Servers that removed the bot were retried forever with 403s, keeping member IDs. | Retries back off 1, 2, 4… minutes up to six hours; manual commands retry immediately and a new failure restarts the wait. While the connected bot is out of a server, it skips Discord calls for it and deletes that server's rows after a week. |
| The single reminder worker visited past-due cleanup before upcoming reminders, so a stall could push a reminder past its start; such misses were not logged. | Upcoming reminders run first, and a reminder that still misses its start is logged. |
| Job changes still worked on locked rosters, contradicting `/help`. | Locking disables the Job button and rejects open job pickers. Mount Status and ready-check answers stay available. |
| A failed slash-command sync stopped startup. | The failure is logged and startup continues with the previously registered commands. |
| Error-report failures logged only the exception type. | The warning includes the reporting exception, still without a second traceback. |
| An unknown `LOG_LEVEL` crashed at import; a mistyped year (e.g. 9999) created a roster that never expired. | Unknown levels fall back to INFO with a warning; start times more than a year ahead are rejected. |
| `.freebuff/project-id` tool metadata was committed. | Untracked and ignored; the local file is kept. |

Raid creation still attaches the default `FFXIVActiveRoster` role with only Manage Messages. The server confirmed that role
grants no access; it exists only to ping raid participants.

Verification: **224 tests pass** on Python 3.14.9 and 3.12.10 in fresh environments installed from the hashed lock with
`--require-hashes`, and `pip check` passes. Linux `manylinux_2_28_x86_64` wheels for Python 3.12 and 3.14 downloaded and
matched every hash. Offline reproductions confirmed the retry and scheduler findings before the fixes. No live Discord
server, token, or hosted deployment was used.

Remaining: updates to dependencies are now deliberate (edit `requirements.in` and regenerate). A server that removes the bot
while it is offline is detected only after the bot reconnects. discord.py 2.7.1 calls an asyncio function that Python 3.16
plans to remove; Python 3.14 is unaffected.

---

# Standby and cleanup revision — October 26, 2026

Updated the bot to the user's revised signup and cleanup flow:

- Standby now offers multi-select **Tank**, **Healer**, **Melee DPS**, and **Range DPS**. Legacy `DPS` selections expand into both
  DPS categories. Standby saves category preferences without requiring a single job or mount answer; these are chosen after
  claiming a main slot. Standby display and mount totals no longer treat unanswered standby job/mount details as incomplete signups.
- Removed Accept/Decline offers and their callbacks, queue processing, and tests. At five minutes before start, the reminder
  pings only standby players who match an open, claimable slot; a full or locked roster does not recruit standby. Each eligible
  player appears once per delivery, including multi-category preferences. Large lists split within Discord's message/mention limits.
- The final reminder uses static minute wording and no empty-roster fallback or random mount phrase. Its message IDs are saved,
  deleted at start, and retained for retry after Discord failures or restart. Rescheduling deletes old tracked reminders before
  committing the new time. Failed multi-message deliveries roll back and retry rather than silently skipping recipients.
- Reminder timing and role recovery use separate owned background workers. The reminder worker wakes for the nearest raid start;
  slow role recovery cannot block it. Shutdown cancels and awaits both workers, including when one has failed.
- Removed auto-finish, duration controls, and `/finishraid`. Roster posts auto-delete **two hours after the scheduled start**,
  including legacy completed rows. Post deletion precedes marking role cleanup pending; saved membership remains until cleanup
  succeeds. A deleted channel permits cleanup using the saved server ID, while access/transient failures preserve retry state.
- Existing unused duration/offer columns are preserved in old databases. Known retired offer-post IDs migrate into tracked
  cleanup, and the retired offer queue clears. Fresh databases omit those unused fields. No dependency changes were needed.

Verification: **188 tests pass on Python 3.14.9 and Python 3.12**, including standby matching, full-roster suppression, precise
wakeup, restart deletion, partial send rollback, rescheduling, two-hour cleanup, and background-worker isolation/shutdown.
Ruff `E9,F,B,ASYNC`, `pip check`, whitespace checks, Python 3.12 syntax parsing, and serialization of all **16 slash commands** pass.
The existing local database passed a read-only integrity check and retained its original checksum. No live Discord operations
or hosting-panel changes were performed.

Old final reminders created before message-ID tracking cannot be identified safely from the database; those may need one-time
manual deletion. Earlier long-window reminders remain visible. Discord outages/permission failures can delay cleanup, and a crash
between delivery and saving its acknowledgment can still duplicate a notification. Dedicated signup roles remain required.

The dated review below records the previous implementation; its auto-finish and standby-offer behavior is superseded by this revision.

---

# Follow-up review — October 25, 2026

Reviewed the complete bot, all tests, dependency metadata, and run/deployment instructions starting from commit `7c00410`.
The user authorized fixes and a newer Python runtime during the review. Changes are local; the hosted bot was not redeployed.

## Implemented product update

After the review, the user authorized the functionality and UI improvements and requested clickable job choices.

- Role selection now opens a filtered job menu, followed by clickable mount Yes/No buttons. Main Tank and Off Tank offer the
  four tank jobs, both healer slots offer four healers, melee slots offer six melee jobs, Physical Ranged offers three jobs,
  and Caster offers four. The 21 standard raid jobs were checked against the official
  [FFXIV job guide](https://na.finalfantasyxiv.com/jobguide/battle/). Limited jobs are excluded from this composition.
  Jobs and mount answers survive restart and compatible slot moves; stale or other-user pickers cannot alter a signup.
- New raids use one interactive blue-and-gold card with occupancy, jobs, mount Need/Have/Unanswered totals, duration, and
  readiness. Legacy second roster posts consolidate only after the main card updates successfully. Completed cards are read-only.
- `/editraid` preserves players while changing details or rescheduling. Rescheduling resets reminders/readiness and announces
  the change once. A duration edit cannot silently move the finish time into the past.
- Standby offers use persistent, owner-bound Accept/Decline buttons with a five-minute window. Acceptance rechecks the open
  slot, eligibility, offer token, current membership, lock, and completion state. Declines/timeouts advance the queue without
  repeatedly pinging exhausted candidates. Draft standby choices now show selection state and use “Clear selections.”
- `/readycheck` collects Ready / Running late / Cannot attend through the card. Older check generations and departed players
  cannot change current answers. `/finishraid` closes early; automatic finish uses the chosen duration and keeps the completed
  card. New raids default to three hours; migrated raids retain their earlier two-hour duration.
- Failed role updates now persist independently of active rosters, including resignation, clearing, and role changes.
  Retries recompute current active membership, preserve roles still needed by other raids, and retain both role IDs after a
  failed role change. A durable completion flag covers interruption between marking a raid completed and queuing cleanup.
- `/repairraid` recreates missing cards and retries roles. Canonical-card replacement and `/bumproster` migrate the message ID
  under old/new roster locks, roll back untracked posts on save failure, and refresh announcement links without pinging anyone.
  Failed or forbidden edits do not silently create duplicate cards. Completed-state guards prevent later reassignment or reopening.

Final validation: **175 tests pass on Python 3.14.9 and Python 3.12**; Ruff `E9,F,B,ASYNC`, `pip check`, and whitespace checks
pass. All **17 slash commands** serialize, and all **16 Python source/test files** parse using Python 3.12 syntax rules.
A read-only backup of the existing production database migrated successfully in a disposable directory, preserving every row
and original field. Its original file checksum remained unchanged. No token, live Discord server, or hosted deployment was used.
Dependencies did not change during this feature update. Runtime files, development tools, and test outputs remain outside releases.

The security review and its original 113-test checkpoint follow below; the final product update supersedes its earlier
recommendations for role retry, post repair, and automatic deletion.

## Confirmed findings and fixes

| Severity | Trigger and impact | Change |
| --- | --- | --- |
| High, conditional | A signup role can have no dangerous server permissions but grant moderation through channel overrides. Any member claiming a raid slot could receive those permissions. | Assignment now checks dangerous allow bits in all cached guild channel overrides. Ordinary private raid-channel access remains permitted. Removal also rejects roles that have become privileged and tells a manager to review them. |
| Medium | An organizer with Manage Messages but without Mention Everyone could delegate a nonmentionable announcement-role ping through the bot. | Validate explicit and default notification roles before posting or saving anything. Nonmentionable roles require the caller's channel Mention Everyone permission; `@everyone` is rejected. |
| Medium | If a configured role was deleted, name fallback could assign or remove a different role with the same name. | Saved role IDs resolve strictly by ID. Only legacy rosters without an ID retain name lookup. |
| Medium | Reminders preferred the shared signup role, notifying players from unrelated rosters and other role holders. | Manual and automatic reminders explicitly mention only that roster's signed players. Role and everyone mentions remain disabled. |
| Medium | The scheduler captured one timestamp before processing every roster and waiting on locks/Discord. An offline reproduction sent a final reminder six minutes after start. | Refresh time per roster, after acquiring its lock/loading state, and after channel resolution. Choose the current reminder window and suppress sends after start. |
| Medium | Pending role cleanup required the original channel. Deleting that channel could leave signup roles permanently assigned even while the bot still belonged to the server. | Persist `guild_id`, migrate existing schemas, backfill cached/resolved legacy channels, and resolve the server independently for pending cleanup. A confirmed channel 404 allows expired-roster cleanup; transient errors and access denials preserve active state for retry. |
| Low | `/bumproster` could resolve a roster just before deletion, then post after cleanup became pending. The subsequent rejected save did not roll the new message back. | Check pending state while holding the raid lock and roll back a newly created post on either a database error or rejected save. |
| Low | Signup, resign, standby, mount, lock/unlock, clear, and role-change paths discarded public-message refresh failures and reported unqualified success. | Preserve successful saved changes and explicitly warn when the public posts could not be refreshed. |

The eight-player signup copy now says “8-player raid.” Help and permission documentation reflect roster-specific reminders.
Removed a redundant reminder-text wrapper and unused channel parameters. The bot's documented permissions no longer include
Manage Messages or Read Message History, since it edits/deletes its own posts by known IDs. Thread posting and nonmentionable
announcement roles have separate documented permission requirements.

Discord's [permission documentation](https://github.com/discord/discord-api-docs/blob/main/developers/topics/permissions.mdx)
supports the distinction between server permissions and channel overrides. All permission and failure reproductions used mocks;
no server roles or messages were changed.

## Runtime and dependencies

- Installed the official full Windows x64 **Python 3.14.9** runtime independently under `%LOCALAPPDATA%\Programs\Python\Python3149`.
  Verified the downloaded archive against SHA-256 from Python's HTTPS runtime index. No shared Python installation, PATH,
  registration, or global package environment was changed. The [release includes security maintenance](https://www.python.org/downloads/release/python-3149/).
- Created `%LOCALAPPDATA%\RosterBot\venv-3.14` for runtime dependencies only. Development lint tooling remains in the existing
  separate audit environment. Neither runtime, dependencies, nor development tools were copied into this repository.
- Kept `discord.py 2.7.1`, `aiosqlite 0.22.1`, and patched `aiohttp 3.14.5`; upgraded compatible `multidict` to `7.2.1`.
  Pinned `audioop-lts 0.2.2` conditionally for Python 3.13+, as required by discord.py. Sources and licenses are in the README.
- All requirements installed from wheels on Windows/Python 3.14.9, and `pip check` passed. Pip is `26.2.2` in both isolated environments.
  Python 3.15 was not validated; 3.14.9 is the tested deployment target.
- Queried OSV for all 12 installed runtime dependencies plus pip: **no known matching advisories returned**. This is a
  point-in-time database result, not proof of absence of vulnerabilities. Runtime provenance and dependency results are saved
  under `%LOCALAPPDATA%\RosterBot\verification`, outside source and release artifacts.

## Verification

- **113 tests passed** on Python 3.14.9 and on the existing Python 3.12 audit environment using the updated requirements.
  The previous suite had 87 tests. New regressions cover channel overrides, ping authorization, strict role IDs, scheduler delays,
  missing-channel cleanup, legacy server-ID backfill, bump rollback, and refresh-failure reporting.
- Ruff `E9,F,B,ASYNC`, `git diff --check`, and dependency consistency checks passed. Reviewed the final changes independently
  for redundant logic and regressions; kept the runtime changes within existing bot responsibilities.
- Serialized all **13 slash commands** on Python 3.14.9. Guilds remains the only Gateway intent, and default mentions remain disabled.
- Parsed all 11 Python source/test files with Python 3.12 syntax rules. High-confidence token-pattern scanning found no matches
  in current project source/configuration; this was not a full historical or provider-side secret audit.
- Opened the existing production database read-only: SQLite `quick_check` returned `ok`, and its file checksum remained unchanged.
  Schema migrations and persistence tests used disposable databases. A lifecycle fixture was updated to mock the new backfill
  call after an initial read query encountered the old schema; that query did not migrate or write the production database.

The hosted environment, live Discord delivery, permissions, reconnects, and rate limiting were not exercised. Public hosting
documentation confirms dependency installation from `requirements.txt`, but available runtime images in the account were not inspected.
Back up the deployment database with the bot stopped, upload only `bot.py` and `requirements.txt`, retain the database, install
requirements, select a supported patched Python runtime, and restart to apply these changes. No release package was generated.

## Remaining constraints

- Use a **dedicated, disposable signup role** owned operationally by this bot. There is no durable record of whether a member
  already held a safe role before signup, so final cleanup removes that role too. Supporting general-purpose roles safely needs
  ownership tracking shared across all rosters, rather than a per-roster flag.
- Failed role updates retry automatically; persistent permission problems still require a manager to correct the server configuration.
- Missing public posts require `/repairraid`; the scheduler does not automatically recreate missing cards.
- An old roster whose channel vanished before its server ID could be learned may still need manual cleanup. If the bot loses
  server access entirely, it cannot remove server roles; saved pending cleanup remains for a later attempt.
- Reminder delivery and its database acknowledgment are separate operations; a crash between them can duplicate a ping.
  Discord may delay an already-issued send internally after the last local clock check.
- Run one bot instance per database. The roster and role locks do not coordinate multiple processes.
- Automatic finishing retains completed cards and their player data until an organizer explicitly deletes them.

## Further ideas

Reusable event-goal/composition templates, a manager raid selector, and optional original branding artwork remain possible
follow-ups. The accepted editing, standby, repair, readiness, finishing, job, and roster-card improvements are implemented above.

---

# Previous code audit — October 24, 2026

Reviewed `bot.py`, the existing tests, dependency metadata, and deployment configuration.
Implemented the following fixes; the production database was inspected read-only and was not migrated or changed.

| Area | Findings and changes |
| --- | --- |
| Role authorization | `/raidrole` now requires Manage Messages and Manage Roles, respects the caller's role hierarchy, and rejects privileged signup roles. Default and legacy roles receive the same safety check when assigned. |
| Shared roles | Leaving, clearing, changing, or deleting a raid preserves roles needed by another roster. Member/role locks serialize cross-raid operations, and duplicate role names are resolved by effective ID. |
| Concurrent changes | Setup holds the raid lock through persistence and button activation. Stale standby pickers respect locked rosters. Deletion marks saved membership as pending cleanup before checking shared-role removal. |
| Discord failures | Role assignment and member lookup failures produce explicit warnings. Partial post deletion keeps the saved roster for another attempt. Failed role cleanup after deletion retains the roster and retries each minute, including after restart. Pending rows cannot be overwritten by stale roster saves. Database failures during setup roll back unsaved posts. |
| Discord traffic | Known message IDs use partial messages, removing the GET before each edit/delete. Only the guilds Gateway intent is enabled; notification recipients are explicit. |
| Database work | Latest-channel lookup uses one indexed query. Scheduled lookup uses an index and excludes distant raids. Idle scheduler entries avoid extra reads, writes, and channel requests. Named rows replace repeated positional projections and retired-field reads. |
| Lifecycle | Startup setup runs once, persistent views stop when their raids are deleted, unused locks are reclaimed, and shutdown cancels and awaits the scheduler before closing Discord. |
| Reminders | Final reminders suppress stale automatic reminders. Relative timestamps reflect the actual scheduled time after delays. One raid's failure does not prevent others from being processed. |
| Input and rendering | Reproduced the original parser moving `10/24` to next year at a UTC date boundary. Yearless dates now always use the current Pacific year; past schedules return an error. `today` is supported and Pacific time is explicit in command descriptions. Tests cover a raid five minutes away while UTC is on the following day. Fixed leap-day parsing, skipped/repeated DST hours, malformed saved values, oversized lines, and embed field bounds. Message IDs are validated before SQLite binding. |
| Standby and mounts | Standby toggles and Clear edit a private draft; Confirm alone commits it, preserving the mount answer. Abandoned pickers leave saved entries unchanged. A persistent Mount Status button reopens or corrects an answer, including on locked rosters. |
| Maintenance | Removed redundant checks and unused roster metadata; shared the deletion command handler while retaining both command names. Corrected help for presets, role permissions, confirmation, and cleanup. Added searchable sections and environment/dependency instructions. No third-party implementation was added to project source. |

The existing environment contained `aiohttp 3.13.5` and `multidict 6.7.1`, which matched published advisories.
`requirements.txt` now pins `aiohttp 3.14.5` and `multidict 6.9.1`, alongside the existing Discord and SQLite libraries.
Examples of the upstream advisories: [aiohttp WebSocket memory limits](https://github.com/aio-libs/aiohttp/security/advisories/GHSA-xcgm-r5h9-7989)
and [multidict reference leak](https://github.com/aio-libs/multidict/security/advisories/GHSA-54p9-h82j-f925).

Verification used an isolated Windows Python 3.12 environment outside the project and shared Python installations:

- All 87 unit and regression tests passed, including temporary-database migrations, concurrency, rollback, permissions, date boundaries, standby drafts, mount edits, and cleanup recovery after restart. The original suite contained 13 tests.
- Ruff checks `E9,F,B,ASYNC`, `pip check`, and `git diff --check` passed.
- Python 3.12 syntax parsing and serialization of all 13 slash commands passed.
- SQLite query plans confirmed both lookup indexes are used. The production database's read-only quick integrity check returned `ok`.
- An OSV query for the 12 installed runtime packages in the patched environment returned no known matching advisories. This is a point-in-time database check, not a guarantee against vulnerabilities.

Run the bot as a single instance against its SQLite database; its locks coordinate tasks within one process.
Install the updated requirements before restarting or redeploying. Dependency sources, licenses, and installation commands are in `README.md`.

Live Discord permissions, notification delivery, rate limits, reconnect behavior, and the hosted deployment were not exercised.
Tests use mocked Discord operations; no token was used and no server messages or roles were changed.
The timezone helpers implement US rules in effect since 2007. Role-removal failures during resigning or clearing an active roster are reported for manual correction; durable background retry applies to deletion cleanup.
Applying these source changes requires updating and restarting or redeploying the running bot. Previously saved wrong-year raids are not automatically rescheduled.
Reminder delivery and its database acknowledgment are separate operations, so a crash between them can still produce a duplicate notification.
No production load benchmark was run; performance improvements are supported by request counts, scheduler assertions, and query plans.

Hosting configuration now targets bot-hosting.net. Removed the unused buildpack runtime selector and deployment/startup files.
The Python bot already uses the host's supported environment variables and dependency installation, so no runtime adapter or new dependency was needed.
The README documents the entry file, minimal upload files, and database-preserving GitHub sync settings from the official hosting guides.
