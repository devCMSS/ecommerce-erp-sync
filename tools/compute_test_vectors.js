// Independent OAuth 1.0a (HMAC-SHA256) and Shopify HMAC implementation in
// Node.js, used only to compute the fixed vectors asserted by the Python tests
// (tests/test_oauth1.py and tests/test_signatures.py).
//
// Two implementations in two languages agreeing on the same bytes is a much
// stronger check than a Python test that re-derives its own expected value.
//
// Run: node tools/compute_test_vectors.js
"use strict";
const crypto = require("crypto");

// RFC 3986 encoding: encodeURIComponent leaves !'()* unescaped, OAuth does not.
const enc = (s) =>
  encodeURIComponent(s).replace(/[!'()*]/g, (c) => "%" + c.charCodeAt(0).toString(16).toUpperCase());

const url = new URL(
  "https://1234567-sb1.restlets.api.netsuite.com/app/site/hosting/restlet.nl" +
    "?script=customscript_order_restlet&deploy=customdeploy_order_restlet"
);
const oauth = {
  oauth_consumer_key: "ck_example_0123456789abcdef",
  oauth_token: "tk_example_0a1b2c3d4e5f",
  oauth_signature_method: "HMAC-SHA256",
  oauth_timestamp: "1767225600", // 2026-01-01T00:00:00Z
  oauth_nonce: "4f9c2a7d1e8b4c6a",
  oauth_version: "1.0",
};
const consumerSecret = "cs_example_fedcba9876543210";
const tokenSecret = "ts_example_5f4e3d2c1b0a";

const pairs = [];
for (const [k, v] of url.searchParams) pairs.push([enc(k), enc(v)]);
for (const [k, v] of Object.entries(oauth)) pairs.push([enc(k), enc(v)]);
pairs.sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : a[1] < b[1] ? -1 : a[1] > b[1] ? 1 : 0));
const paramString = pairs.map(([k, v]) => `${k}=${v}`).join("&");
const baseUri = `${url.protocol}//${url.host}${url.pathname}`;
const baseString = ["POST", enc(baseUri), enc(paramString)].join("&");
const key = enc(consumerSecret) + "&" + enc(tokenSecret);

console.log("OAuth base string:");
console.log(baseString);
console.log("OAuth signature (base64):");
console.log(crypto.createHmac("sha256", key).update(baseString).digest("base64"));

const body = '{"id":1001,"email":"buyer@example.com"}';
console.log("Shopify X-Shopify-Hmac-Sha256 for", body);
console.log(crypto.createHmac("sha256", "test-shopify-webhook-secret").update(body).digest("base64"));
