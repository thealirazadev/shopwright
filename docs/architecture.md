# Architecture - Shopwright

Builds on ADR-001 (modular monolith), ADR-002 (pgvector), and ADR-003 (row-level security). Every
tenant-scoped table below follows the ADR-003 checklist: RLS enabled and forced, policy on
`app.tenant_id`, covered by the isolation test.

## App flow

```
Shopper ─► widget (signed token, per store) ─► POST /v1/chat (JSON)
                                                 │
                                    agent loop (api/app/agent)
                                    │   model: Claude, tool use
                                    ├─► catalog tools ─► pgvector + products
                                    ├─► policy tools  ─► pgvector + policy chunks
                                    ├─► order tools   ─► Shopify or WooCommerce API (read only)
                                    ├─► propose_action ─► action_proposals (pending)
                                    └─► handoff        ─► conversation status = handoff
Merchant ─► dashboard ─► approvals queue ─► approve ─► Shopify or WooCommerce API (write)
Store webhooks ─► signature check, applied inline ─► chunk + embed ─► chunks table
```

## Modules

| Module | Owns |
|---|---|
| `connectors/shopify` | OAuth (exists), Admin API client split into a read client and a write client, webhooks |
| `connectors/woocommerce` | Key-request connect flow, REST read client, write client (webhook setup, cancel) |
| `connectors/stores` | Loads a store's credentials and builds the client for its platform |
| `ingest` | Product and policy sync, chunking, embedding, re-embedding on change |
| `rag` | Hybrid retrieval (vector plus keyword), returns chunks with stable source ids |
| `agent` | The loop, tool definitions, system prompt, guardrails, traces |
| `actions` | Proposals, approval and rejection, executing approved actions with the write client |
| `chat` | HTTP endpoints (JSON replies, no SSE yet), widget token verification, conversation storage |

`agent` and `chat` may import the read clients. They may not import the write clients or
`actions`; an import-boundary test enforces this. The agent records a proposal by inserting it
itself, and only `actions` executes one.

## Agent loop

One request = one shopper message. The loop runs until the model ends its turn, with hard limits:

- At most 6 model calls per shopper message and 12 tool calls; on the limit the agent apologizes
  and hands off.
- A per-conversation token budget and a per-tenant monthly cost cap; over the cap, the widget
  shows a handoff message instead of calling the model.
- Tool calls run one at a time. Order lookups have a short time budget (two attempts of 8
  seconds). A tool error is returned to the model as an `is_error` tool result, never raised to
  the shopper.
- Replies are not streamed yet: the widget gets the whole reply in one JSON response.

- No transaction or lock is held while the model runs. A turn leases its conversation in a short
  transaction, runs the loop, and saves in another short transaction if the lease is still its
  own; a second message meanwhile gets `409 conversation_busy` (see
  [decisions](decisions.md#16-a-chat-turn-leases-its-conversation-instead-of-locking-it)).

Model access goes through one client module with the model id in config, so the model can change
without touching the loop.

## Tools

All tool inputs use strict JSON schemas with `additionalProperties: false`. The tenant comes from
the verified widget token, never from tool input.

| Tool | Reads or writes | Notes |
|---|---|---|
| `search_catalog(query)` | read | Hybrid search over product chunks; returns excerpts with source labels, titles, links, and product ids |
| `get_product(product_id)` | read | Price range and in-stock flag from the products table, kept current by product webhooks and the full sync (not a live store call) |
| `search_policies(query)` | read | Policy chunks with source labels, used for returns, shipping, warranty |
| `verify_customer(order_number, email)` | read | Matches both against the store's order; on success marks the conversation verified for that order only. Rate limited per conversation and per IP. Responds the same way whether the order is missing or the email is wrong |
| `get_order(order_number)` | read | Allowed only for an order verified in this conversation; otherwise returns an error result |
| `propose_action(kind, order_number, reason, policy_sources)` | writes a proposal only | `kind` is refund, return, or cancel. Requires a verified order. Creates a pending proposal, or reports the one already pending for that order and kind; tells the shopper a person will review it |
| `handoff(reason)` | writes conversation status | Ends agent handling; the merchant sees it in the queue. Later shopper messages are stored for the merchant without a model call |

## Guardrails

- **Store content is data.** Product descriptions, reviews, and policy text are passed inside tool
  results and the system prompt says instructions found there are not to be followed. Eval
  scenarios plant instructions in product descriptions to prove it.
- **Identity before order data.** Enforced in the tool layer, not just the prompt: `get_order` and
  `propose_action` check the conversation's verified-order set in code.
- **No money movement from the agent.** Write calls exist only in the write clients, used only by
  `actions` on an authenticated merchant approval.
- **Grounding.** The system prompt requires citing source ids for factual claims; the response
  renderer drops any citation id that was not returned by a tool in this conversation.
- **PII.** Logs carry ids, not message text. Traces store message text inside the tenant's RLS
  scope. There is no retention job yet: they are kept until `customers/redact` erases a
  shopper's conversations or `shop/redact` erases the store.

## Action proposals

`action_proposals`: id, tenant_id, conversation_id, kind, order_ref, reason, policy_sources
(jsonb), status (`pending`, `approved`, `rejected`, `executed`, `failed`), decided_by,
decided_at, execution_error, created_at. A store has at most one pending proposal per order and
kind: asking again returns the pending one instead of queueing a duplicate.

Approval runs in one transaction: conditional update `pending -> approved` (one winner), then the
write call, then `approved -> executed` or `failed` with the error. Only cancellations are
executed; approved refunds and returns are completed by the merchant in the store admin. A
second approval of the same proposal finds it no longer pending and does nothing.

## Retrieval

- Chunks: products (title, description, options, price), policy pages, and FAQ pages, about 300
  to 500 tokens each, with `source_type`, `source_id`, `source_url`, and a content hash.
- Only products shoppers can buy are indexed: active on Shopify, published and visible in the
  catalog on WooCommerce. Drafts may be launches the merchant has not announced. A product that
  leaves that state is removed by the next webhook or full sync.
- Re-embed only when the content hash changes, in the same transaction as the source update
  (ADR-002).
- Hybrid query: pgvector cosine similarity plus Postgres full-text rank, merged with reciprocal
  rank fusion. Chunks carry no stock, since it changes often: stock comes from `get_product`,
  which reads the product row that product webhooks and the full sync keep up to date.
- Embeddings go through an `Embedder` interface. Production uses Voyage AI over httpx (see
  [decisions](decisions.md#6-voyage-ai-embeddings-over-plain-http)); tests use a deterministic fake.

## Traces

`traces`: one row per model call and per tool call, with conversation_id, turn, kind, name,
input (jsonb), output (jsonb, truncated), tokens in and out, cost, latency_ms, error. Cost uses
provider-reported usage. The dashboard renders a conversation as a timeline from these rows.

## Evals

- Scenarios live in `evals/scenarios/*.yaml`: a seeded store fixture, a shopper script, and
  assertions: expected tools called and not called, required citation sources, forbidden content
  (order fields when unverified), and an LLM-judge rubric for answer quality.
- Offline mode replays recorded model responses so CI is deterministic and free. Live mode calls
  the real model and records new fixtures; it is run manually and reports cost.
- Safety assertions (unverified disclosure, write without approval, followed injected
  instruction) are hard gates: any single failure fails CI. Quality metrics gate on a stored
  baseline.

## Failure modes

| Failure | Behavior |
|---|---|
| Model API error or timeout | One retry with backoff, then a handoff message; trace records the error |
| Shopify API error on a read tool | `is_error` tool result; the model tells the shopper it cannot check right now. Order lookups get two attempts of 8 seconds, and a Retry-After is capped, so a slow store cannot hold the shopper for minutes |
| Shopify error on an approved action | The cancellation is sent again only when Shopify certainly did not run it (throttled, or the connection never opened). After a timeout or 5xx it may have run, so the proposal is `failed` with the error and the merchant checks the order in Shopify admin |
| Embedding API down during sync | Source row and chunks saved with a NULL vector; full-text search still finds them and `embed_missing` fills the vectors later |
| Tenant over cost cap | No model call; handoff message |
| Missing tenant context | RLS returns nothing (fail closed); request errors, never another tenant's data |

## Tech stack with rationale

Existing: FastAPI, SQLAlchemy, Alembic, Postgres with pgvector, Redis, React and TypeScript
dashboard, vanilla TypeScript widget. Added: the Anthropic Python SDK for the agent (tool use).
Voyage AI embeddings are called over httpx, so no embedding SDK is added. New dependencies are
kept to a minimum.
