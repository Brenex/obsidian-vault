# iOS Shortcut Specification: obsidian-vault Scanner

Build this Shortcut on your iPhone (or iPad) in the Apple **Shortcuts** app so scanned barcodes land directly in `<VAULT_ROOT>/_inbox/media_queue.csv` and sync via iCloud Drive.

## Prerequisites
1. Run `obsidian-vault init-vault` so `<VAULT_ROOT>/_inbox/media_queue.csv` already exists in iCloud Drive with the header row:
   ```csv
   barcode,media_type,format,timestamp
   ```
2. Open the **Files** app on your iPhone once and navigate into `<YourVault>/_inbox/` so iOS FileProvider knows the folder exists locally.

## Shortcut Actions (Top to Bottom)

1. **Choose from Menu** — *Prompt:* `"Select Media Type"`
   - Menu items:
     - `auto (ISBN books)` *(fast path: automatically routes valid ISBN-10/ISBN-13 barcodes to `book`)*
     - `book`
     - `movie`
     - `music`
     - `game`
   - Inside each menu branch:
     - **Text**: set to `"auto"`, `"book"`, `"movie"`, `"music"`, or `"game"` → store in variable `MediaType` (or output of Menu).
     - *(Optional)* **Choose from List** / **Ask for Input** for `Format`:
       - `book`: `Hardcover`, `Paperback`, `Trade Paperback`, `Omnibus`, `(Skip)`
       - `movie`: `4K UHD`, `Blu-ray`, `DVD`, `Criterion`, `(Skip)`
       - `music`: `Vinyl`, `CD`, `Cassette`, `(Skip)`
       - `game`: `PS5`, `Switch`, `Xbox Series X`, `PC`, `(Skip)`
     - **Set Variable** `MediaFormat` (empty string if skipped).

2. **Repeat** (e.g., `50` times, or loop with confirmation):
   - **Scan QR/Barcode**
     - *(Tip: If you tap Cancel on the camera sheet, Shortcuts stops—or add a **Choose from Menu** `"Scan Another?"` with `"Yes"` / `"Done"` where `"Done"` triggers **Exit Loop / Stop** or skips the remaining steps cleanly without aborting the final `Get File` step!)*
     - **Recommended clean exit pattern:** Use **Wait** / **Menu** `"Action"` (`Scan Barcode`, `Finish & Sync`):
       - Under `Scan Barcode`:
         1. **Scan QR/Barcode** → outputs `Barcode`
         2. **Current Date** → **Format Date** (`Custom`: `yyyy-MM-dd'T'HH:mm:ssZZZZZ` for ISO-8601) → `ScanTimestamp`
         3. **Text**:
            ```text
            [Barcode],[MediaType],[MediaFormat],[ScanTimestamp]
            ```
            *(If `MediaFormat` could contain commas, wrap `"[MediaFormat]"` in double quotes.)*
         4. **Append to Text File**:
            - **Text**: the Text block above
            - **Service**: `iCloud Drive`
            - **File Path**: choose `<VAULT_ROOT>/_inbox` folder, filename `media_queue.csv`
            - **Make New Line**: **ON**
         5. **Get File (Inside Loop — Important!):**
            - **Service**: `iCloud Drive`
            - **File Path**: `<VAULT_ROOT>/_inbox/media_queue.csv`
            - *Why inside the loop?* If you tap **Cancel** on the `Scan QR/Barcode` camera sheet after scanning several items, Apple Shortcuts immediately aborts the shortcut without running actions after the loop. Placing **Get File** right after every **Append to Text File** guarantees every scan flushes to iCloud Drive even when you cancel out of the scanner.
       - Under `Finish & Sync`:
         - Exit/break out of the batch (or use **If** `ScanAgain == Done` skip scanning) so execution reaches Step 3!

3. **Trailing iCloud Sync Trigger (Belt-and-Suspenders):**
   - **Get File** (outside the loop, at the very end of the Shortcut)
     - **Service**: `iCloud Drive`
     - **File Path**: `<VAULT_ROOT>/_inbox/media_queue.csv`
   - *Why:* Ensures one final iCloud FileProvider coordination read when exiting via `Finish & Sync`.
