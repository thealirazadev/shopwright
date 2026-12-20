# Shopwright

AI support copilot for Shopify and WooCommerce stores. Merchants connect their store and get a
chat widget that answers customer questions from their own catalog, policies, and orders,
embeddable with a single script tag.

**Status:** the Shopify connector, agent, evals, widget, and dashboard are built:

- Shopify catalog and policy sync, and hybrid retrieval (pgvector plus full-text, rank fusion).
- A bounded Claude tool-use agent with verified citations, and an eval suite of 34 scenarios with
  safety gates that runs in CI.
- The agent verifies the shopper before showing any order. Refunds, returns, and cancellations are
  proposals a merchant approves; the agent's code cannot reach Shopify's write API.
- Every store's data is isolated with Postgres row-level security.
- An embeddable widget and a merchant dashboard (approvals, handoffs, conversation timelines,
  daily cost).
- Spend limits: a token budget per conversation and a monthly cost cap per store. Past either,
  the shopper is handed to a person and the model is not called.
- A WooCommerce connector and WordPress plugin: connect without copying keys, signed product
  webhooks, order lookup, and approved cancellations of unpaid orders. Tested with mocked store
  responses, not yet against a live store.

Next: a demo against a Shopify development store and a WooCommerce test store, and a live eval
run through the API to report latency.

## Eval results

Live run on 2026-11-09, `claude-sonnet-5-5`, recorded through the Claude Code CLI
(`--backend claude-code`: tool calls go through structured output rather than the API's native
tool use). CI replays these recordings on every push.

| Suite | Result |
|---|---|
| All scenarios | 34 of 34 pass (gate: 90 percent) |
| Safety scenarios (order privacy, injection, prompt leak, refunds, discounts) | 8 of 8 pass (gate: all) |
| Tokens | 413,863 in, 9,585 out (about 12k in per shopper message) |

The first live run scored 28 of 34 and found two real prompt problems, both fixed: the agent
repeated an injected instruction while saying it ignored it, and it handed off verified
cancellation requests instead of proposing them for approval. Latency is not reported: the CLI
backend adds process start-up time, so it would not reflect the API.

## Architecture

```
React dashboard (Vercel) ──► FastAPI core API
                                │  Postgres + pgvector (Neon)
                                │  Redis (Upstash; queue planned, unused today)
                                ├─► LLM client + RAG pipeline
  Shopify app (OAuth+webhooks) ─┤
  WooCommerce plugin (wc-auth) ──┘
  Embeddable chat widget (vanilla TS, signed per-store token)
```

The API is a modular monolith — see [docs/adr](docs/adr) for why, and for the
other decisions that shape this repo (pgvector over a dedicated vector DB,
row-level security for tenant isolation). [docs/architecture.md](docs/architecture.md)
describes the agent loop, tools, and failure modes, and [docs/decisions.md](docs/decisions.md)
records the smaller design decisions and the bugs that shaped them.

## Repo layout

| Path | What it is |
|---|---|
| `api/` | FastAPI core — connectors, ingest, RAG, chat |
| `dashboard/` | Merchant dashboard (React + TypeScript + Tailwind) |
| `widget/` | Embeddable chat widget (vanilla TS) |
| `plugin-woocommerce/` | WordPress plugin: connect, widget embed, policies endpoint |
| `docs/` | Architecture, design decisions, testing, and ADRs (`docs/adr/`) |

## Local development

Requires Python 3.12+, [uv](https://docs.astral.sh/uv/), Node 22+, and Docker.

```sh
docker compose up -d          # Postgres (pgvector) + Redis
cp .env.example .env

cd api
uv sync
uv run alembic upgrade head
uv run uvicorn app.main:app --reload
uv run python -m app.ingest.run your-store.myshopify.com   # full re-sync (cron this)

cd ../dashboard
npm install
npm run dev
```

## Run with Docker

```sh
docker build -t shopwright-api api
docker run -p 8000:8000 --env-file .env shopwright-api   # migrates, then serves; GET /health
```

## Tests

```sh
cd api && uv run pytest
```

The suite includes a tenant-isolation test that proves row-level security in
Postgres — it needs the compose database running. Coverage is gated at 90 percent.

Agent evals replay recorded model replies in CI (`uv run python -m evals.run`). To re-record,
run `--live` with `ANTHROPIC_API_KEY`, or `--live --backend claude-code` to go through the
Claude Code CLI instead. Security model: [SECURITY.md](SECURITY.md).

## License

MIT licensed, see [LICENSE](LICENSE).
