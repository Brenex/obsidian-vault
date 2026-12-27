"use strict";

const { execFile } = require("child_process");
const fs = require("fs");
const path = require("path");
const { Modal, Notice, Plugin, PluginSettingTab, Setting } = require("obsidian");

const DEFAULT_SETTINGS = {
  pythonPath: "",
  envFilePath: "",
  workingDirectory: "",
  queueFile: "_inbox/media_queue.csv",
  enabled: true,
  autoProcessOnStartup: true,
  watchFileChanges: true,
  debounceSeconds: 2,
  pollIntervalSeconds: 60,
  refreshExisting: false,
  showNotices: true,
};

const SELF_WRITE_COOLDOWN_MS = 1500;
const CLI_TIMEOUT_MS = 10 * 60 * 1000; // 10 min for large rate-limited batches
const MAX_CLI_BUFFER = 10 * 1024 * 1024;
const MACOS_DEFAULT_PATHS = [
  "/usr/bin",
  "/bin",
  "/usr/sbin",
  "/sbin",
  "/opt/homebrew/bin",
  "/usr/local/bin",
];

/**
 * Normalize a vault-relative path to forward slashes without leading "./" or "/".
 * @param {string} relPath
 * @returns {string}
 */
function normalizeVaultRelPath(relPath) {
  return String(relPath || "_inbox/media_queue.csv")
    .replace(/\\/g, "/")
    .replace(/^\.?\//, "")
    .trim();
}

/**
 * Check whether an Obsidian vault path or fs.watch filename matches the watched queue file
 * (including macOS iCloud placeholder ".<name>.icloud").
 * @param {string | null | undefined} changedNameOrPath
 * @param {string} queueRelPath
 * @returns {boolean}
 */
function isMatchingQueueEvent(changedNameOrPath, queueRelPath) {
  if (!changedNameOrPath) return false;
  const normalizedTarget = normalizeVaultRelPath(queueRelPath);
  const normalizedChanged = normalizeVaultRelPath(changedNameOrPath);
  const targetBase = path.posix.basename(normalizedTarget);
  const targetDir = path.posix.dirname(normalizedTarget);
  const icloudName = `.${targetBase}.icloud`;
  const icloudRel = targetDir && targetDir !== "." ? `${targetDir}/${icloudName}` : icloudName;

  return (
    normalizedChanged === normalizedTarget ||
    normalizedChanged === icloudRel ||
    normalizedChanged === targetBase ||
    normalizedChanged === icloudName
  );
}

/**
 * Inspect the queue CSV on disk (synchronously/lightweight) to see if there are pending rows
 * or an evicted macOS iCloud placeholder before spawning Python on automated triggers.
 * @param {string} vaultRoot
 * @param {string} queueRelPath
 * @returns {{ hasPending: boolean, pendingCount: number, evicted: boolean }}
 */
function inspectQueueFile(vaultRoot, queueRelPath) {
  const normalizedRel = normalizeVaultRelPath(queueRelPath);
  const absPath = path.join(vaultRoot, ...normalizedRel.split("/"));
  const placeholderPath = path.join(path.dirname(absPath), `.${path.basename(absPath)}.icloud`);

  if (fs.existsSync(placeholderPath)) {
    return { hasPending: true, pendingCount: 0, evicted: true };
  }

  if (!fs.existsSync(absPath)) {
    return { hasPending: false, pendingCount: 0, evicted: false };
  }

  try {
    const raw = fs.readFileSync(absPath, "utf8").replace(/^\uFEFF/, "");
    const lines = raw
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter((line) => line.length > 0);

    if (lines.length === 0) {
      return { hasPending: false, pendingCount: 0, evicted: false };
    }

    let dataRows = 0;
    for (let i = 0; i < lines.length; i++) {
      const lower = lines[i].toLowerCase();
      if (i === 0 && lower.startsWith("barcode,media_type")) {
        continue;
      }
      dataRows += 1;
    }

    return { hasPending: dataRows > 0, pendingCount: dataRows, evicted: false };
  } catch (err) {
    // If reading fails (e.g., transient iCloud coordination lock), let Python handle it.
    return { hasPending: true, pendingCount: 0, evicted: false };
  }
}

/**
 * Build CLI arguments for `python -m obsidian_vault <subcommand> ...`.
 * @param {string} subcommand
 * @param {{ vaultRoot: string, envFilePath?: string, extraArgs?: string[] }} options
 * @returns {string[]}
 */
function buildCliArgs(subcommand, { vaultRoot, envFilePath = "", extraArgs = [] }) {
  const args = ["-m", "obsidian_vault", subcommand, "--vault", vaultRoot];
  const trimmedEnv = String(envFilePath || "").trim();
  if (trimmedEnv) {
    args.push("--env-file", trimmedEnv);
  }
  if (Array.isArray(extraArgs) && extraArgs.length > 0) {
    args.push(...extraArgs);
  }
  return args;
}

/**
 * Parse a JSON object emitted by `--json` CLI commands, tolerating any leading non-JSON lines.
 * @param {string} stdout
 * @returns {Record<string, any>}
 */
function parseJsonOutput(stdout) {
  const trimmed = String(stdout || "").trim();
  if (!trimmed) {
    throw new Error("CLI returned empty output.");
  }
  try {
    return JSON.parse(trimmed);
  } catch (_) {
    const lines = trimmed
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean);
    for (let i = lines.length - 1; i >= 0; i--) {
      if (lines[i].startsWith("{") && lines[i].endsWith("}")) {
        return JSON.parse(lines[i]);
      }
    }
    throw new Error(`Unexpected CLI output: ${trimmed.slice(0, 200)}`);
  }
}

/**
 * Format a human-readable summary string from `obsidian-vault process --json`.
 * @param {{ queued?: number, created?: number, refreshed?: number, duplicates_skipped?: number, failed?: number }} summary
 * @returns {string}
 */
function formatProcessSummary(summary) {
  const queued = Number(summary.queued || 0);
  if (queued === 0) {
    return "UPC queue is empty.";
  }
  const parts = [];
  if (summary.created) parts.push(`${summary.created} created`);
  if (summary.refreshed) parts.push(`${summary.refreshed} refreshed`);
  if (summary.duplicates_skipped) parts.push(`${summary.duplicates_skipped} skipped`);
  if (summary.failed) parts.push(`${summary.failed} failed`);
  return `UPC queue processed (${queued}): ${parts.join(", ") || "done"}.`;
}

/**
 * Build a subprocess environment with standard macOS / Homebrew paths included so `brctl` works.
 * @param {NodeJS.ProcessEnv} baseEnv
 * @returns {NodeJS.ProcessEnv}
 */
function buildSubprocessEnv(baseEnv = process.env) {
  const currentPath = baseEnv.PATH || "";
  const segments = currentPath.split(path.delimiter).filter(Boolean);
  for (const dir of MACOS_DEFAULT_PATHS) {
    if (!segments.includes(dir)) {
      segments.push(dir);
    }
  }
  return {
    ...baseEnv,
    PATH: segments.join(path.delimiter),
    PYTHONUNBUFFERED: "1",
  };
}

class AddBarcodeModal extends Modal {
  /**
   * @param {import("obsidian").App} app
   * @param {(payload: { barcode: string, mediaType: string, format: string, refresh: boolean }) => Promise<void>} onSubmit
   */
  constructor(app, onSubmit) {
    super(app);
    this.onSubmit = onSubmit;
    this.barcode = "";
    this.mediaType = "auto";
    this.format = "";
    this.refresh = false;
  }

  onOpen() {
    const { contentEl } = this;
    contentEl.empty();
    contentEl.createEl("h2", { text: "Add Barcode to Vault" });

    new Setting(contentEl)
      .setName("Barcode (UPC / EAN / ISBN)")
      .setDesc("Enter or paste a barcode to enrich and catalog directly.")
      .addText((text) => {
        text.setPlaceholder("e.g. 9780441172719").onChange((value) => {
          this.barcode = value.trim();
        });
        setTimeout(() => text.inputEl.focus(), 10);
      });

    new Setting(contentEl)
      .setName("Media type")
      .setDesc("Auto detects ISBN-10/13 as book; specify type for UPC/EAN barcodes.")
      .addDropdown((dropdown) => {
        dropdown
          .addOption("auto", "Auto (ISBN -> Book)")
          .addOption("book", "Book")
          .addOption("movie", "Movie / TV")
          .addOption("music", "Music")
          .addOption("game", "Video Game")
          .setValue(this.mediaType)
          .onChange((value) => {
            this.mediaType = value;
          });
      });

    new Setting(contentEl)
      .setName("Format (optional)")
      .setDesc("e.g. Hardcover, 4K UHD, Blu-ray, Vinyl, CD, PS5, Switch 2")
      .addText((text) => {
        text.setPlaceholder("Optional physical format").onChange((value) => {
          this.format = value.trim();
        });
      });

    new Setting(contentEl)
      .setName("Refresh if already cataloged")
      .setDesc("Update metadata and cover art while preserving status, loan, rating, and notes.")
      .addToggle((toggle) => {
        toggle.setValue(this.refresh).onChange((value) => {
          this.refresh = value;
        });
      });

    const actions = contentEl.createDiv({ cls: "ovq-modal-actions" });
    const cancelBtn = actions.createEl("button", { text: "Cancel" });
    cancelBtn.addEventListener("click", () => this.close());

    const submitBtn = actions.createEl("button", { text: "Catalog Barcode", cls: "mod-cta" });
    submitBtn.addEventListener("click", async () => {
      if (!this.barcode) {
        new Notice("Please enter a barcode.");
        return;
      }
      submitBtn.disabled = true;
      submitBtn.setText("Cataloging...");
      try {
        await this.onSubmit({
          barcode: this.barcode,
          mediaType: this.mediaType,
          format: this.format,
          refresh: this.refresh,
        });
        this.close();
      } finally {
        submitBtn.disabled = false;
        submitBtn.setText("Catalog Barcode");
      }
    });
  }

  onClose() {
    this.contentEl.empty();
  }
}

class ObsidianVaultQueueSettingTab extends PluginSettingTab {
  /**
   * @param {import("obsidian").App} app
   * @param {ObsidianVaultQueuePlugin} plugin
   */
  constructor(app, plugin) {
    super(app, plugin);
    this.plugin = plugin;
  }

  display() {
    const { containerEl } = this;
    containerEl.empty();

    containerEl.createEl("h2", { text: "Obsidian Vault Queue" });
    containerEl.createEl("p", {
      text:
        "Processes synced UPC/ISBN rows from _inbox/media_queue.csv while Obsidian is open — " +
        "on startup, on file changes, on a timer, or on demand.",
    });

    containerEl.createEl("h3", { text: "Automation" });

    new Setting(containerEl)
      .setName("Enable automatic queue syncing")
      .setDesc("Master switch for startup processing, file watching, and periodic timer.")
      .addToggle((toggle) =>
        toggle.setValue(this.plugin.settings.enabled).onChange(async (value) => {
          this.plugin.settings.enabled = value;
          await this.plugin.saveSettings();
          this.plugin.restartAutomation();
        })
      );

    new Setting(containerEl)
      .setName("Process queue when Obsidian opens")
      .setDesc("Check _inbox/media_queue.csv automatically after Obsidian finishes loading.")
      .addToggle((toggle) =>
        toggle.setValue(this.plugin.settings.autoProcessOnStartup).onChange(async (value) => {
          this.plugin.settings.autoProcessOnStartup = value;
          await this.plugin.saveSettings();
        })
      );

    new Setting(containerEl)
      .setName("Watch queue file for changes")
      .setDesc(
        "Watch both Obsidian vault events and the _inbox folder (including iCloud placeholders) " +
          "to process newly synced UPCs automatically."
      )
      .addToggle((toggle) =>
        toggle.setValue(this.plugin.settings.watchFileChanges).onChange(async (value) => {
          this.plugin.settings.watchFileChanges = value;
          await this.plugin.saveSettings();
          this.plugin.restartAutomation();
        })
      );

    new Setting(containerEl)
      .setName("File-change debounce (seconds)")
      .setDesc("Wait briefly after an iCloud sync write before reading the queue CSV.")
      .addText((text) =>
        text
          .setPlaceholder("2")
          .setValue(String(this.plugin.settings.debounceSeconds))
          .onChange(async (value) => {
            const parsed = Number(value);
            if (!Number.isNaN(parsed) && parsed >= 0) {
              this.plugin.settings.debounceSeconds = parsed;
              await this.plugin.saveSettings();
            }
          })
      );

    new Setting(containerEl)
      .setName("Periodic timer interval (seconds)")
      .setDesc("How often to check for synced UPCs while Obsidian is open. Set to 0 to disable.")
      .addText((text) =>
        text
          .setPlaceholder("60")
          .setValue(String(this.plugin.settings.pollIntervalSeconds))
          .onChange(async (value) => {
            const parsed = Number(value);
            if (!Number.isNaN(parsed) && parsed >= 0) {
              this.plugin.settings.pollIntervalSeconds = parsed;
              await this.plugin.saveSettings();
              this.plugin.restartAutomation();
            }
          })
      );

    new Setting(containerEl)
      .setName("Refresh existing notes during queue runs")
      .setDesc(
        "Pass --refresh when processing the queue (preserves status, loaned_to, rating, and notes)."
      )
      .addToggle((toggle) =>
        toggle.setValue(this.plugin.settings.refreshExisting).onChange(async (value) => {
          this.plugin.settings.refreshExisting = value;
          await this.plugin.saveSettings();
        })
      );

    new Setting(containerEl)
      .setName("Show Obsidian notices")
      .setDesc("Display pop-up notices when items are cataloged or errors occur.")
      .addToggle((toggle) =>
        toggle.setValue(this.plugin.settings.showNotices).onChange(async (value) => {
          this.plugin.settings.showNotices = value;
          await this.plugin.saveSettings();
        })
      );

    containerEl.createEl("h3", { text: "obsidian-vault CLI Paths" });

    new Setting(containerEl)
      .setName("Python executable path")
      .setDesc("Full path to the obsidian-vault virtualenv python (auto-filled by install-plugin).")
      .addText((text) =>
        text
          .setPlaceholder("/path/to/obsidian-vault/.venv/bin/python")
          .setValue(this.plugin.settings.pythonPath)
          .onChange(async (value) => {
            this.plugin.settings.pythonPath = value.trim();
            await this.plugin.saveSettings();
          })
      );

    new Setting(containerEl)
      .setName("Environment file (.env) path")
      .setDesc("Path to the .env file holding your API keys and pipeline settings.")
      .addText((text) =>
        text
          .setPlaceholder("/path/to/obsidian-vault/.env")
          .setValue(this.plugin.settings.envFilePath)
          .onChange(async (value) => {
            this.plugin.settings.envFilePath = value.trim();
            await this.plugin.saveSettings();
          })
      );

    new Setting(containerEl)
      .setName("Working directory")
      .setDesc("Optional repository directory used as the subprocess cwd.")
      .addText((text) =>
        text
          .setPlaceholder("/path/to/obsidian-vault")
          .setValue(this.plugin.settings.workingDirectory)
          .onChange(async (value) => {
            this.plugin.settings.workingDirectory = value.trim();
            await this.plugin.saveSettings();
          })
      );

    new Setting(containerEl)
      .setName("Queue CSV path (relative to vault)")
      .setDesc("Default: _inbox/media_queue.csv")
      .addText((text) =>
        text
          .setPlaceholder("_inbox/media_queue.csv")
          .setValue(this.plugin.settings.queueFile)
          .onChange(async (value) => {
            this.plugin.settings.queueFile = normalizeVaultRelPath(value || "_inbox/media_queue.csv");
            await this.plugin.saveSettings();
            this.plugin.restartAutomation();
          })
      );

    containerEl.createEl("h3", { text: "On-Demand Actions" });

    let outputEl = null;
    const renderOutput = (text, isError = false) => {
      if (!outputEl) {
        outputEl = containerEl.createDiv({ cls: "ovq-settings-output" });
      }
      outputEl.setText(text);
      outputEl.toggleClass("is-error", isError);
    };

    new Setting(containerEl)
      .setName("Process synced UPC queue now")
      .setDesc("Immediately triggers iCloud download check and processes _inbox/media_queue.csv.")
      .addButton((btn) =>
        btn
          .setButtonText("Process Queue")
          .setCta()
          .onClick(async () => {
            btn.setDisabled(true);
            try {
              const summary = await this.plugin.processQueueNow({ manual: true, rethrow: true });
              if (summary) {
                renderOutput(formatProcessSummary(summary), false);
              }
            } catch (err) {
              renderOutput(String(err.message || err), true);
            } finally {
              btn.setDisabled(false);
            }
          })
      );

    new Setting(containerEl)
      .setName("Check CLI & queue status")
      .setDesc("Verifies Python CLI connectivity and reports queue counts and UPCitemdb quota.")
      .addButton((btn) =>
        btn.setButtonText("Check Status").onClick(async () => {
          btn.setDisabled(true);
          try {
            const status = await this.plugin.fetchStatus();
            const notesSummary = Object.entries(status.notes || {})
              .map(([k, v]) => `${k}: ${v}`)
              .join(", ");
            renderOutput(
              [
                `Vault: ${status.vault_root}`,
                `Queued: ${status.queued} | Processed: ${status.processed} | Failed: ${status.failed}`,
                `Library: ${notesSummary}`,
                `UPCitemdb quota: ${status.upcitemdb_remaining} / ${status.upcitemdb_limit} remaining`,
              ].join("\n"),
              false
            );
          } catch (err) {
            renderOutput(String(err.message || err), true);
          } finally {
            btn.setDisabled(false);
          }
        })
      );
  }
}

class ObsidianVaultQueuePlugin extends Plugin {
  constructor(app, manifest) {
    super(app, manifest);
    this.settings = { ...DEFAULT_SETTINGS };
    this.statusBarEl = null;
    this.fsWatcher = null;
    this.pollTimerId = null;
    this.debounceTimerId = null;
    this.statusResetTimerId = null;
    this.isRunning = false;
    this.pendingRerun = false;
    this.lastRunFinishedAt = 0;
    this.consecutiveZeroDrainRuns = 0;
    this._execFile = execFile;
  }

  async onload() {
    await this.loadSettings();

    // Ribbon icon for one-click on-demand sync
    this.addRibbonIcon("scan-barcode", "Process synced UPC queue", () => {
      this.processQueueNow({ manual: true });
    });

    // Clickable status bar item
    this.statusBarEl = this.addStatusBarItem();
    this.statusBarEl.addClass("ovq-status-bar");
    this.statusBarEl.setAttr("aria-label", "Click to process synced UPC queue");
    this.statusBarEl.addEventListener("click", () => {
      this.processQueueNow({ manual: true });
    });

    // Command palette commands
    this.addCommand({
      id: "process-queue",
      name: "Process UPC queue now",
      callback: () => {
        this.processQueueNow({ manual: true });
      },
    });

    this.addCommand({
      id: "process-queue-refresh",
      name: "Process UPC queue (refresh existing notes)",
      callback: () => {
        this.processQueueNow({ manual: true, refresh: true });
      },
    });

    this.addCommand({
      id: "retry-failed",
      name: "Retry failed UPCs and process queue",
      callback: () => {
        this.retryFailedAndProcess();
      },
    });

    this.addCommand({
      id: "add-barcode",
      name: "Add barcode directly...",
      callback: () => {
        new AddBarcodeModal(this.app, async (payload) => {
          await this.addSingleBarcode(payload);
        }).open();
      },
    });

    this.addCommand({
      id: "show-status",
      name: "Show UPC queue status",
      callback: () => {
        this.showStatusNotice();
      },
    });

    this.addCommand({
      id: "toggle-auto-watch",
      name: "Toggle automatic queue watcher & timer",
      callback: async () => {
        this.settings.enabled = !this.settings.enabled;
        await this.saveSettings();
        this.restartAutomation();
        new Notice(
          this.settings.enabled
            ? "Obsidian Vault Queue: Automatic watching & timer enabled."
            : "Obsidian Vault Queue: Automatic watching & timer paused."
        );
      },
    });

    // Settings tab
    this.addSettingTab(new ObsidianVaultQueueSettingTab(this.app, this));

    // Obsidian Vault events (cleaned up automatically via registerEvent)
    this.registerEvent(
      this.app.vault.on("modify", (file) => this._handleVaultFileEvent(file && file.path))
    );
    this.registerEvent(
      this.app.vault.on("create", (file) => this._handleVaultFileEvent(file && file.path))
    );
    this.registerEvent(
      this.app.vault.on("rename", (file, oldPath) => {
        this._handleVaultFileEvent(file && file.path);
        this._handleVaultFileEvent(oldPath);
      })
    );

    // Wait until Obsidian finishes loading layout & vault before triggering startup run
    this.app.workspace.onLayoutReady(() => {
      this.restartAutomation();
      if (this.settings.enabled && this.settings.autoProcessOnStartup) {
        this.processQueueNow({ manual: false, reason: "startup" });
      }
    });
  }

  onunload() {
    this._stopAutomation();
    if (this.statusResetTimerId) {
      clearTimeout(this.statusResetTimerId);
      this.statusResetTimerId = null;
    }
  }

  async loadSettings() {
    const saved = await this.loadData();
    this.settings = {
      ...DEFAULT_SETTINGS,
      ...(saved && typeof saved === "object" ? saved : {}),
    };
    this.settings.queueFile = normalizeVaultRelPath(this.settings.queueFile);
  }

  async saveSettings() {
    await this.saveData(this.settings);
  }

  /**
   * Resolve the absolute filesystem path to the active Obsidian vault.
   * @returns {string}
   */
  getVaultBasePath() {
    const adapter = this.app && this.app.vault && this.app.vault.adapter;
    if (adapter && typeof adapter.getBasePath === "function") {
      return adapter.getBasePath();
    }
    if (adapter && typeof adapter.basePath === "string") {
      return adapter.basePath;
    }
    throw new Error("Unable to determine local vault path (desktop FileSystemAdapter required).");
  }

  restartAutomation() {
    this._stopAutomation();
    this.refreshStatusBar();

    if (!this.settings.enabled) {
      return;
    }

    if (this.settings.watchFileChanges) {
      this._startFsWatcher();
    }

    const pollSeconds = Number(this.settings.pollIntervalSeconds || 0);
    if (pollSeconds > 0) {
      const intervalMs = Math.max(5, pollSeconds) * 1000;
      this.pollTimerId = setInterval(() => {
        this.processQueueNow({ manual: false, reason: "timer" });
      }, intervalMs);
    }
  }

  _stopAutomation() {
    if (this.pollTimerId) {
      clearInterval(this.pollTimerId);
      this.pollTimerId = null;
    }
    if (this.debounceTimerId) {
      clearTimeout(this.debounceTimerId);
      this.debounceTimerId = null;
    }
    if (this.fsWatcher) {
      try {
        this.fsWatcher.close();
      } catch (_) {
        // Ignore close errors
      }
      this.fsWatcher = null;
    }
  }

  _startFsWatcher() {
    let vaultRoot;
    try {
      vaultRoot = this.getVaultBasePath();
    } catch (_) {
      return;
    }
    const queueRel = normalizeVaultRelPath(this.settings.queueFile);
    const inboxDir = path.dirname(path.join(vaultRoot, ...queueRel.split("/")));
    if (!fs.existsSync(inboxDir)) {
      return;
    }

    try {
      this.fsWatcher = fs.watch(inboxDir, { persistent: false }, (_eventType, filename) => {
        if (!filename) return;
        this._handleQueueChangeEvent(String(filename));
      });
      this.fsWatcher.on("error", (err) => {
        console.warn("[obsidian-vault-queue] fs.watch error:", err);
      });
    } catch (err) {
      console.warn("[obsidian-vault-queue] Could not start fs.watch on inbox:", err);
    }
  }

  _handleVaultFileEvent(vaultPath) {
    if (!this.settings.enabled || !this.settings.watchFileChanges) {
      return;
    }
    if (!vaultPath) return;
    this._handleQueueChangeEvent(vaultPath);
  }

  _handleQueueChangeEvent(changedNameOrPath) {
    if (!this.settings.enabled || !this.settings.watchFileChanges) {
      return;
    }
    if (!isMatchingQueueEvent(changedNameOrPath, this.settings.queueFile)) {
      return;
    }

    if (!this.fsWatcher && this.settings.watchFileChanges) {
      this._startFsWatcher();
    }

    // Suppress echo events caused by our own atomic drain write
    if (!this.isRunning && Date.now() - this.lastRunFinishedAt < SELF_WRITE_COOLDOWN_MS) {
      return;
    }

    if (this.isRunning) {
      this.pendingRerun = true;
      return;
    }

    this._scheduleDebouncedProcess("watch");
  }

  _scheduleDebouncedProcess(reason) {
    if (this.debounceTimerId) {
      clearTimeout(this.debounceTimerId);
    }
    const delayMs = Math.max(0, Number(this.settings.debounceSeconds || 0)) * 1000;
    this.debounceTimerId = setTimeout(() => {
      this.debounceTimerId = null;
      this.processQueueNow({ manual: false, reason });
    }, delayMs);
  }

  _setStatusBar(text, cssClass = "") {
    if (!this.statusBarEl) return;
    this.statusBarEl.setText(text);
    this.statusBarEl.removeClass(
      "ovq-status-syncing",
      "ovq-status-queued",
      "ovq-status-success",
      "ovq-status-error",
      "ovq-status-paused"
    );
    if (cssClass) {
      this.statusBarEl.addClass(cssClass);
    }
  }

  refreshStatusBar() {
    if (this.isRunning) {
      this._setStatusBar("UPC: Syncing...", "ovq-status-syncing");
      return;
    }
    if (!this.settings.enabled) {
      this._setStatusBar("UPC: Paused", "ovq-status-paused");
      return;
    }
    try {
      const state = inspectQueueFile(this.getVaultBasePath(), this.settings.queueFile);
      if (state.evicted) {
        this._setStatusBar("UPC: Syncing iCloud...", "ovq-status-queued");
      } else if (state.pendingCount > 0) {
        this._setStatusBar(`UPC: ${state.pendingCount} queued`, "ovq-status-queued");
      } else {
        this._setStatusBar("UPC: Idle");
      }
    } catch (_) {
      this._setStatusBar("UPC: Idle");
    }
  }

  /**
   * Execute `python -m obsidian_vault <subcommand>` and parse JSON stdout.
   * @param {string} subcommand
   * @param {string[]} [extraArgs]
   * @returns {Promise<Record<string, any>>}
   */
  runCliJson(subcommand, extraArgs = []) {
    const pythonPath = String(this.settings.pythonPath || "").trim();
    if (!pythonPath) {
      return Promise.reject(
        new Error(
          "Python executable path is not configured. Run `obsidian-vault install-plugin` " +
            "or set it in Settings → Obsidian Vault Queue."
        )
      );
    }

    const vaultRoot = this.getVaultBasePath();
    const args = buildCliArgs(subcommand, {
      vaultRoot,
      envFilePath: this.settings.envFilePath,
      extraArgs: [...extraArgs, "--json"],
    });

    const cwd = String(this.settings.workingDirectory || "").trim() || vaultRoot;
    const execOpts = {
      cwd: fs.existsSync(cwd) ? cwd : vaultRoot,
      env: buildSubprocessEnv(process.env),
      timeout: CLI_TIMEOUT_MS,
      maxBuffer: MAX_CLI_BUFFER,
    };

    return new Promise((resolve, reject) => {
      this._execFile(pythonPath, args, execOpts, (error, stdout, stderr) => {
        if (error) {
          // Some CLI commands (like `add --json`) emit structured JSON error payloads on exit 1
          try {
            const parsedErr = parseJsonOutput(stdout);
            if (parsedErr && parsedErr.reason) {
              reject(new Error(`${parsedErr.error_code || "error"}: ${parsedErr.reason}`));
              return;
            }
          } catch (_) {
            // Fall through to generic stderr error
          }
          const detail = String(stderr || stdout || error.message || error).trim();
          reject(new Error(`obsidian-vault ${subcommand} failed: ${detail}`));
          return;
        }
        try {
          resolve(parseJsonOutput(stdout));
        } catch (parseErr) {
          reject(parseErr);
        }
      });
    });
  }

  /**
   * Process _inbox/media_queue.csv via the obsidian-vault Python CLI.
   * @param {{ manual?: boolean, refresh?: boolean, reason?: string, rethrow?: boolean }} [options]
   * @returns {Promise<Record<string, any> | null>}
   */
  async processQueueNow({
    manual = false,
    refresh = undefined,
    reason = "manual",
    rethrow = false,
  } = {}) {
    if (this.isRunning) {
      if (manual) {
        new Notice("UPC queue sync is already running...");
      } else {
        this.pendingRerun = true;
      }
      return null;
    }

    const vaultRoot = this.getVaultBasePath();
    if (!manual) {
      const state = inspectQueueFile(vaultRoot, this.settings.queueFile);
      if (!state.hasPending) {
        this.consecutiveZeroDrainRuns = 0;
        this.refreshStatusBar();
        return null;
      }
    }

    this.isRunning = true;
    this.pendingRerun = false;
    this._setStatusBar("UPC: Syncing...", "ovq-status-syncing");

    const useRefresh = refresh !== undefined ? Boolean(refresh) : Boolean(this.settings.refreshExisting);
    const extraArgs = useRefresh ? ["--refresh"] : [];

    try {
      const summary = await this.runCliJson("process", extraArgs);
      this.lastRunFinishedAt = Date.now();

      const queued = Number(summary.queued || 0);
      const created = Number(summary.created || 0);
      const refreshed = Number(summary.refreshed || 0);
      const failed = Number(summary.failed || 0);

      if (queued > 0) {
        this.consecutiveZeroDrainRuns = 0;
        if (this.settings.showNotices || manual) {
          new Notice(formatProcessSummary(summary), failed > 0 ? 8000 : 5000);
        }
        const badgeText =
          created + refreshed > 0
            ? `UPC: +${created + refreshed}${failed > 0 ? ` (${failed} err)` : ""}`
            : failed > 0
              ? `UPC: ${failed} failed`
              : "UPC: Synced";
        this._setStatusBar(badgeText, failed > 0 ? "ovq-status-error" : "ovq-status-success");
        if (this.statusResetTimerId) clearTimeout(this.statusResetTimerId);
        this.statusResetTimerId = setTimeout(() => {
          this.statusResetTimerId = null;
          this.refreshStatusBar();
        }, 6000);
      } else {
        this.consecutiveZeroDrainRuns += 1;
        if (manual) {
          new Notice("UPC queue is empty.");
        }
        this.refreshStatusBar();
      }

      return summary;
    } catch (err) {
      this.lastRunFinishedAt = Date.now();
      console.error(`[obsidian-vault-queue] process failed (${reason}):`, err);
      this._setStatusBar("UPC: Error", "ovq-status-error");
      if (this.settings.showNotices || manual) {
        new Notice(String(err.message || err), 8000);
      }
      if (rethrow) {
        throw err;
      }
      return null;
    } finally {
      this.isRunning = false;

      // If new rows arrived mid-run, schedule one debounced follow-up check
      if (this.pendingRerun && this.consecutiveZeroDrainRuns < 2) {
        this.pendingRerun = false;
        const postState = inspectQueueFile(vaultRoot, this.settings.queueFile);
        if (postState.hasPending) {
          this._scheduleDebouncedProcess("mid-run-append");
        }
      } else {
        this.pendingRerun = false;
      }
    }
  }

  async retryFailedAndProcess() {
    if (this.isRunning) {
      new Notice("UPC queue sync is already running...");
      return;
    }
    try {
      this._setStatusBar("UPC: Re-queuing...", "ovq-status-syncing");
      const retryResult = await this.runCliJson("retry-failed");
      const requeued = Number(retryResult.requeued || 0);
      if (requeued === 0) {
        new Notice("No failed UPCs to retry.");
        this.refreshStatusBar();
        return;
      }
      new Notice(`Re-queued ${requeued} failed row(s). Processing...`);
      await this.processQueueNow({ manual: true, reason: "retry-failed" });
    } catch (err) {
      console.error("[obsidian-vault-queue] retry-failed error:", err);
      this._setStatusBar("UPC: Error", "ovq-status-error");
      new Notice(String(err.message || err), 8000);
    }
  }

  async addSingleBarcode({ barcode, mediaType = "auto", format = "", refresh = false }) {
    const extraArgs = [barcode, "--type", mediaType || "auto"];
    if (format) {
      extraArgs.push("--format", format);
    }
    if (refresh) {
      extraArgs.push("--refresh");
    }
    try {
      this._setStatusBar("UPC: Cataloging...", "ovq-status-syncing");
      const result = await this.runCliJson("add", extraArgs);
      new Notice(`Cataloged (${result.action}): ${result.note_path}`, 6000);
      this.refreshStatusBar();
      return result;
    } catch (err) {
      console.error("[obsidian-vault-queue] add barcode failed:", err);
      this._setStatusBar("UPC: Error", "ovq-status-error");
      new Notice(String(err.message || err), 8000);
      throw err;
    }
  }

  async fetchStatus() {
    return this.runCliJson("status");
  }

  async showStatusNotice() {
    try {
      const status = await this.fetchStatus();
      const totalNotes = Object.values(status.notes || {}).reduce((acc, n) => acc + Number(n || 0), 0);
      new Notice(
        `UPC Queue: ${status.queued} queued, ${status.failed} failed | ` +
          `${totalNotes} catalog notes | ` +
          `UPCitemdb quota: ${status.upcitemdb_remaining}/${status.upcitemdb_limit}`,
        7000
      );
    } catch (err) {
      new Notice(String(err.message || err), 8000);
    }
  }
}

ObsidianVaultQueuePlugin._internals = {
  DEFAULT_SETTINGS,
  SELF_WRITE_COOLDOWN_MS,
  normalizeVaultRelPath,
  isMatchingQueueEvent,
  inspectQueueFile,
  buildCliArgs,
  parseJsonOutput,
  formatProcessSummary,
  buildSubprocessEnv,
  AddBarcodeModal,
  ObsidianVaultQueueSettingTab,
};
ObsidianVaultQueuePlugin.default = ObsidianVaultQueuePlugin;

module.exports = ObsidianVaultQueuePlugin;
