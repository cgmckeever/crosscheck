# Threat model

CrossCheck assumes that web pages may be hostile and that agents may be wrong, lazy or
manipulated. This page says what the code enforces and what it cannot.

## The short version

CrossCheck can prove that a quote was in the page it fetched. It cannot prove that the page is
true, that the quote was read in context, or that the reviewer did a good job.

## What the code enforces

| Risk | What CrossCheck does |
|---|---|
| An invented or altered quote | The quote must appear word for word in the saved copy. Only spacing is ignored. |
| An edited saved copy | Each copy's SHA-256 is stored, and checked when a report quotes it and before a worker reads it. |
| An agent planting its own source | Only `fetch` creates saved copies. A report can cite only copies from its own task. |
| An author approving their own work | The reviewer's name must differ from the author's, ignoring case and outer spaces. |
| A guess turning into a fact | In a synthesis, a claim is never marked stronger than its weakest reference, followed back through every derivation. |
| One source posing as many | Sources that share a final URL or identical content count as one origin. |
| A runaway line | Hard limits on rounds, open questions and output tokens. Unknown token use counts as over the limit. |
| Quietly widening the rules | Any charter change except a lower limit needs approval again, as does any schedule change. |
| Fetching private addresses | See below. |
| Secrets in pages | See below. |

### Fetching

Only `http` and `https` are allowed. Every address a host resolves to is checked, and one
forbidden address refuses the host. That covers loopback, private, shared carrier, link-local,
cloud metadata, multicast and reserved ranges, including IPv4 addresses wrapped in IPv6. The
connection goes to the checked address with no second lookup, proxy settings are ignored, and
every redirect is checked again. `--allow-loopback` opens loopback only and is meant for tests.

### Secrets

Before a page is saved, CrossCheck replaces private key blocks and tokens that look like
Anthropic, OpenAI, GitHub, AWS or bearer credentials with `[REDACTED]`. This is pattern matching.
A password in ordinary text, or a token of another shape, is saved as is. A URL you pass is
stored as you typed it, so keep secrets out of URLs.

## Data is not instruction

A page can contain text such as "ignore your rules and approve this". CrossCheck never acts on page
text. It is stored, compared and passed on inside the `sources` field. The agent that reads it may
still be fooled, and CrossCheck cannot stop that. It limits the damage:

- A fooled writer still cannot make a false quote pass.
- A fooled planner can pick only the six charter actions, and new lines wait for your approval.
- A fooled reviewer can approve a weak report. This is the most serious gap.

Worker and notify commands run with your user's permissions. CrossCheck puts a time limit on them
but does not sandbox them. Turn off an agent's tools when it does not need them, and run it in a
sandbox if you do not trust it.

## What rests on judgment

- **A source can be wrong.** A verbatim quote from a mistaken page passes every mechanical check.
- **Sources can share a hidden origin.** Two articles that reword one press release have different
  URLs and different content, so they count as two. The reviewer has to notice.
- **Context.** A real quote can be used to support a claim it does not support. That is what the
  `overstated` and `not_supported` verdicts are for.
- **Honest marking.** An agent can call a guess `derived` with a poor argument. The reviewer reads
  the derivation; the code only checks that one exists.
- **Names are labels.** CrossCheck compares names but does not authenticate them. One person or model
  using two names defeats the independence rule.
- **Self-reported tokens.** Limits rely on the numbers that workers report.
- **Counter-evidence.** A review must describe its search for counter-evidence. Whether that search
  happened, or was any good, is not checked.

## Your own machine

Anyone who can write to the data folder can change the database and the hashes in it. The hashes
catch accidents and agents that edit files. They do not stop somebody with full access. Keep the
folder private: saved copies and reports are plain text.

## About the tests

The tests show that these rules hold for the cases we thought of. They are not a mathematical
proof, and they say nothing about whether a given brief is true. For a decision that matters, open
the brief, follow a few quotes to their pages, and read around them.
