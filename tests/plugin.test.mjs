import assert from "node:assert/strict";
import fs from "node:fs";
import Module from "node:module";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PLUGIN_MAIN = path.resolve(__dirname, "..", "obsidian_plugin", "main.js");

// Minimal in-memory mock of the Obsidian runtime API for testing main.js directly.
const recordedNotices = [];

class MockPlugin {
  constructor(app, manifest) {
    this.app = app;
    this.manifest = manifest;
    this._savedData = null;
    this._commands = [];
    this._ribbons = [];
    this._events = [];
  }
  async loadData() {
    return this._savedData;
  }
  async saveData(data) {
    this._savedData = JSON.parse(JSON.stringify(data));
  }
  addRibbonIcon(icon, title, cb) {
    const item = { icon, title, cb };
    this._ribbons.push(item);
    return item;
  }
  addStatusBarItem() {
    const classes = new Set();
    const listeners = {};
    return {
      text: "",
      attrs: {},
      classes,
      setText(t) {
        this.text = t;
      },
      addClass(...cls) {
        cls.forEach((c) => classes.add(c));
      },
      removeClass(...cls) {
        cls.forEach((c) => classes.delete(c));
      },
      setAttr(k, v) {
        this.attrs[k] = v;
      },
      addEventListener(ev, fn) {
        listeners[ev] = fn;
      },
      trigger(ev) {
        if (listeners[ev]) listeners[ev]();
      },
    };
  }
  addCommand(cmd) {
    this._commands.push(cmd);
    return cmd;
  }
  addSettingTab(tab) {
    this._settingTab = tab;
  }
  registerEvent(ref) {
    this._events.push(ref);
  }
}

class MockModal {
  constructor(app) {
    this.app = app;
  }
  open() {}
  close() {}
}

class MockPluginSettingTab {
  constructor(app, plugin) {
    this.app = app;
    this.plugin = plugin;
  }
}

class MockSetting {
  constructor() {}
}

class MockNotice {
  constructor(message, timeout) {
    this.message = message;
    this.timeout = timeout;
    recordedNotices.push({ message, timeout });
  }
}

const mockObsidian = {
  Plugin: MockPlugin,
  Modal: MockModal,
  PluginSettingTab: MockPluginSettingTab,
  Setting: MockSetting,
  Notice: MockNotice,
};

const origLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === "obsidian") {
    return mockObsidian;
  }
  return origLoad.apply(this, arguments);
};

const require = Module.createRequire(import.meta.url);
const ObsidianVaultQueuePlugin = require(PLUGIN_MAIN);
const internals = ObsidianVaultQueuePlugin._internals;

function makeMockApp(vaultDir) {
  const vaultHandlers = { modify: [], create: [], rename: [] };
  let layoutReadyCallback = null;
  return {
    vault: {
      adapter: {
        getBasePath: () => vaultDir,
      },
      on(eventName, cb) {
        vaultHandlers[eventName].push(cb);
        return { eventName, cb };
      },
      emit(eventName, ...args) {
        for (const cb of vaultHandlers[eventName] || []) {
          cb(...args);
        }
      },
    },
    workspace: {
      onLayoutReady(cb) {
        layoutReadyCallback = cb;
      },
      triggerLayoutReady() {
        if (layoutReadyCallback) layoutReadyCallback();
      },
    },
  };
}

function makeTempVault() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "ovq-plugin-test-"));
  fs.mkdirSync(path.join(dir, "_inbox"), { recursive: true });
  fs.writeFileSync(
    path.join(dir, "_inbox", "media_queue.csv"),
    "barcode,media_type,format,timestamp\n",
    "utf8"
  );
  return dir;
}

test("pure helpers: path matching, CLI args, JSON parsing, queue inspection", () => {
  assert.equal(internals.normalizeVaultRelPath("./_inbox\\media_queue.csv"), "_inbox/media_queue.csv");
  assert.equal(internals.isMatchingQueueEvent("_inbox/media_queue.csv", "_inbox/media_queue.csv"), true);
  assert.equal(internals.isMatchingQueueEvent("media_queue.csv", "_inbox/media_queue.csv"), true);
  assert.equal(internals.isMatchingQueueEvent(".media_queue.csv.icloud", "_inbox/media_queue.csv"), true);
  assert.equal(internals.isMatchingQueueEvent("_inbox/media_processed.csv", "_inbox/media_queue.csv"), false);

  const args = internals.buildCliArgs("process", {
    vaultRoot: "/tmp/vault",
    envFilePath: "/tmp/.env",
    extraArgs: ["--refresh", "--json"],
  });
  assert.deepEqual(args, [
    "-m",
    "obsidian_vault",
    "process",
    "--vault",
    "/tmp/vault",
    "--env-file",
    "/tmp/.env",
    "--refresh",
    "--json",
  ]);

  assert.deepEqual(internals.parseJsonOutput('log line\n{"queued":2,"created":1}\n'), {
    queued: 2,
    created: 1,
  });

  assert.equal(
    internals.formatProcessSummary({ queued: 3, created: 2, duplicates_skipped: 1, failed: 0 }),
    "UPC queue processed (3): 2 created, 1 skipped."
  );
  assert.equal(internals.formatProcessSummary({ queued: 0 }), "UPC queue is empty.");

  const vault = makeTempVault();
  try {
    assert.deepEqual(internals.inspectQueueFile(vault, "_inbox/media_queue.csv"), {
      hasPending: false,
      pendingCount: 0,
      evicted: false,
    });

    fs.appendFileSync(
      path.join(vault, "_inbox", "media_queue.csv"),
      "9780441172719,book,Hardcover,2026-12-27\n"
    );
    assert.deepEqual(internals.inspectQueueFile(vault, "_inbox/media_queue.csv"), {
      hasPending: true,
      pendingCount: 1,
      evicted: false,
    });

    // iCloud placeholder triggers pending even if main CSV is absent
    fs.unlinkSync(path.join(vault, "_inbox", "media_queue.csv"));
    fs.writeFileSync(path.join(vault, "_inbox", ".media_queue.csv.icloud"), "");
    assert.deepEqual(internals.inspectQueueFile(vault, "_inbox/media_queue.csv"), {
      hasPending: true,
      pendingCount: 0,
      evicted: true,
    });
  } finally {
    fs.rmSync(vault, { recursive: true, force: true });
  }
});

test("plugin lifecycle: startup queue processing, debounced file watch, self-write guard, and on-demand sync", async () => {
  recordedNotices.length = 0;
  const vault = makeTempVault();
  const queueFile = path.join(vault, "_inbox", "media_queue.csv");
  fs.appendFileSync(queueFile, "9780441172719,book,Hardcover,2026-12-27\n");

  const app = makeMockApp(vault);
  const plugin = new ObsidianVaultQueuePlugin(app, { id: "obsidian-vault-queue" });
  plugin._savedData = {
    pythonPath: "/fake/python",
    envFilePath: "/fake/.env",
    workingDirectory: vault,
    debounceSeconds: 0.05,
    pollIntervalSeconds: 0,
    autoProcessOnStartup: true,
    watchFileChanges: true,
    enabled: true,
    showNotices: true,
  };

  const calls = [];
  plugin._execFile = (bin, args, _opts, cb) => {
    calls.push({ bin, args });
    // Simulate draining media_queue.csv on `process`
    if (args.includes("process")) {
      const state = internals.inspectQueueFile(vault, "_inbox/media_queue.csv");
      fs.writeFileSync(queueFile, "barcode,media_type,format,timestamp\n", "utf8");
      const summary = {
        queued: state.pendingCount,
        created: state.pendingCount,
        refreshed: 0,
        duplicates_skipped: 0,
        failed: 0,
        dry_run: false,
      };
      setImmediate(() => cb(null, JSON.stringify(summary), ""));
    } else if (args.includes("status")) {
      setImmediate(() =>
        cb(
          null,
          JSON.stringify({
            vault_root: vault,
            queued: 0,
            processed: 1,
            failed: 0,
            notes: { book: 1, movie: 0, music: 0, game: 0 },
            upcitemdb_remaining: 100,
            upcitemdb_limit: 100,
          }),
          ""
        )
      );
    }
  };

  try {
    await plugin.onload();
    assert.equal(plugin._ribbons.length, 1);
    assert.ok(plugin._commands.some((c) => c.id === "process-queue"));
    assert.ok(plugin._commands.some((c) => c.id === "add-barcode"));

    // Startup trigger processes the queued row
    app.workspace.triggerLayoutReady();
    await new Promise((r) => setTimeout(r, 80));
    assert.equal(calls.length, 1);
    assert.ok(calls[0].args.includes("process"));
    assert.ok(recordedNotices.some((n) => n.message.includes("1 created")));

    // Immediate self-write vault modify event should be ignored by cooldown + empty check
    app.vault.emit("modify", { path: "_inbox/media_queue.csv" });
    await new Promise((r) => setTimeout(r, 100));
    assert.equal(calls.length, 1);

    // Simulate new scan arriving after cooldown
    plugin.lastRunFinishedAt = 0;
    fs.appendFileSync(queueFile, "012345678905,movie,4K UHD,2026-12-27\n");
    app.vault.emit("modify", { path: "_inbox/media_queue.csv" });
    app.vault.emit("modify", { path: "_inbox/media_queue.csv" }); // debounced into single run
    await new Promise((r) => setTimeout(r, 150));
    assert.equal(calls.length, 2);

    // On-demand manual run executes even when queue is empty and reports empty queue
    const emptySummary = await plugin.processQueueNow({ manual: true });
    assert.equal(calls.length, 3);
    assert.equal(emptySummary.queued, 0);
    assert.ok(recordedNotices.some((n) => n.message === "UPC queue is empty."));

    // Status fetch works cleanly
    const status = await plugin.fetchStatus();
    assert.equal(status.notes.book, 1);
  } finally {
    plugin.onunload();
    fs.rmSync(vault, { recursive: true, force: true });
  }
});

test("plugin handles periodic timer checks and mid-run queue appends safely", async () => {
  const vault = makeTempVault();
  const queueFile = path.join(vault, "_inbox", "media_queue.csv");
  const app = makeMockApp(vault);
  const plugin = new ObsidianVaultQueuePlugin(app, { id: "obsidian-vault-queue" });
  plugin._savedData = {
    pythonPath: "/fake/python",
    envFilePath: "/fake/.env",
    workingDirectory: vault,
    debounceSeconds: 0.03,
    pollIntervalSeconds: 60,
    autoProcessOnStartup: false,
    watchFileChanges: true,
    enabled: true,
    showNotices: false,
  };

  let runCount = 0;
  plugin._execFile = (_bin, args, _opts, cb) => {
    if (!args.includes("process")) return;
    runCount += 1;
    const currentRun = runCount;
    setTimeout(() => {
      if (currentRun === 1) {
        // Simulate another barcode arriving mid-run before run 1 finishes
        fs.writeFileSync(
          queueFile,
          "barcode,media_type,format,timestamp\n9780141036144,book,Paperback,2026-12-27\n",
          "utf8"
        );
        app.vault.emit("modify", { path: "_inbox/media_queue.csv" });
      } else {
        fs.writeFileSync(queueFile, "barcode,media_type,format,timestamp\n", "utf8");
      }
      cb(
        null,
        JSON.stringify({
          queued: 1,
          created: 1,
          refreshed: 0,
          duplicates_skipped: 0,
          failed: 0,
          dry_run: false,
        }),
        ""
      );
    }, 30);
  };

  try {
    await plugin.onload();
    app.workspace.triggerLayoutReady();
    // Timer should have been registered
    assert.ok(plugin.pollTimerId !== null);

    // Timer tick on empty queue should NOT invoke CLI
    await plugin.processQueueNow({ manual: false, reason: "timer" });
    assert.equal(runCount, 0);

    // Append a row and trigger timer tick -> run 1 starts, mid-run append queues run 2
    fs.appendFileSync(queueFile, "9780441172719,book,Hardcover,2026-12-27\n");
    await plugin.processQueueNow({ manual: false, reason: "timer" });
    await new Promise((r) => setTimeout(r, 150));
    assert.equal(runCount, 2);
  } finally {
    plugin.onunload();
    assert.equal(plugin.pollTimerId, null);
    assert.equal(plugin.fsWatcher, null);
    fs.rmSync(vault, { recursive: true, force: true });
  }
});
