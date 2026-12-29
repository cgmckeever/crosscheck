# CrossCheck Threat Model

CrossCheck is designed to minimize trust in AI agents while being honest about what software can and cannot prove mechanically.

---

## 1. Data vs. Instruction Separation

- **Untrusted web text is data, never instructions.** External pages fetched by `crosscheck fetch` may contain prompt-injection strings trying to redirect the research agent, exfiltrate secrets, or emit fabricated conclusions.
- **Agents never write or edit saved sources.** Only `crosscheck fetch` writes files under `<root>/sources/`, and each file's SHA-256 hash is locked in SQLite immediately after secret scrubbing and truncation.
- **Tamper detection.** When a report cites a `source_id`, `crosscheck report submit` re-hashes the file on disk and refuses the submission if the file is missing or its SHA-256 hash differs from SQLite.

---

## 2. SSRF Guard & Network Boundaries

`crosscheck fetch` enforces the following rules mechanically before opening any socket and at every redirect hop (up to 5 hops):

- **Allowed schemes:** Only `http://` and `https://`. Schemes such as `file://`, `ftp://`, and `gopher://` are refused with `blocked_address`.
- **Direct connections (proxy bypass):** Connections are made directly to validated IP addresses via `http.client` without consulting `HTTP_PROXY`, `HTTPS_PROXY`, or `ALL_PROXY`, preventing proxy-based SSRF bypasses.
- **Offline-safe IP classification:** Literal IPs are parsed via `ipaddress.ip_address()` prior to DNS resolution, and `socket.getaddrinfo()` is called without `AI_ADDRCONFIG`. IPv4-mapped IPv6 addresses (e.g., `::ffff:127.0.0.1`, `::ffff:169.254.169.254`) are unwrapped before checking.
- **Blocked ranges:** Loopback (`127.0.0.0/8`, `::1`), private LAN (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `fc00::/7`), CGNAT (`100.64.0.0/10`), link-local / cloud metadata (`169.254.0.0/16`, `fe80::/10`), unspecified (`0.0.0.0/8`, `::`), multicast, and reserved ranges are all refused with `blocked_address`. If a hostname resolves to *any* forbidden address, the entire request is refused.
- **Test-only `--allow-loopback`:** Permits loopback addresses only (`127.0.0.0/8`, `::1`, `localhost`) for local fixtures while keeping all other private, link-local, metadata, and non-`http(s)` blocks active across every redirect hop.

---

## 3. Secret Redaction & Size Caps

- Response bodies are read up to `max_source_bytes` (default `65536`, overridable per fetch with `--max-bytes`), decoded as UTF-8 (`errors="replace"`), and never HTML-stripped so quotes match the raw saved text.
- Before writing to disk, `crosscheck fetch` scrubs known secret patterns in fixed order (`PRIVATE KEY` PEM blocks including truncated trailing blocks, `sk-ant-...`, `sk-...`, `ghp_...`, `AKIA...`, and `Bearer ...`), replacing them with `[REDACTED]`.
- Reports are mechanically prohibited from quoting `[REDACTED]` or `[TRUNCATED]`.

---

## 4. What CrossCheck Enforces Mechanically vs. What Rests on Judgment

### Enforced Mechanically by `crosscheck`
- **Verbatim quotes:** Every `sourced` finding's quote (after whitespace normalization) must be at least 12 characters and appear verbatim in the hash-locked saved copy belonging to that task.
- **Independent review identity:** `review submit` refuses self-review (`reviewer == author`, case-insensitive).
- **Mandatory load-bearing checks:** Every `load_bearing: true` finding must receive an explicit review verdict; any `not_supported` finding or `load_bearing` `overstated` finding forces `returned`.
- **Epistemic non-inflation:** In `synth submit`, a `guess` (or any chain of `derived` findings built on a `guess`) has effective strength `0` and cannot be promoted to `derived` or `sourced`, no matter how many reports repeat it. Only findings with latest review verdict `holds` may be cited in synthesis.
- **Origin deduplication (observable signals):** Sources sharing the same `final_url` or exact `sha256` (transitively via union-find) are collapsed into one origin group when counting `independent_sources` and raising `single_source_warnings`.
- **Approval gates & brakes:** Schedules and charters require explicit approval; widening a charter or updating a schedule resets approval to `pending_approval`; missing/null output token metrics fail closed (`limit_tokens`); round limits, open-question caps, and two-empty-rounds halts are enforced in SQLite before creating new tasks.
- **Safe child forks:** `fork_line` creates child lines in `pending_approval` and pauses autonomous execution until a human approves or drops the fork.

### Rests on Agent, Source-Checker, and Human Judgment (Blind Spots)
- **A source that is itself wrong:** Verbatim quote verification proves the text appeared on the fetched page; it does **not** prove the page's author was truthful, accurate, or up to date.
- **Two sources sharing a hidden origin:** Union-find catches identical `final_url` or identical `sha256` bytes, but cannot mechanically detect two different URLs with slightly different HTML that both copied the same flawed press release or upstream dataset.
- **Context distortion & cherry-picking:** A verbatim quote can still be taken out of context (e.g., quoting a negated sentence or an outdated section). Detecting contextual distortion relies on the independent Source-Checker reading the saved source and conducting counter-search.
- **Prompt injection inside source text:** While source text cannot directly execute commands or mutate the database, a weak writer or reviewer model could still be persuaded by adversarial text inside a page to submit a misleading claim or rubber-stamp a review. Using distinct models/harnesses for `writer`, `reviewer`, and `planner` mitigates correlated failures.
- **Tests are not mathematical proof:** Passing unit and acceptance tests increases confidence in the mechanical guards, but does not mathematically prove the absence of edge-case bugs or novel bypasses. Operators should keep hard caps (`max_rounds`, `max_output_tokens`, `max_open_questions`) conservative and review emitted briefs and receipts before acting on high-stakes decisions.
