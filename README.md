# CostCap

A hard budget cap for your AI API spending. One Python file, zero
dependencies, local-only, no telemetry.

Agent loops and runaway scripts can burn serious money before you notice.
CostCap sits between your tools and the provider, meters every request,
and **blocks requests before spending** once your daily or monthly cap
is reached.

## How it works

```
your tool -> http://127.0.0.1:20130/v1 (CostCap) -> provider API
```

- OpenAI-compatible `POST /v1/chat/completions` (streaming supported,
  usage metered from the final chunk)
- Daily + monthly USD caps; blocked requests get HTTP 402 with a clear
  `budget_cap_reached` error your tools can surface
- Cost computed from real token usage and your price table in `config.json`
- Dashboard at `http://127.0.0.1:20130/dashboard`: spent today, cap bar,
  month total
- Your real API key stays in an environment variable; tools only ever see
  the local CostCap token
- Loopback only (`127.0.0.1` hard-coded), prompt content never stored,
  usage log is metadata only

## Quick start

Requires Python 3.10+. Nothing to install.

```bash
python costcap.py init        # write config.json
export OPENAI_API_KEY="sk-..."  # your real key, env only
python costcap.py             # serve on http://127.0.0.1:20130
python costcap.py token       # local token for your tools
python costcap.py check       # caps, spend, key presence
```

Point any OpenAI-compatible client at:

- Base URL: `http://127.0.0.1:20130/v1`
- API key: the local token
- Model: as usual (e.g. `gpt-4o-mini`)

Works with any OpenAI-compatible upstream: set `upstream.base_url` and
`upstream.api_key_env` in `config.json` (OpenAI, Gemini, Groq, OpenRouter,
local Ollama...). Edit `prices` to match your provider's per-1M-token rates.

## Pricing

Free core (MIT) includes caps, metering, and dashboard.

| Plan | Price | Includes |
|---|---|---|
| Free | $0 | Daily/monthly hard caps, dashboard |
| **Pro** | **$19 launch** (first 50), then $29, one-time | Usage CSV export, priority support |
| Dev Safety Pack | $49 | Pro for Safe Router + CostCap + KeyGuard |

Payment via PayPal with instant license delivery. Licenses verify offline;
CostCap never phones home.

## Tests

```bash
python -m unittest -v test_costcap
```

## License

MIT. See [LICENSE](LICENSE).
