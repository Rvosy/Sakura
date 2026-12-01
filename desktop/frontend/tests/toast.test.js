import test from "node:test";
import assert from "node:assert/strict";

import { createToastNotifier } from "../core/toast.js";

function createElement(tag) {
  const attrs = new Map();
  const listeners = new Map();
  const classes = new Set();
  const el = {
    tagName: tag.toUpperCase(),
    children: [],
    parentNode: null,
    textContent: "",
    get className() { return [...classes].join(" "); },
    set className(value) {
      classes.clear();
      for (const token of String(value || "").split(/\s+/).filter(Boolean)) classes.add(token);
    },
    classList: {
      add: (...tokens) => tokens.forEach((t) => classes.add(t)),
      remove: (...tokens) => tokens.forEach((t) => classes.delete(t)),
      contains: (token) => classes.has(token),
    },
    setAttribute: (k, v) => attrs.set(k, String(v)),
    getAttribute: (k) => attrs.get(k) ?? null,
    append(...nodes) {
      for (const node of nodes) {
        node.parentNode = el;
        el.children.push(node);
      }
    },
    remove() {
      if (!el.parentNode) return;
      const idx = el.parentNode.children.indexOf(el);
      if (idx >= 0) el.parentNode.children.splice(idx, 1);
      el.parentNode = null;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    fire(type) {
      for (const fn of listeners.get(type) || []) fn({});
    },
  };
  return el;
}

function createFakeTimers() {
  let nextId = 1;
  const tasks = new Map();
  return {
    setTimeout(fn, delay) {
      const id = nextId++;
      tasks.set(id, { fn, delay });
      return id;
    },
    clearTimeout(id) { tasks.delete(id); },
    flushAll() {
      while (tasks.size) {
        for (const [id, task] of [...tasks]) {
          tasks.delete(id);
          task.fn();
        }
      }
    },
    pendingCount: () => tasks.size,
  };
}

test("toast notifier applies semantic roles, deduplicates, pauses on hover, caps visible items, and routes errors", () => {
  const document = { createElement };
  const stack = createElement("div");
  const timers = createFakeTimers();
  const errors = [];
  const notify = createToastNotifier({
    document,
    window: timers,
    getStack: () => stack,
    onError: (err) => errors.push(err),
  });

  notify("操作失败", "error");
  assert.deepEqual(errors, ["操作失败"]);
  assert.equal(stack.children.length, 0);

  notify("测试成功", "success");
  notify("测试成功", "success");
  assert.equal(stack.children.length, 1);
  assert.equal(stack.children[0].className, "toast is-success");
  assert.equal(stack.children[0].getAttribute("role"), "status");

  // Hover pauses auto-dismiss and pointerleave resumes it.
  stack.children[0].fire("pointerenter");
  assert.equal(timers.pendingCount(), 0);
  stack.children[0].fire("pointerleave");
  assert.equal(timers.pendingCount(), 1);

  notify("测试失败 429", "warning");
  assert.equal(stack.children.length, 2);
  assert.equal(stack.children[1].className, "toast is-warning");
  assert.equal(stack.children[1].getAttribute("role"), "alert");

  notify("提示 3", "info");
  notify("提示 4", "info");
  assert.equal(stack.children.filter((el) => !el.classList.contains("is-leaving")).length, 3);

  timers.flushAll();
  assert.equal(stack.children.length, 0);
});
