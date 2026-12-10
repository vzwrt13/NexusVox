"""Closing a transcribed text on Home: the real card script runs against a small fake page."""

import json
import shutil
import subprocess

import pytest
from dashboard_js import STATIC

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")

RUNNER = r"""
const fs = require("fs"), path = require("path"), vm = require("vm");
class El {
  constructor(tag) { this.tag = tag; this.children = []; this.attrs = {}; this.textContent = "";
    this.hidden = false; this.handlers = {}; }
  append(...kids) { this.children.push(...kids); }
  replaceChildren(...kids) { this.children = kids; }
  setAttribute(k, v) { this.attrs[k] = v; }
  addEventListener(type, fn) { this.handlers[type] = fn; }
  get classList() { return { add() {} }; }
  all() { return [this, ...this.children.flatMap((c) => c.all())]; }
}
const card = new El("section"), list = new El("ul");
const document = {
  createElement: (tag) => new El(tag),
  getElementById: (id) => (id === "failed-takes" ? card : id === "failed-takes-list" ? list : new El("div")),
};
let takes = [];
const page = { document, console, setTimeout: () => 0, clearTimeout() {}, addEventListener() {},
  fetch: () => Promise.resolve({ json: () => Promise.resolve(takes) }),
  setStatus: () => {}, actionButton: () => new El("button"), formatRecordingLength: () => "0:05" };
page.window = page;
vm.createContext(page);
vm.runInContext(fs.readFileSync(path.join(process.argv[1], "dashboard-failed-takes.js"), "utf8"), page);
const closers = () => list.all().filter((e) => e.attrs["aria-label"] === "Close");
const texts = () => list.children.length;
(async () => {
  vm.runInContext("failedTakesDone.push({ id: 'a', text: 'one' }, { id: 'b', text: 'two' })", page);
  await vm.runInContext("loadFailedTakes()", page);
  const out = { start: [texts(), card.hidden, closers().length] };
  closers()[0].handlers.click();
  await new Promise((r) => setImmediate(r));
  out.afterOne = [texts(), card.hidden, closers().length];
  closers()[0].handlers.click();
  await new Promise((r) => setImmediate(r));
  out.afterLast = [texts(), card.hidden];
  // The server cannot answer, and the same recording was transcribed twice: the older text closes, no fetch needed.
  page.fetch = () => Promise.reject(new Error("down"));
  vm.runInContext(
    "failedTakesDone.push({ id: 'c', text: 'new' }, { id: 'c', text: 'old' }); failedTakesShown = ''", page);
  vm.runInContext("renderFailedTakes([])", page);
  closers()[1].handlers.click();
  const has = (text) => list.all().some((e) => e.textContent === text);
  out.twice = [texts(), has("new"), has("old")];
  console.log(JSON.stringify(out));
})();
"""


@needs_node
def test_closing_a_transcribed_text_removes_it_and_the_card_goes_with_the_last():
    run = subprocess.run(["node", "-e", RUNNER, str(STATIC)], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    out = json.loads(run.stdout)
    assert out["start"] == [2, False, 2]
    assert out["afterOne"] == [1, False, 1]
    assert out["afterLast"] == [0, True]
    assert out["twice"] == [1, True, False]
