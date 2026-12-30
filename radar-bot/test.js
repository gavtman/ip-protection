#!/usr/bin/env node
/**
 * Tests for radar-bot/bot.js
 *
 * Run with:  node test.js
 */

'use strict';

const fs = require('fs');
const path = require('path');
const assert = require('assert');

// ─── Load the real implementation from bot.js ─────────────────────────────────
// bot.js only runs main() when executed directly, so requiring it is safe and
// these tests exercise the shipped code (previously they tested an inline
// copy that could silently drift from bot.js).
const { parseMDL, checkDomain, normalizeDomain, sanitizeForTerminal } = require('./bot.js');

// ─── Helpers ──────────────────────────────────────────────────────────────────
let passed = 0;
let failed = 0;

function test(name, fn) {
  try {
    fn();
    console.log(`  ✔ ${name}`);
    passed++;
  } catch (err) {
    console.error(`  ✘ ${name}`);
    console.error(`      ${err.message}`);
    failed++;
  }
}

// ─── parseMDL tests ───────────────────────────────────────────────────────────
console.log('\nparseMDL — using a synthetic MDL fragment');

const TMP_MDL = path.join(require('os').tmpdir(), 'test-mdl.md');
fs.writeFileSync(TMP_MDL, [
  'Domain                | Owner          | Impacted by Script Blocking',
  '--------------------- | -------------- | ---------------------------',
  'example-tracker.com   | Tracker Corp   | Not Impacted By Script Blocking',
  'ads.example.net       | Ad Network     | Entire Domain Blocked',
  'sub.ads.example.net   | Ad Network     | Not Impacted By Script Blocking',
].join('\n'));

const { domains: syntheticDomains, entries: syntheticEntries } = parseMDL(TMP_MDL);

test('parses domain names from table rows', () => {
  assert.ok(syntheticDomains.has('example-tracker.com'));
  assert.ok(syntheticDomains.has('ads.example.net'));
});

test('does not include the header row as a domain', () => {
  assert.ok(!syntheticDomains.has('domain'));
});

test('does not include separator rows', () => {
  for (const d of syntheticDomains) {
    assert.ok(!/^-+$/.test(d), `Found separator row in domain set: ${d}`);
  }
});

test('stores owner metadata', () => {
  assert.strictEqual(syntheticEntries.get('example-tracker.com').owner, 'Tracker Corp');
});

test('stores scriptBlocking metadata', () => {
  assert.strictEqual(syntheticEntries.get('ads.example.net').scriptBlocking, 'Entire Domain Blocked');
});

// ─── checkDomain tests ────────────────────────────────────────────────────────
console.log('\ncheckDomain — matching logic');

test('exact match returns matched=true', () => {
  const r = checkDomain('example-tracker.com', syntheticDomains, syntheticEntries);
  assert.ok(r.matched);
  assert.strictEqual(r.matchedAs, 'example-tracker.com');
});

test('subdomain of listed domain is matched', () => {
  const r = checkDomain('sub.example-tracker.com', syntheticDomains, syntheticEntries);
  assert.ok(r.matched);
  assert.strictEqual(r.matchedAs, 'example-tracker.com');
});

test('unlisted domain returns matched=false', () => {
  const r = checkDomain('safe.example.com', syntheticDomains, syntheticEntries);
  assert.ok(!r.matched);
  assert.strictEqual(r.matchedAs, null);
});

test('https:// prefix is stripped before matching', () => {
  const r = checkDomain('https://example-tracker.com/path', syntheticDomains, syntheticEntries);
  assert.ok(r.matched);
});

test('http:// prefix is stripped before matching', () => {
  const r = checkDomain('http://ads.example.net', syntheticDomains, syntheticEntries);
  assert.ok(r.matched);
});

test('lookup is case-insensitive', () => {
  const r = checkDomain('EXAMPLE-TRACKER.COM', syntheticDomains, syntheticEntries);
  assert.ok(r.matched);
});

test('a domain listed explicitly as subdomain is matched exactly', () => {
  const r = checkDomain('sub.ads.example.net', syntheticDomains, syntheticEntries);
  assert.ok(r.matched);
  assert.strictEqual(r.matchedAs, 'sub.ads.example.net');
});

// ─── Real MDL smoke test ──────────────────────────────────────────────────────
console.log('\nparseMDL — real Masked-Domain-List.md smoke test');

const REAL_MDL = path.resolve(__dirname, '..', 'Masked-Domain-List.md');

test('real MDL file is readable and contains entries', () => {
  const { domains: realDomains } = parseMDL(REAL_MDL);
  assert.ok(realDomains.size > 0, `Expected at least one domain, got ${realDomains.size}`);
});

test('known domain 33across.com is in real MDL', () => {
  const { domains: realDomains, entries: realEntries } = parseMDL(REAL_MDL);
  const r = checkDomain('33across.com', realDomains, realEntries);
  assert.ok(r.matched, '33across.com should be in the MDL');
});

test('an unknown domain is not in real MDL', () => {
  const { domains: realDomains, entries: realEntries } = parseMDL(REAL_MDL);
  const r = checkDomain('this-domain-should-not-be-on-the-mdl-ever.example', realDomains, realEntries);
  assert.ok(!r.matched);
});

// ─── Normalisation / validation regression tests ──────────────────────────────
console.log('\nnormalizeDomain — URLs, ports, invalid input');

test('URL with port, path and query is matched', () => {
  assert.ok(checkDomain('https://example-tracker.com:443/path?x=1', syntheticDomains, syntheticEntries).matched);
});

test('trailing root dot is matched', () => {
  assert.ok(checkDomain('example-tracker.com.', syntheticDomains, syntheticEntries).matched);
});

test('userinfo and port without scheme are stripped', () => {
  assert.strictEqual(normalizeDomain('user@example-tracker.com:8080'), 'example-tracker.com');
});

test('query/fragment without path are stripped', () => {
  assert.strictEqual(normalizeDomain('example-tracker.com?x=1#frag'), 'example-tracker.com');
});

test('invalid input is flagged, not reported as unprotected', () => {
  const r = checkDomain('not a domain', syntheticDomains, syntheticEntries);
  assert.ok(!r.matched);
  assert.strictEqual(r.invalid, true);
});

test('single label and empty input are invalid', () => {
  assert.strictEqual(normalizeDomain('localhost'), null);
  assert.strictEqual(normalizeDomain(''), null);
  assert.strictEqual(normalizeDomain('-bad-.com'), null);
});

test('terminal escape sequences are stripped from output', () => {
  assert.strictEqual(sanitizeForTerminal('\x1b[31mFAKE\x07'), '[31mFAKE');
});

// ─── Summary ──────────────────────────────────────────────────────────────────
console.log(`\n  Passed: ${passed}  Failed: ${failed}\n`);
if (failed > 0) process.exit(1);
