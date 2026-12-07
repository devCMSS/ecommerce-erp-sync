# ecommerce-erp-sync

[![CI](https://github.com/devCMSS/ecommerce-erp-sync/actions/workflows/ci.yml/badge.svg)](https://github.com/devCMSS/ecommerce-erp-sync/actions/workflows/ci.yml)

A serverless integration on AWS Lambda that takes Shopify and Magento 2 order webhooks, pushes them into a NetSuite-style ERP through a RESTlet (signed with OAuth 1.0a Token-Based Authentication) or a legacy SOAP endpoint, and sends shipment and tracking data back to the storefront.

> **Status:** this is a portfolio project. It has **not been deployed** from this repository. The SAM template passes `cfn-lint`. Every AWS interaction is tested with [moto](https://github.com/getmoto/moto), and every HTTP interaction with [respx](https://lundberg.github.io/respx/) mocks that enforce the API contracts. There are 169 tests, all passing.

The ERP side of the contract, a SuiteScript RESTlet, lives in a sibling repository: [`github.com/devCMSS/netsuite-order-restlet`](https://github.com/devCMSS/netsuite-order-restlet).

## Architecture

```mermaid
flowchart LR
    SH[Shopify] -- "orders/create webhook<br/>HMAC base64" --> API
    MG[Magento 2] -- "order webhook<br/>HMAC hex" --> API
    API[API Gateway<br/>HTTP API] --> ING["Ingest Lambda<br/>verify, validate, normalize"]
    ING -- "conditional put" --> IDEM[(DynamoDB<br/>idempotency, TTL)]
    ING -- "canonical Order" --> Q[[SQS order queue]]
    Q -- "batch, partial failures" --> WRK[Worker Lambda]
    WRK -- "OAuth 1.0a TBA<br/>HMAC-SHA256" --> NS[NetSuite RESTlet]
    WRK -. "tenant target = soap" .-> SOAP[Legacy SOAP service]
    WRK -- "status, internal id,<br/>attempts, last error" --> STATE[(DynamoDB<br/>sync state)]
    WRK -- "permanent error" --> DLQ[[SQS dead-letter queue]]
    Q -- "maxReceiveCount exceeded" --> DLQ
    DLQ -- "depth > 0" --> ALARM[CloudWatch alarm]
    DLQ -- "replay-dlq CLI" --> Q
    NS -- "signed fulfillment event" --> API
    API --> FUL[Fulfillment Lambda]
    FUL -- "fulfillment / shipment" --> SH
    FUL -- "shipment" --> MG
    FUL --> STATE
    SM[(Secrets Manager<br/>per tenant)] -.-> ING & WRK & FUL
```

| Component | Code | Role |
|---|---|---|
| Ingest Lambda | `src/handlers/ingest.py` | `POST /webhooks/{platform}/{tenant}`. Verifies the HMAC, validates with Pydantic, normalizes to `Order`, dedupes, enqueues, and returns `202` within milliseconds. |
| Worker Lambda | `src/handlers/worker.py` | SQS trigger. Maps `Order` to the RESTlet payload, calls the ERP with retries, records state, and returns `batchItemFailures`. |
| Fulfillment Lambda | `src/handlers/fulfillment.py` | `POST /erp/{tenant}/fulfillments`. Verifies the ERP signature, creates the Shopify fulfillment or Magento shipment, and records it. |
| Replay CLI | `src/sync/cli.py` | `python -m sync.cli replay-dlq`. Re-drives dead-lettered orders after the cause is fixed. |
| Library | `src/sync/` | Models, normalizers, signatures, OAuth 1.0a, retry policy, RESTlet and SOAP clients, and DynamoDB state. None of it depends on Lambda. |

## Why each piece is there

**Answer fast, do the slow work later.** Storefronts time out webhooks within seconds and retry. Ingest only verifies the request, validates it, writes one DynamoDB item and sends one SQS message. The ERP call can take seconds and be throttled, so it runs in the worker.

**Idempotency at three levels.** Every layer can see the same order more than once:

1. Webhooks are delivered at least once. Ingest does a *conditional put* on `tenant#source#orderId`. The first delivery wins, and later ones get `200 {"status": "duplicate"}` without being queued again. The record starts as `received` and becomes `enqueued` after the SQS send succeeds. If the send fails, the claim is released and ingest returns `503` so the storefront retries. If Lambda crashes between the two steps, a `received` record older than 5 minutes can be claimed again, so a crash never loses an order.
2. SQS is also at-least-once. The worker skips orders whose state is already `synced`.
3. The RESTlet is idempotent on `externalId` (`SHOP-<source>-<orderId>`). It answers `duplicate` with the existing internal id. That makes retrying after an ambiguous timeout safe.

**Partial batch failures.** The worker returns `{"batchItemFailures": [...]}`, and the event source mapping enables `ReportBatchItemFailures`. With a batch of five orders where one hits a 503, only that one is retried. Without this, Lambda would retry the whole batch and re-send four orders that had already succeeded.

**Two retry layers.** Short blips (one 503, a connection reset) are retried inline up to 3 times. The waits use exponential backoff with full jitter and are capped at a few seconds. Longer problems are handed to SQS. The worker raises the message's visibility timeout to the server's `Retry-After`, or to 30 s, 60 s, 120 s and so on up to 15 minutes, and reports the message as failed. After `maxReceiveCount` deliveries, SQS moves it to the DLQ. The worker also stops starting new ERP calls when its Lambda is about to time out.

**A dead-letter queue, plus routing for permanent errors.** A 4xx such as `VALIDATION` or `SKU_NOT_FOUND` will not succeed on retry, so the worker sends it to the DLQ straight away, tagged with `error_code`. It does not use up retries. Ops fixes the cause, for example by creating the missing item in the ERP, and then runs `replay-dlq --error-code SKU_NOT_FOUND`. A CloudWatch alarm fires as soon as the DLQ holds anything. A second alarm watches the age of the oldest message in the main queue.

**Least privilege.** Each function has its own inline IAM policy: specific actions on specific ARNs, with no wildcard actions (`tests/test_template.py` enforces this). Secrets are split per tenant into `webhook`, `erp` and `storefront`. As a result, ingest cannot read NetSuite tokens and the worker cannot read webhook secrets.

**Secrets never in code or environment variables.** Environment variables hold only resource names. Credentials are read from Secrets Manager at runtime and cached for 5 minutes in each warm container, so rotation takes effect without a redeploy.

**Throttle toward the ERP.** NetSuite enforces per-account concurrency limits. `ScalingConfig.MaximumConcurrency` on the SQS trigger caps the number of parallel worker invocations (parameter `WorkerConcurrency`), so traffic spikes queue up instead of hitting the ERP with 429s.

## Failure scenarios

| Scenario | What happens | Final state |
|---|---|---|
| Invalid or missing webhook signature | `401` before the body is parsed. Nothing is stored. | Nothing to do |
| Same webhook delivered twice | Conditional put fails, and the second delivery gets `200 duplicate` | One message queued |
| Payload missing required fields | `422` lists the failing fields but never their values (no PII echoed or logged) | Storefront shows a failed delivery |
| SQS unavailable during ingest | Idempotency claim released, `503` | Storefront retries later |
| Lambda crashes after claim, before enqueue | Record stays `received`, and the next retry after 5 minutes reclaims it | Order queued on retry |
| NetSuite returns one 503 or a connection reset | Retried inline with backoff and jitter | `synced` |
| NetSuite returns 429 with `Retry-After: 120` | Not slept inline. Message visibility set to 120 s and reported as a batch item failure. | `synced` on a later delivery |
| NetSuite is down for an hour | Delivery visibility backs off up to 15 minutes. After `maxReceiveCount` deliveries the message goes to the DLQ and the alarm fires. | `failed` (`retries exhausted`), replayable |
| Timeout after NetSuite already created the order | Retry gets `200 duplicate` with the same `internalId` | `synced`, no duplicate sales order |
| `404 SKU_NOT_FOUND` / `400 VALIDATION` | Not retried. Sent to the DLQ with `error_code`, and the original message is acknowledged. | `failed` with `last_error`, replay after the fix |
| Malformed message on the queue | Sent to the DLQ as `INVALID_MESSAGE` | Investigate |
| SOAP `Server` fault / `Client` fault | Transient (retried) / permanent (DLQ) | As above |
| Duplicate fulfillment callback | Fulfillment id already recorded, `200 duplicate`, no storefront call | `fulfilled` |
| Fulfillment for an order not yet synced | `409 NOT_SYNCED`, and the ERP retries | Unchanged |
| Storefront 5xx during fulfillment | `503` so the ERP retries. Shopify is checked first for open fulfillment orders, so a retry cannot double-ship. | `fulfilled` on retry |

## ERP contract

The worker sends exactly this body to the RESTlet (`src/sync/models.py: to_restlet_payload`). `tests/test_normalize.py` asserts the shape, and the end-to-end test asserts it again against a stand-in RESTlet that rejects any extra or missing keys.

```json
POST {restlet_url}
{
  "externalId": "SHOP-shopify-5820193847123",
  "orderDate": "2026-11-20",
  "currency": "USD",
  "customer": {"email": "jane.doe@example.com", "firstName": "Jane", "lastName": "Doe"},
  "shipTo": {"name": "Jane Doe", "line1": "100 Example Street", "line2": "Suite 4",
             "city": "Springfield", "state": "OR", "zip": "97477", "country": "US"},
  "items": [{"sku": "SOCK-TRL-M-CHR", "quantity": 3, "unitPrice": 12.99}],
  "shippingCost": 8.99,
  "source": "shopify"
}
```

| Response | Worker behaviour |
|---|---|
| `200 {"status":"created","internalId":"<id>"}` | `synced` |
| `200 {"status":"duplicate","internalId":"<id>"}` | `synced` (flagged `erp_duplicate`) |
| `400 {"status":"error","code":"VALIDATION","message":...}` | permanent, sent to DLQ |
| `404 {"status":"error","code":"SKU_NOT_FOUND","sku":...}` | permanent, sent to DLQ |
| 408 / 425 / 429 / 5xx / network errors | transient, retried |

The fulfillment callback the ERP sends back is defined by this project (`src/sync/models.py: FulfillmentEvent`, example in `tests/fixtures/fulfillment_event.json`). It is signed with `X-ERP-Timestamp` and `X-ERP-Signature: sha256=hex(HMAC_SHA256(secret, "<timestamp>.<body>"))`, and timestamps more than 5 minutes off are rejected to block replays.

## How OAuth 1.0a TBA works with NetSuite

NetSuite Token-Based Authentication is OAuth 1.0a with a pre-issued token. There is no three-legged redirect: an admin creates an *integration record* (consumer key and secret) and an *access token* (token id and secret) for a role. Every request is signed independently (`src/sync/oauth1.py`):

1. Collect the parameters: `oauth_consumer_key`, `oauth_token`, `oauth_signature_method=HMAC-SHA256`, `oauth_timestamp`, a fresh random `oauth_nonce`, `oauth_version=1.0`, **plus the URL query parameters**. RESTlet URLs carry `script` and `deploy`. Leaving them out of the signature is the classic cause of `INVALID_LOGIN_ATTEMPT`.
2. Percent-encode the names and values with RFC 3986, sort them, and join them into the parameter string. A JSON body is not part of it.
3. Build the base string: `POST&enc(https://<host>/<path>)&enc(parameter string)`.
4. Sign it with HMAC-SHA256 using the key `enc(consumer_secret)&enc(token_secret)`, then base64-encode the result.
5. Send `Authorization: OAuth realm="<ACCOUNT_ID>", oauth_...="...", oauth_signature="..."`. The `realm` is the account id in upper case with an underscore for sandboxes (`1234567_SB1`). It goes in the header but **not** into the signature.

Each retry is signed again with a new nonce and timestamp, because NetSuite rejects reused nonces. The signer has no third-party dependency so it is easy to audit. It is tested in two ways:

- against the worked example in **RFC 5849 section 3.4.1**, which checks the base string byte for byte;
- against a **fixed NetSuite-style vector** computed by a separate Node.js implementation (`tools/compute_test_vectors.js`). The inputs and expected signature are documented at the top of `tests/test_oauth1.py`. Two implementations in two languages agreeing on the same bytes is a stronger check than a test that re-derives its own expected value.

## Webhook signatures

| Source | Header | Scheme |
|---|---|---|
| Shopify | `X-Shopify-Hmac-Sha256` | `base64(HMAC_SHA256(app_secret, raw_body))` |
| Magento 2 | `X-Magento-Signature` | `sha256=` + `hex(HMAC_SHA256(secret, raw_body))` (prefix optional) |
| ERP callback | `X-ERP-Timestamp`, `X-ERP-Signature` | `sha256=` + `hex(HMAC_SHA256(secret, "<ts>.<raw_body>"))`, 5-minute window |

Magento Open Source has no native outbound order webhook. Stores use an extension or a custom observer that posts the order (the `GET /V1/orders/{id}` shape) and signs it. The scheme above is this project's convention. If an extension signs differently, only `verify_magento` needs to change. All comparisons are constant-time and run on the raw bytes, before any JSON parsing.

## Legacy SOAP adapter

Tenants whose ERP config has `"target": "soap"` are routed to `src/sync/soap_adapter.py`. It sends a SOAP 1.1 `SubmitOrder` request with a WS-Security UsernameToken. The envelope is **built by hand with lxml rather than generated with zeep**, for these reasons:

- There is one small, stable operation, so zeep's strength (generating calls from arbitrary WSDLs) does not pay off.
- zeep fetches and parses the WSDL when the client is built, which adds cold-start time and several dependencies to the deployment package.
- It gives full control over the security header and over fault mapping, which is where legacy endpoints tend to be quirky.

The cost is that nothing is regenerated if the WSDL changes. The tests cover that: they validate the generated envelope against the XML Schema embedded in `tests/fixtures/legacy_order_service.wsdl`, and they check the SOAPAction against the WSDL binding. Responses are parsed with entity resolution and network access disabled (XXE), and a test proves it. A `Server` fault is treated as transient and a `Client` fault as permanent.

## Repository layout

```
src/
  handlers/        ingest.py, worker.py, fulfillment.py, http.py (API Gateway helpers)
  sync/            models, normalize, signatures, oauth1, netsuite, soap_adapter,
                   storefront, retry, state, dlq, secret_store, targets, runtime, config, cli
  requirements.txt runtime dependencies bundled by `sam build`
tests/             pytest suite (moto + respx) and fixtures/ (fictional orders, WSDL)
tools/             compute_test_vectors.js (independent OAuth/HMAC vectors)
template.yaml      AWS SAM template
```

## Local development

Requires Python 3.12+. No AWS account and no Docker are needed: the tests run entirely in-process.

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

pytest                             # 169 tests
ruff check . && ruff format --check .
cfn-lint template.yaml
node tools/compute_test_vectors.js # optional: recompute the OAuth/HMAC vectors
```

## Deploy

> **Not deployed in this repository. It is tested with moto.** These are the standard steps for deploying it to your own account.

```bash
sam build
sam deploy --guided                # or: cp samconfig.toml.example samconfig.toml && sam deploy
```

After the first deploy, put the real values into the three secrets created for the bootstrap tenant (`ecommerce-erp-sync/<stage>/<tenant>/webhook|erp|storefront`). Their JSON shapes are documented in `src/sync/secret_store.py`. Then point the storefront webhooks at the `WebhookUrl` output, and the ERP fulfillment script at `FulfillmentCallbackUrl`. To add a tenant, create its three secrets; no IAM change is needed.

## Known limitations

- Discounts, taxes and gift cards are not mapped, because the RESTlet contract has no fields for them. Unit prices are list prices.
- Shopify gets one tracking number per fulfillment (the first one), which matches the REST `tracking_info` object.
- One storefront order maps to one ERP sales order. Order edits and cancellations are out of scope.

## License

MIT. See [LICENSE](LICENSE).
