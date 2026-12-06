/*
 * glassdraw-13 页面级红测渲染器（由 tests/gd_f13_lane_yi.py 调用）。
 *
 * 用 jsdom 提供真实 DOM、用与页面相同的 Vue 3.4 运行时挂载
 * frontend/js/views/anneal.js 与 dashboard.js（真实源码，不是复刻），
 * 并用夹具（后端真实 /anneal/cooling/state 响应）顶替 fetch。
 *
 * 输出最后一行：GD_RENDER_JSON=<json>
 * 用法: node gd_f13_page_render.js <fixture.json> <frontend_dir>
 */
"use strict";

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const fixturePath = process.argv[2];
const frontendDir = process.argv[3] || path.resolve(__dirname, "..", "..", "frontend");

function emit(result) {
  process.stdout.write("GD_RENDER_JSON=" + JSON.stringify(result) + "\n");
}

async function main() {
  const fixture = JSON.parse(fs.readFileSync(fixturePath, "utf8"));
  const { JSDOM } = require("jsdom");

  // 必须在 require('vue') 之前把 DOM 全局挂上：Vue 的 CJS 构建在模块加载时
  // 就会 `const doc = typeof document !== 'undefined' ? document : null` 捕获。
  const dom = new JSDOM("<!DOCTYPE html><html><body><div id='app'></div></body></html>", {
    url: "http://127.0.0.1:13411/",
    pretendToBeVisual: true,
    runScripts: "outside-only",
  });
  const window = dom.window;
  function setGlobal(name, value) {
    try {
      global[name] = value;
    } catch (_e) {
      try {
        Object.defineProperty(global, name, { value, configurable: true, writable: true });
      } catch (_e2) { /* 已有只读全局（如 Node24 navigator），Vue 不依赖即可 */ }
    }
  }
  setGlobal("window", window);
  setGlobal("document", window.document);
  setGlobal("navigator", window.navigator);
  setGlobal("HTMLElement", window.HTMLElement);
  setGlobal("Node", window.Node);
  setGlobal("Event", window.Event);
  setGlobal("CustomEvent", window.CustomEvent);
  setGlobal("localStorage", window.localStorage);
  for (const name of [
    "Element", "SVGElement", "Document", "DocumentFragment", "Text", "Comment",
    "Attr", "EventTarget", "NodeList", "HTMLCollection", "MouseEvent",
    "KeyboardEvent", "PointerEvent", "InputEvent", "MutationObserver",
    "DOMParser", "XMLSerializer", "getComputedStyle", "requestAnimationFrame",
    "cancelAnimationFrame", "Image", "Option",
  ]) {
    if (window[name] !== undefined) setGlobal(name, window[name]);
  }

  const Vue = require("vue");

  const renderErrors = [];

  // ---- 假 fetch：按路径返回夹具中的后端真实响应 ----
  function jsonResponse(body) {
    return {
      ok: true,
      status: 200,
      headers: { get: (k) => (String(k).toLowerCase() === "content-type" ? "application/json" : null) },
      json: async () => body,
      text: async () => JSON.stringify(body),
    };
  }
  window.fetch = async function (url, options) {
    const u = String(url);
    const pathname = u.split("?")[0];
    if (pathname === "/api/v1/anneal/runs/1/curves") {
      return jsonResponse({ items: fixture.curves || [] });
    }
    if (pathname === "/api/v1/anneal/cooling/state") {
      return jsonResponse(fixture.state || {});
    }
    if (pathname === "/api/v1/anneal/stats") {
      return jsonResponse((fixture.overview_parts && fixture.overview_parts.anneal) || fixture.stats || {});
    }
    if (pathname === "/api/v1/furnace/stats") {
      return jsonResponse((fixture.overview_parts && fixture.overview_parts.furnace) || {});
    }
    if (pathname === "/api/v1/gauges/summary") {
      return jsonResponse((fixture.overview_parts && fixture.overview_parts.gauges) || {});
    }
    if (pathname === "/api/v1/shipping/stats") {
      return jsonResponse((fixture.overview_parts && fixture.overview_parts.shipping) || {});
    }
    if (pathname === "/api/v1/audit/events") {
      return jsonResponse({ items: (fixture.state && fixture.state.events) || [] });
    }
    // 冷却写操作在纯渲染测试中不应被触发；给出明确失败而非假成功
    if (pathname.indexOf("/cooling/") !== -1) {
      return jsonResponse({ ok: false, _unexpected_write: pathname });
    }
    return jsonResponse({});
  };

  window.Vue = Vue;
  global.Vue = Vue;

  const context = dom.getInternalVMContext();
  function loadBrowserScript(rel) {
    const code = fs.readFileSync(path.join(frontendDir, rel), "utf8");
    vm.runInContext(code, context, { filename: rel });
  }

  // api.js 会在 window 上挂 GlassApi；它内部使用 window.fetch / localStorage
  loadBrowserScript(path.join("js", "api.js"));
  loadBrowserScript(path.join("js", "views", "anneal.js"));
  loadBrowserScript(path.join("js", "views", "dashboard.js"));

  function flush(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  // ---- 渲染退火曲线页（含 C2 冷却位面板）----
  const annealHost = window.document.createElement("div");
  window.document.body.appendChild(annealHost);
  const annealApp = Vue.createApp(window.GlassAnnealView);
  annealApp.config.errorHandler = (err) => renderErrors.push("anneal:" + (err && err.stack ? err.stack : String(err)));
  annealApp.mount(annealHost);
  await Vue.nextTick();
  await flush(120);
  await Vue.nextTick();
  await flush(120);

  const c2Card = annealHost.querySelector('[data-seat="C2"]');
  const seatLamp = annealHost.querySelector('[data-testid="c2-seat-lamp"]');
  const requestLamps = Array.from(annealHost.querySelectorAll("[data-request-lamp]"));
  const shadowRows = Array.from(annealHost.querySelectorAll("[data-shadow-request]"));
  const requestRows = Array.from(annealHost.querySelectorAll("[data-cool-request]"));
  const annealMetrics = {
    mounted: !!window.GlassAnnealView,
    c2_present: !!c2Card,
    c2_text: c2Card ? c2Card.textContent.replace(/\s+/g, " ").trim().slice(0, 400) : "",
    seat_lamp_present: !!seatLamp,
    seat_lamp_attr: seatLamp ? seatLamp.getAttribute("data-lamp") : null,
    seat_lamp_text: seatLamp ? seatLamp.textContent.replace(/\s+/g, " ").trim() : "",
    request_row_count: requestRows.length,
    request_lamp_values: requestLamps.map((el) => el.getAttribute("data-request-lamp")),
    request_success_lamps: requestLamps.filter((el) => el.getAttribute("data-request-lamp") === "success").length,
    request_wait_lamps: requestLamps.filter((el) => el.getAttribute("data-request-lamp") === "wait").length,
    request_danger_lamps: requestLamps.filter((el) => el.getAttribute("data-request-lamp") === "danger").length,
    c2_request_success_lamps: c2Card
      ? c2Card.querySelectorAll('[data-request-lamp="success"]').length
      : -1,
    shadow_row_count: shadowRows.length,
    shadow_request_nos: shadowRows.map((el) => el.getAttribute("data-shadow-request")),
    any_double_green_text: /双成功|两个成功|均已占用/.test(annealHost.textContent),
  };

  // ---- 渲染总览看板（冷位计数）----
  const dashHost = window.document.createElement("div");
  window.document.body.appendChild(dashHost);
  const dashApp = Vue.createApp(window.GlassDashboardView);
  dashApp.config.errorHandler = (err) => renderErrors.push("dashboard:" + (err && err.stack ? err.stack : String(err)));
  dashApp.mount(dashHost);
  await Vue.nextTick();
  await flush(150);
  await Vue.nextTick();
  await flush(150);

  const coolCount = dashHost.querySelector('[data-testid="cooling-count"]');
  const coolShadow = dashHost.querySelector('[data-testid="cooling-shadow-count"]');
  const dashMetrics = {
    mounted: !!window.GlassDashboardView,
    cooling_count_text: coolCount ? coolCount.textContent.trim() : null,
    cooling_shadow_text: coolShadow ? coolShadow.textContent.trim() : null,
    has_cooling_group: /冷却位|冷位/.test(dashHost.textContent),
    body_text: dashHost.textContent.replace(/\s+/g, " ").trim().slice(0, 600),
  };

  emit({ ok: renderErrors.length === 0, render_errors: renderErrors, anneal: annealMetrics, dashboard: dashMetrics });
  // 给 jsdom 定时器一点时间后退出
  setTimeout(() => process.exit(0), 50);
}

main().catch((err) => {
  emit({ fatal: true, error: String(err && err.stack ? err.stack : err) });
  process.exit(1);
});
