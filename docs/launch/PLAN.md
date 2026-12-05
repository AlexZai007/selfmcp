# Launch plan: first users and stars

Nothing here has been posted or submitted. Every post goes out from the owner's own accounts
after his explicit go-ahead. Requirements checked 2026-12-05; sources are linked in the files.

Drafts: [PITCH.md](PITCH.md) (positioning, topics) · [show-hn.md](show-hn.md) ·
[reddit.md](reddit.md) · [x-thread.md](x-thread.md) · [product-hunt.md](product-hunt.md) ·
[habr-outline.md](habr-outline.md) · [directories.md](directories.md) (registry, Glama,
awesome lists) · [CHECKLIST.md](CHECKLIST.md) (blockers).

## Ground rules

- **Write posts in your own words.** r/mcp bans "AI slop", r/LocalLLaMA bans mostly
  AI-written text, Habr bans neural-network text, awesome-selfhosted bans LLM-made PRs. The
  drafts are notes, not copy-paste.
- **Never ask for upvotes** (HN, Product Hunt, Reddit all punish it). Ask for feedback.
- **Be there.** Every launch day needs 4-6 hours of answering comments; that is where stars come from.
- **Honest alpha.** Say what is not verified before someone else does.

## What brings stars, by expected effect

| Venue | Requirements | Best time (UTC) | Expected effect | Steps |
|---|---|---|---|---|
| **Hacker News, Show HN** | something people can try; no vote rings; title starts `Show HN:` | Sunday 12:00-14:00, or Monday ~00:00 | biggest single spike: ~10 % of Show HN posts reach 50+ points; a front-page day means hundreds of stars, a miss means ~0 | [show-hn.md](show-hn.md) |
| **punkpeye/awesome-mcp-servers** | listed on Glama first (badge checked), Aggregators section, emoji legend | any | slow but steady stars for months; review can take weeks | Glama → PR, [directories.md](directories.md) |
| **r/ClaudeAI** | karma > 100; say how Claude helped; free to try; flair | Tue-Thu 13:00-15:00 | the best-fit audience; tens of stars on a good post | [reddit.md](reddit.md) |
| **r/mcp** | disclose authorship; Showcase flair; no waitlists | Tue-Thu 13:00-15:00 | technical feedback, tens of stars | [reddit.md](reddit.md) |
| **Official MCP Registry** | a published PyPI package or OCI image with the ownership marker | any | little direct traffic, but PulseMCP, VS Code / GitHub MCP lists and other aggregators pull from it | [directories.md](directories.md) |
| **Habr** | own technical article (sandbox for new accounts); no AI text; ads only once in «Я пиарюсь» | weekday morning Moscow | the Russian-speaking audience; strong if it passes the sandbox to the front page | [habr-outline.md](habr-outline.md) |
| **X thread** | video in the first tweet | Tue-Thu 14:00-16:00 | low without an audience; useful as a link to share | [x-thread.md](x-thread.md) |
| **Glama** | GitHub sign-in with write access, `glama.json`, a reproducible Docker build | any | moderate; mainly the key to punkpeye | [directories.md](directories.md) |
| **mcpservers.org** (wong2's list) | form; free review ~2 weeks | any | small, SEO | [directories.md](directories.md) |
| **mcp.so** | free: comment in chatmcp/mcp-directory issue #1 (the form is $39) | any | small, SEO | [directories.md](directories.md) |
| **Claude Discord + Anthropic "Submit your build" form** | showcase channel; the official MCP Discord forbids marketing, skip it | any | small; the form is a long shot with large reach | [directories.md](directories.md) |
| **dev.to** | ≤ 4 tags: `mcp`, `python`, `selfhosted`, `opensource` | Tue-Wed US morning | small now, long tail in search | reuse the Habr structure in English |
| **r/selfhosted** | under 3 months old → only the weekly New Project Megathread (Thursdays); "production ready and documented" | Thursday | small for alpha; ask again after a release | [reddit.md](reddit.md) |
| **Product Hunt** | maker account; tagline ≤ 60, description ≤ 260 | 08:00 (00:01 PT) | tens of upvotes for an alpha dev tool; do it after a release | [product-hunt.md](product-hunt.md) |
| **r/LocalLLaMA** | ≤ 1/10 self-promo; must be about LLMs | — | only with a tested local-model story | [reddit.md](reddit.md) |
| **awesome-selfhosted** | first tagged release > 4 months old | ~4 months after v0.1.0 | steady, high-quality traffic later | [directories.md](directories.md) |
| Smithery, PulseMCP, appcypher's list | Smithery closed self-serve (2026-10-31), PulseMCP imports from the registry, appcypher archived | — | skip | — |

## 7-day plan

Day 0 is the day the repository becomes public. Best case: release `v0.1.0` on PyPI before day 1;
if that slips, do days 1-4 anyway and move Show HN until people can install without a checkout.

| Day | Morning | Afternoon / evening (UTC) |
|---|---|---|
| **Before day 0** | Fix the CHECKLIST blockers: green CI, tag `v0.1.0`, publish to PyPI + images, enable Discussions | Set description, topics, social preview |
| **0 (Sat 5 Dec)** | Make public; enable private vulnerability reporting and branch protection | Re-run the scans (CHECKLIST row 22); ask 3-5 people you know to *try* it and file issues (not to star) |
| **1 (Sun 6 Dec)** | Claim on Glama, check the build; submit to mcpservers.org; comment on mcp.so issue #1 | If the package is published: `mcp-publisher publish` to the official registry |
| **2 (Mon 7 Dec)** | Fix whatever the first testers hit | Glama badge in README → PR to punkpeye/awesome-mcp-servers |
| **3 (Tue 8 Dec)** | — | **r/mcp** post, 13:00-15:00; answer comments all evening |
| **4 (Wed 9 Dec)** | — | **r/ClaudeAI** post, 13:00-15:00 (if karma > 100); X thread with the video at 15:00 |
| **5 (Thu 10 Dec)** | Comment in the r/selfhosted New Project Megathread | dev.to article; Claude Discord showcase; Anthropic "Submit your build" form |
| **6 (Fri 11 Dec)** | Habr article to the sandbox (review takes days) | Prepare Show HN: answers to the obvious questions (security, AGPL, telemetry, why not Docker MCP Toolkit) |
| **7-8 (Sun 13 Dec)** | **Show HN, 12:00-14:00 UTC**; stay online the whole day | Russian Telegram channels: write to authors with the Habr link once it is live |
| Later | Product Hunt after the first real release; awesome-selfhosted ~4 months after `v0.1.0`; r/LocalLLaMA after a local-model test | |

Show HN is deliberately last in the week: by then the first issues from Reddit are fixed, the
README answers the common questions, and the repo already has some stars and activity, which
HN readers check.

## Measure

Once a day: stars (`gh api repos/AlexZai007/selfmcp -q .stargazers_count`), Insights → Traffic
→ referrers, new issues. Note per venue: date, link, stars before / after 24 h. Drop what brings
nothing.
