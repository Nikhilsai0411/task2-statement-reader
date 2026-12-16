(() => {
  const dropZone = document.getElementById("drop-zone");
  const fileInput = document.getElementById("file-input");
  const dbPill = document.getElementById("db-pill");
  const filesList = document.getElementById("files-list");
  const viewAllRowsBtn = document.getElementById("view-all-rows-btn");
  const detailTitle = document.getElementById("detail-title");
  const detailSubtitle = document.getElementById("detail-subtitle");
  const downloadCsvLink = document.getElementById("download-csv-link");
  const detailBanner = document.getElementById("detail-banner");
  const mappingStrip = document.getElementById("mapping-strip");
  const rowsTbody = document.getElementById("rows-tbody");

  const state = {
    uploadEvents: [], // Session uploads (includes failed & duplicate attempts)
    storedStatements: [],
    totalRowsStored: 0,
    activeKey: null,
  };

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  async function refreshFromDb() {
    const resp = await fetch("/api/statements");
    const data = await resp.json();
    state.storedStatements = data.statements || [];
    state.totalRowsStored = data.total_rows_stored || 0;
    dbPill.textContent = `${state.storedStatements.length} statement(s) · ${state.totalRowsStored} row(s) stored`;
    renderFilesList();
  }

  function buildCombinedList() {
    const items = [];
    const seenStatementIds = new Set();

    // Show recent session uploads (success, duplicate, failed)
    for (const ev of state.uploadEvents) {
      items.push(ev);
      if (ev.status === "success" && ev.statement_id) {
        seenStatementIds.add(ev.statement_id);
      }
    }

    // Show previously stored statements from DB not already in session upload events
    for (const stmt of state.storedStatements) {
      if (seenStatementIds.has(stmt.id)) continue;
      items.push({
        key: `db-${stmt.id}`,
        status: "success",
        filename: stmt.filename,
        statement_id: stmt.id,
        row_count: stmt.row_count,
        attempts_used: stmt.attempts_used,
        detected_order: stmt.detected_order,
        mapping: stmt.mapping,
        uploaded_at: stmt.uploaded_at,
      });
    }
    return items;
  }

  function renderFilesList() {
    const items = buildCombinedList();
    if (items.length === 0) {
      filesList.innerHTML = `<div class="empty-state">No statements uploaded yet.</div>`;
      return;
    }

    filesList.innerHTML = items
      .map((item) => {
        const badgeClass =
          item.status === "success"
            ? "status-success"
            : item.status === "duplicate"
              ? "status-duplicate"
              : "status-failed";
        const badgeText =
          item.status === "success"
            ? "Imported"
            : item.status === "duplicate"
              ? "Duplicate"
              : "Failed";
        const meta =
          item.status === "success"
            ? `${item.row_count} row(s) · validated on attempt ${item.attempts_used} (${item.detected_order.replace("_", " ")})`
            : item.status === "duplicate"
              ? `0 new rows stored (matches ${escapeHtml(item.existing_filename)})`
              : "0 rows saved to database";

        const reasonBlock =
          item.status === "failed"
            ? `<div class="file-reason">${escapeHtml(item.reason)}</div>`
            : item.status === "duplicate"
              ? `<div class="file-reason dup-reason">${escapeHtml(item.reason)}</div>`
              : "";

        return `
          <div class="file-item ${state.activeKey === item.key ? "active" : ""}" data-key="${escapeHtml(item.key)}">
            <div class="file-item-top">
              <span class="file-name">${escapeHtml(item.filename)}</span>
              <span class="status-badge ${badgeClass}">${badgeText}</span>
            </div>
            <div class="file-meta">${meta}</div>
            ${reasonBlock}
          </div>
        `;
      })
      .join("");

    filesList.querySelectorAll(".file-item").forEach((el) => {
      el.addEventListener("click", () => {
        const key = el.getAttribute("data-key");
        const selected = items.find((i) => i.key === key);
        if (selected) {
          selectItem(selected);
        }
      });
    });
  }

  async function selectItem(item) {
    state.activeKey = item.key;
    renderFilesList();

    detailBanner.hidden = true;
    mappingStrip.hidden = true;
    downloadCsvLink.hidden = true;

    if (item.status === "failed") {
      detailTitle.textContent = item.filename;
      detailSubtitle.textContent = "Failed validation — nothing saved from this file";
      const attemptsHtml =
        item.attempts && item.attempts.length
          ? `<ul class="attempt-list">${item.attempts
              .map((a) => `<li><strong>Attempt ${a.attempt}:</strong> ${escapeHtml(a.reason)}</li>`)
              .join("")}</ul>`
          : "";
      detailBanner.className = "detail-banner banner-failed";
      detailBanner.innerHTML = `<strong>Reason:</strong> ${escapeHtml(item.reason)}${attemptsHtml}`;
      detailBanner.hidden = false;
      rowsTbody.innerHTML = `<tr><td colspan="8" class="empty-cell">No rows stored because validation failed.</td></tr>`;
      return;
    }

    let rows = item.rows;
    let mapping = item.mapping;
    const stmtId = item.statement_id;

    if (!rows && stmtId) {
      const resp = await fetch(`/api/statements/${stmtId}`);
      const full = await resp.json();
      rows = full.rows || [];
      mapping = full.mapping || {};
    }

    detailTitle.textContent = item.filename;
    detailSubtitle.textContent =
      item.status === "duplicate"
        ? `Duplicate of '${item.existing_filename}' — showing existing ${rows.length} stored row(s)`
        : `${rows.length} normalized row(s) in original file order`;

    if (item.status === "duplicate") {
      detailBanner.className = "detail-banner banner-duplicate";
      detailBanner.innerHTML = `<strong>Duplicate skipped:</strong> ${escapeHtml(item.reason)}`;
      detailBanner.hidden = false;
    }

    if (stmtId) {
      downloadCsvLink.href = `/api/statements/${stmtId}/csv`;
      downloadCsvLink.hidden = false;
    }

    if (mapping && Object.keys(mapping).length > 0) {
      mappingStrip.innerHTML = Object.entries(mapping)
        .map(
          ([col, lbl]) =>
            `<span class="map-chip">${escapeHtml(col)} &rarr; <strong>${escapeHtml(lbl)}</strong></span>`
        )
        .join("");
      mappingStrip.hidden = false;
    }

    renderRowsTable(rows || []);
  }

  function renderRowsTable(rows) {
    if (!rows.length) {
      rowsTbody.innerHTML = `<tr><td colspan="8" class="empty-cell">No rows to display.</td></tr>`;
      return;
    }
    rowsTbody.innerHTML = rows
      .map(
        (r, idx) => `
        <tr>
          <td class="mono">${idx + 1}</td>
          <td class="mono">${escapeHtml(r.txn_date)}</td>
          <td class="mono">${escapeHtml(r.value_date || "—")}</td>
          <td class="wrap-cell">${escapeHtml(r.narration)}</td>
          <td class="mono">${escapeHtml(r.reference || "—")}</td>
          <td class="num">${escapeHtml(r.debit)}</td>
          <td class="num">${escapeHtml(r.credit)}</td>
          <td class="num">${r.balance !== null && r.balance !== undefined ? escapeHtml(r.balance) : "—"}</td>
        </tr>
      `
      )
      .join("");
  }

  async function uploadFiles(fileList) {
    const files = Array.from(fileList || []);
    if (!files.length) return;

    let lastItem = null;
    for (const file of files) {
      const formData = new FormData();
      formData.append("file", file);

      const resp = await fetch("/api/statements/upload", {
        method: "POST",
        body: formData,
      });
      const payload = await resp.json();
      const item = {
        ...payload,
        key: `up-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
      };
      state.uploadEvents.unshift(item);
      lastItem = item;
    }

    await refreshFromDb();
    if (lastItem) {
      await selectItem(lastItem);
    }
  }

  fileInput.addEventListener("change", async () => {
    await uploadFiles(fileInput.files);
    fileInput.value = "";
  });

  dropZone.addEventListener("dragover", (evt) => {
    evt.preventDefault();
    dropZone.classList.add("drag-over");
  });

  dropZone.addEventListener("dragleave", () => {
    dropZone.classList.remove("drag-over");
  });

  dropZone.addEventListener("drop", async (evt) => {
    evt.preventDefault();
    dropZone.classList.remove("drag-over");
    if (evt.dataTransfer && evt.dataTransfer.files) {
      await uploadFiles(evt.dataTransfer.files);
    }
  });

  viewAllRowsBtn.addEventListener("click", async () => {
    state.activeKey = null;
    renderFilesList();
    detailBanner.hidden = true;
    mappingStrip.hidden = true;
    downloadCsvLink.hidden = true;

    const resp = await fetch("/api/rows");
    const data = await resp.json();
    detailTitle.textContent = "Common Database Table";
    detailSubtitle.textContent = `Showing all ${data.count} stored row(s) across ${state.storedStatements.length} imported statement(s)`;
    renderRowsTable(data.rows || []);
  });

  // Initial load
  refreshFromDb().then(() => {
    if (state.storedStatements.length > 0) {
      const first = state.storedStatements[0];
      selectItem({
        key: `db-${first.id}`,
        status: "success",
        filename: first.filename,
        statement_id: first.id,
        row_count: first.row_count,
        attempts_used: first.attempts_used,
        detected_order: first.detected_order,
        mapping: first.mapping,
      });
    }
  });
})();
