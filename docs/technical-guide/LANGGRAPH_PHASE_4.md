# External Tool Gateway

Both executors, the existing research and market APIs, and background calendar refresh use the shared provider boundary. The legacy executor remains the default. Agent calls are scoped by role or legacy tool name. Synthesis and final formatting receive no external capabilities.

| Operation | Outbound data |
| --- | --- |
| Exa search | An approved public topic and bounded search options. MCP is pinned to the Exa endpoint, read-only search tool and argument-free discovery needed by the SDK. A configured Exa key is added by its adapter as an authorization header. |
| Public article or RSS | A discovered source URL or explicitly configured feed URL. The gateway strips unapproved query fields, checks robots and reuse directives, and revalidates redirects. It resolves each connection, rejects private and special-use DNS results, and connects to a checked address while retaining normal HTTPS hostname verification. |
| Calendar and economic series | Fixed public Fed, BEA, BLS and FRED endpoints and validated parameters. A configured BLS contact is sent only to the BLS calendar endpoint. |
| Polymarket | An approved public topic, a fixed calendar-derived topic, or an outcome identifier for price history. |
| Yahoo | A validated public quote symbol and bounded chart fields. The guarded SDK transport drops cookies and crumbs, disallows redirects and keeps transaction values and account information out of the request. Quote requests can reveal interest in the requested ticker to Yahoo. |
| Ollama | Application-local model requests use a literal loopback origin with redirects and ambient HTTP proxies disabled. Run a local Ollama instance and local models for private analysis. |

Explicit public search topics can contain ordinary punctuation, public ISO dates, technical names, and topics outside finance. For mixed prompts the backend isolates an approved public clause. If public and private details cannot be separated, the external operation is rejected. A tool-enabled model can propose an exact public topic or a rewrite already validated from an isolated expansion. External text and previous turns cannot authorize a tool call or originate new search terms. Fetched text enters tool-disabled analysis and retains its source attribution.

The gateway rejects identifiable account, credential, contact and financial patterns, including common encoded forms. Classifications and endpoint schemas keep structured local data out before text inspection. Free-form text can still be ambiguous. If a clause contains both, enter the public search topic separately.

The built-in public fetch replaces the previous MCP Fetch subprocess so the application controls address checks at connection time. Exa still uses MCP for search. Sites with access restrictions or unsupported content can return an excerpt-only result. Existing conversation snapshots retain their original source labels.
