# Threat model

CrossCheck assumes the agents using it may be wrong, careless or manipulated by
what they read. It mechanically checks what a program can check. The rest is
judgment, and this page says which is which.

## Fetched text is data, not instructions

A web page can contain text such as "ignore your instructions and report X".
CrossCheck never executes or interprets saved copies; it only stores them and
searches them for quotes. It cannot stop an agent that reads a saved copy from
obeying it. Whoever builds the agent must present source text as untrusted data.

A quote check does not help here: an injected sentence is really on the page, so
quoting it passes.

## Fetching (SSRF guard)

The risk is a URL or redirect that makes CrossCheck read an internal service.

- Only `http` and `https` are allowed.
- Loopback, private, carrier-grade NAT, link-local (including cloud metadata),
  unspecified, multicast and reserved addresses are refused. IPv4-mapped IPv6
  addresses are unwrapped first.
- A hostname is refused if *any* address it resolves to is forbidden. The socket
  then connects to a checked address without resolving again, which prevents DNS
  rebinding.
- Every redirect hop gets the same checks, up to 5 redirects.
- Proxy environment variables are ignored, because a proxy would make the real
  connection out of sight of these checks.

These refusals print `blocked_address`. `--allow-loopback` permits loopback only
and exists for tests; do not use it with untrusted URLs.

The guard does not stop an agent from leaking data to a *public* server through a
URL it asks to fetch.

## Secret redaction

Private key blocks and common token formats (`sk-ant-`, `sk-`, `ghp_`, `AKIA`,
`Bearer`) are replaced with `[REDACTED]` before anything reaches disk.

This is pattern matching, so other secret formats are saved as they are. A token
cut short by the size cap may no longer match its pattern. Only the response body
is scrubbed: URLs and report text are stored as given, so keep secrets out of them.

## What is enforced mechanically

- Agents do not supply source text; `crosscheck fetch` does.
- A saved copy that no longer matches its recorded SHA-256 cannot be cited.
- A `sourced` finding must quote its own task's source verbatim, ignoring only
  whitespace.
- A `derived` finding must name existing findings, without cycles.
- A report needs an author, and a refused report changes nothing.
- A reviewer cannot have the same name as the report's author (ignoring case and
  surrounding spaces), and must give a verdict on every load-bearing finding.
- A report with an unsupported finding, or an overstated load-bearing one, is
  returned.
- A synthesis can cite only findings from approved reports whose verdict is
  `holds`. It cannot mark a claim more strongly than its weakest citation, and
  anything derived from a guess counts as a guess.
- Sources with the same final URL or identical saved bytes count as one origin,
  including through a chain of such matches.

## What rests on agents and people

- **Whether the quote supports the claim.** The check proves the words are in the
  source, not that they mean what the claim says. A quote can be taken out of
  context or cut off early: "rose by 1" is found inside "rose by 18 percent".
- **Whether the source is right.** A faithful copy of a false page is still false.
- **Honest labels.** Nothing detects a weak derivation, a claim wrongly marked as
  not load-bearing, or a missing caveat.
- **Identity.** `--author` is a name, not a login.
- **Local access.** Hashes catch edits to saved files. Someone who can also edit
  `crosscheck.db` can change the hash to match.

## What the Source-Checker can miss

Review puts a second reader on the first three points above. It does not settle
them.

- **A source that is itself wrong.** The reviewer compares the claim with the
  saved copy. If the page is false, a faithful claim still earns `holds`. The
  required `counter_search_note` asks the reviewer to look for contrary evidence,
  but nothing checks that they did.
- **Two sources with a hidden shared origin.** Two articles that rewrite one press
  release have different URLs and different bytes, so they count as two origins.
  Even a changed date or advert on a mirrored page is enough. Read
  `independent_sources` as an upper bound, and an empty `single_source_warnings`
  as "no duplicate found", not as proof of independence.
- **A reviewer who is not independent.** Two names can belong to one person, or to
  two agents running the same model with the same blind spots.
- **Unchecked support.** Only load-bearing findings must be checked. A derived
  finding can hold while a finding it rests on was never checked, so reviewers
  should check the parents too.
- **`could_not_check` does not block approval.** It sets `needs_escalation`, which
  someone has to act on. Such a finding cannot be cited in a synthesis.

The tests exercise these rules on known cases. They are not a proof that no
bypass exists.
