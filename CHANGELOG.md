# Changelog

## Unreleased

- The sync's backfill of chunks stored without a vector (after an embedding outage) calls the
  embedding API outside its database transaction, as product webhooks and searches already do,
  so a slow or retrying API no longer holds a pooled connection for each batch.

- Widget and merchant tokens stop working when their store uninstalls. A token issued before
  the uninstall stayed valid until it expired (an hour for the widget, eight for the dashboard),
  so the assistant kept answering from the store's catalog and the dashboard kept showing its
  conversations, and once `shop/redact` erased the store a chat message failed with a 500.

- Two conversations asking for the same refund, return, or cancellation at the same moment no
  longer both record it. The check for a pending request and the insert now hold a per-order
  lock, so the second waits for the first and is told the request is already waiting.

- A product webhook sent before a product was deleted or taken off sale, but delivered after
  it, no longer puts the product back. Removing a product deleted its row and the `updated_at`
  the stale-webhook check compares against, so a late create or update was applied and the
  agent could cite a deleted product until the next full sync. Migration 0012 keeps each
  removal and its time; a newer change still restores the product. WooCommerce products now
  carry `date_modified_gmt`, so the same ordering checks cover WooCommerce webhooks.

- A shopper who asks again for the same refund, return, or cancellation of an order no longer
  queues a second proposal while the first is pending; the agent is told the request is already
  waiting. Duplicates could get a refund approved twice.

- Product webhooks and the full sync embed a changed product before they open its database
  transaction, so a burst of webhooks while the embedding API is slow no longer holds a pooled
  connection per webhook that the chat endpoint shares.

- A catalog or policy search embeds the shopper's query before it opens its database
  transaction. The embedding call can take seconds when the API is slow or retrying, and each
  such search held a pooled connection in a transaction meanwhile.

- `docker compose` publishes Postgres and Redis on 127.0.0.1 only. Redis has no password and
  Postgres uses the dev credentials, and both were reachable on every interface of the host.
  Local development is unchanged. The architecture docs no longer describe an ingest queue, SSE
  replies, or JWT widget tokens, none of which exist; `.env.example` lists `SHOPIFY_SCOPES`.

- A Shopify product webhook older than the stored product is skipped. Shopify does not deliver
  webhooks in order, so a late edit could overwrite a newer one, or a late draft webhook remove a
  product that was back on sale, until the next full sync. Migration 0011 keeps the store's
  `updated_at` per product; the full sync records it too, and a sync snapshot older than a
  webhook no longer reverts it.

- Messages a shopper sends after a handoff are stored, and the merchant sees them in the
  conversation's timeline; the conversation also moves up the handoff queue. They were answered
  with the handoff message and dropped, so a shopper who added an order number or a detail for
  the person taking over was never heard. The model is still not called.

- A chat turn no longer holds a database transaction, or a lock on its conversation, while the
  model runs. Each waiting shopper kept a pooled connection busy for the whole turn, so a few
  slow model replies exhausted the pool for every store. Migration 0010 adds a per-conversation
  turn lease taken in a short transaction; a second message to the same conversation meanwhile
  gets `409` with `detail.code` `conversation_busy` and a `Retry-After` header, and is not stored.
  The lease expires after `CHAT_TURN_LEASE_SECONDS` (180), so a crashed turn does not block its
  conversation for good. The widget gives a busy message back to the shopper with a note that it
  is still answering.

- Migration 0009 indexes conversations by store and last activity. The dashboard's conversation
  list and handoff queue read and sorted every store's conversations on each load: about 470 ms
  at 500,000 conversations, under a millisecond with the index. It is built concurrently.

- The dashboard shows why a store refused an approved cancellation. The approve endpoint now
  returns the store's reason as `error` with a `failed` status; the screen pointed to an error
  "below" that never appeared, because a failed proposal leaves the pending list.

- Keyword search keeps accented and non-Latin words whole. The query was cut down to ASCII
  letters and digits, so "größe" searched for "gr" and "e", "café" for "caf", and a question in
  Thai, Arabic, or Japanese had no keyword terms at all; it only matched when the embedding
  search happened to find the passage.

- Citation links follow a product or policy to its new address. The link is not part of the
  content hash, so a renamed product handle, a new WooCommerce permalink base, or a moved policy
  page kept sending shoppers to the old address until the text itself changed. The new link is
  written to the existing chunks without embedding them again.

- A WooCommerce variation is no longer indexed as a product of its own. WooCommerce sends
  product webhooks for each variation, so editing one added a duplicate like "Rain Jacket -
  Large" to search results until the next full sync removed it. Its parent stays the catalog
  product.

- Shopify draft and archived products are no longer indexed, so the assistant cannot describe
  an unannounced product or one that is off sale. The full sync asks only for active products,
  and a product webhook for one that is no longer active removes it, as WooCommerce already did.

- A WooCommerce variable product's searchable text says "Price: from 19.00" instead of
  "Price: 19.00 to None": WooCommerce reports only the cheapest variation's price.

- WooCommerce stores: a WordPress plugin connects the store through WooCommerce's key request,
  embeds the widget, serves store policies, and revokes access on disconnect. The API syncs the
  catalog, keeps it fresh from signed product webhooks, reads orders for verified shoppers, and
  runs approved cancellations of unpaid orders. Not yet tried against a live store.

- An install runs a full catalog and policy sync in the background; before this a new store
  stayed empty until product webhooks arrived. `python -m app.ingest.run <shop>` runs the same
  sync on demand or from cron.

## 0.2.0 - 2026-11-09

- Per-conversation token budget and per-store monthly cost cap; over either, the shopper is
  handed to a person without a model call.
- The Shopify install callback returns a clear 502 when the token exchange fails.
- API container image with a health check; CI builds it and checks it serves after migrating.
- Coverage gate at 90 percent; tests for the Claude client, Voyage embedder, OAuth routes, and the
  cancel mutation.
- Eval recordings through the Claude Code CLI (`--backend claude-code`), for running the suite
  without an API key.

## 0.1.0

Phases 0 to 4: Shopify OAuth and catalog/policy sync, hybrid retrieval, the bounded Claude agent
with citations, verified orders and merchant-approved actions, the widget, and the dashboard.
