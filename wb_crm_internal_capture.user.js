// ==UserScript==
// @name         WB CRM internal response capture (read-only)
// @version      0.5.0
// @match        https://seller.wildberries.ru/*
// @run-at       document-start
// @grant        GM_xmlhttpRequest
// @connect      127.0.0.1
// ==/UserScript==

(() => {
  'use strict';
  const MAX_BYTES = 2097152;
  const ALLOWED_HOSTS = new Set(['seller.wildberries.ru', 'seller-reviews.wildberries.ru', 'marketplace.wildberries.ru', 'seller-content.wildberries.ru']);
  const PASSIVE_POST_PATHS = new Set([
    '/ns/api/suppliers-product-checking/api/v3/claims/getClaimIDs',
    '/ns/api/suppliers-product-checking/api/v2/claims/getClaimsObjects',
  ]);
  const ORDER_FEED_PATH = '/ns/orders-api/content-analytics/api/v1/order-feed/orders';
  const BLOCKED_KEYS = /token|cookie|authorize|authorization|wb-seller-lk|seller-lk|root-version|password|secret/i;
  const injected = window.__WB_CRM_CAPTURE_CONFIG__ || {};
  const config = {
    enabled: injected.enabled === true,
    accountId: String(injected.accountId || ''),
    supplierId: String(injected.supplierId || ''),
    bridgeSecret: String(injected.bridgeSecret || ''),
    discovery: injected.discovery === true,
    queueLimit: Math.max(1, Math.min(Number(injected.queueLimit) || 50, 500)),
    endpoint: 'http://127.0.0.1:8810/api/internal-wb/ingest',
  };
  const queue = [];
  const MAX_IN_FLIGHT = 4;
  let inFlight = 0;
  const archiveClaimIds = new Set();
  Object.defineProperty(window, '__WB_CRM_CAPTURE_ACTIVE__', {
    value: {enabled: config.enabled, discovery: config.discovery, version: '0.5.0'},
    configurable: false,
    enumerable: false,
    writable: false,
  });

  function clean(value, depth = 0) {
    if (depth > 10) return '[max-depth]';
    if (Array.isArray(value)) return value.slice(0, 1000).map(item => clean(item, depth + 1));
    if (value && typeof value === 'object') {
      const result = {};
      for (const [key, item] of Object.entries(value)) {
        result[key] = BLOCKED_KEYS.test(key) ? '[redacted]' : clean(item, depth + 1);
      }
      return result;
    }
    if (typeof value === 'string') {
      if (/^Bearer\s+/i.test(value) || (value.length > 80 && value.split('.').length === 3)) return '[redacted]';
      return value.length > 20000 ? `${value.slice(0, 20000)}[truncated]` : value;
    }
    return value;
  }

  function eligible(url, method) {
    try {
      const parsed = new URL(url, location.href);
      return ALLOWED_HOSTS.has(parsed.hostname)
        && (method === 'GET' || (method === 'POST' && (
          (parsed.hostname === 'seller.wildberries.ru' && PASSIVE_POST_PATHS.has(parsed.pathname))
          || (parsed.hostname === 'seller-content.wildberries.ru' && parsed.pathname === ORDER_FEED_PATH)
        )));
    } catch (_) {
      return false;
    }
  }

  function safeBody(value) {
    if (value == null) return null;
    if (typeof value === 'string') {
      try { return clean(JSON.parse(value)); } catch (_) { return null; }
    }
    if (typeof value === 'object' && !(value instanceof FormData) && !(value instanceof Blob)) return clean(value);
    return null;
  }

  function sourceKey(parsed, method, response, requestBody) {
    if (method === 'POST' && parsed.hostname === 'seller-content.wildberries.ru' && parsed.pathname === ORDER_FEED_PATH) {
      return 'order_feed_internal';
    }
    if (method === 'GET' && parsed.hostname === 'seller-reviews.wildberries.ru'
      && ['/ns/fa-seller-api/reviews-ext-seller-portal/api/v3/feedbacks', '/ns/fa-seller-api/reviews-ext-seller-portal/api/v3/feedbacks/complaints'].includes(parsed.pathname)) {
      return 'feedback_internal';
    }
    if (method === 'GET' && parsed.hostname === 'marketplace.wildberries.ru'
      && (parsed.pathname.endsWith('/portal/orders/new') || parsed.pathname.endsWith('/portal/dbs/orders/new'))) {
      return 'order_internal';
    }
    if (method === 'POST' && parsed.pathname.endsWith('/getClaimIDs')) {
      const archived = requestBody && requestBody.params && requestBody.params.isArchive === true;
      const ids = response && response.result && Array.isArray(response.result.claimIDs) ? response.result.claimIDs : [];
      if (archived) ids.forEach(id => archiveClaimIds.add(String(id)));
      return archived ? 'return_archive_index' : 'return_index';
    }
    if (method === 'POST' && parsed.pathname.endsWith('/getClaimsObjects')) {
      const ids = requestBody && requestBody.params && Array.isArray(requestBody.params.claimIDs)
        ? requestBody.params.claimIDs.map(String) : [];
      return ids.some(id => archiveClaimIds.has(id)) ? 'return_archive_internal' : 'return_internal';
    }
    return 'discovery';
  }

  function pump() {
    while (inFlight < MAX_IN_FLIGHT && queue.length) {
      const body = queue.shift();
      inFlight += 1;
      const done = () => { inFlight -= 1; pump(); };
      if (typeof window.__wbCrmBridgeSend === 'function') {
        Promise.resolve(window.__wbCrmBridgeSend(JSON.parse(body))).then(done, done);
      } else if (typeof GM_xmlhttpRequest === 'function' && config.bridgeSecret) {
        try {
          GM_xmlhttpRequest({
            method: 'POST', url: config.endpoint, data: body,
            headers: {'Content-Type': 'application/json', 'X-WB-Bridge-Secret': config.bridgeSecret},
            timeout: 5000, onload: done, onerror: done, ontimeout: done, onabort: done,
          });
        } catch (_) { done(); }
      } else {
        done();
      }
    }
  }

  function send(url, method, response, rawRequestBody = null) {
    if (!config.enabled || !config.accountId || !config.supplierId) return;
    const parsed = new URL(url, location.href);
    const sanitized = clean(response);
    const requestBody = safeBody(rawRequestBody);
    const sourceKeyValue = sourceKey(parsed, method, response, requestBody);
    if (sourceKeyValue === 'discovery' && !config.discovery) return;
    const body = JSON.stringify({
      event_id: crypto.randomUUID(),
      account_id: config.accountId,
      supplier_id: config.supplierId,
      source_key: sourceKeyValue,
      passive_observation: method !== 'GET',
      observed_at: new Date().toISOString(),
      request: {host: parsed.hostname, path: parsed.pathname, method, safe_query: {}, safe_body: requestBody},
      response: sanitized,
      schema_version: 1,
    });
    if (new TextEncoder().encode(body).length > MAX_BYTES) return;
    if (queue.length >= config.queueLimit) queue.shift();
    queue.push(body);
    pump();
  }

  const originalFetch = window.fetch;
  window.fetch = async function (...args) {
    const response = await originalFetch.apply(this, args);
    try {
      const request = args[0];
      const url = typeof request === 'string' ? request : request.url;
      const method = String((args[1] && args[1].method) || (request && request.method) || 'GET').toUpperCase();
      if (eligible(url, method)) {
        const clone = response.clone();
        const type = clone.headers.get('content-type') || '';
        if (type.includes('json')) clone.json().then(value => send(url, method, value, args[1] && args[1].body)).catch(() => {});
      }
    } catch (_) {}
    return response;
  };

  const open = XMLHttpRequest.prototype.open;
  const sendXhr = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method, url, ...rest) {
    this.__wbCrmRequest = {method: String(method || 'GET').toUpperCase(), url: String(url)};
    return open.call(this, method, url, ...rest);
  };
  XMLHttpRequest.prototype.send = function (...args) {
    this.addEventListener('load', () => {
      try {
        const meta = this.__wbCrmRequest;
        if (meta && eligible(meta.url, meta.method) && String(this.getResponseHeader('content-type') || '').includes('json')) {
          send(meta.url, meta.method, JSON.parse(this.responseText), args[0]);
        }
      } catch (_) {}
    }, {once: true});
    return sendXhr.apply(this, args);
  };
})();
