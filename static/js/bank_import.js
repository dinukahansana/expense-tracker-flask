"use strict";

const bankForm = document.getElementById("bank-import-form");
const mapping = document.getElementById("bank-mapping");
const review = document.getElementById("bank-review");
const errorNotice = document.getElementById("bank-error");
const statusNotice = document.getElementById("bank-status");
const rows = document.getElementById("bank-rows");
const importButton = document.getElementById("bank-commit");
let previewToken = "";

function showStage(stage, show) {
    stage.hidden = !show;
    stage.disabled = !show;
}

function clearPreview() {
    previewToken = "";
    showStage(review, false);
    rows.replaceChildren();
    statusNotice.textContent = "";
}

function checkedRows() {
    return Array.from(rows.querySelectorAll("input:checked"), checkbox => checkbox.value);
}

function updateSelection() {
    const count = checkedRows().length;
    importButton.disabled = count === 0;
    statusNotice.textContent = `${count} of ${rows.childElementCount} expenses selected.`;
}

bankForm.addEventListener("change", event => {
    if (review.contains(event.target)) {
        updateSelection();
        return;
    }
    clearPreview();
    errorNotice.hidden = true;
    if (!mapping.contains(event.target)) showStage(mapping, false);
});

function showColumns(headers) {
    bankForm.querySelectorAll("[data-bank-column]").forEach(select => {
        select.replaceChildren(new Option("Choose a column", ""));
        headers.forEach((header, index) => {
            select.add(new Option(`Column ${index + 1} · ${header || "Untitled"}`, index));
        });
    });
    showStage(mapping, true);
}

function showPreview(data) {
    const fragment = document.createDocumentFragment();
    for (const expense of data.expenses) {
        const row = document.createElement("tr");
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.value = expense.row;
        checkbox.checked = !expense.duplicate;
        checkbox.setAttribute("aria-label", `Import row ${expense.row}, ${expense.name}`);
        row.insertCell().append(checkbox);
        for (const text of [expense.date, expense.name, expense.amount, expense.duplicate ? "Possible duplicate" : ""]) {
            row.insertCell().textContent = text;
        }
        fragment.append(row);
    }
    rows.replaceChildren(fragment);
    document.getElementById("bank-summary").textContent = `${data.expenses.length} expenses found. ` +
        `${data.skipped} rows skipped because the amount was blank, zero, or had the opposite sign.`;
    previewToken = data.preview;
    showStage(review, true);
    updateSelection();
}

bankForm.addEventListener("submit", async event => {
    event.preventDefault();
    const action = event.submitter?.value || "inspect";
    if (!bankForm.elements.file.reportValidity()) return;
    if (action === "commit" && !checkedRows().length) return;

    errorNotice.hidden = true;
    if (action !== "commit") clearPreview();
    if (action === "inspect") showStage(mapping, false);
    const formData = new FormData(bankForm);
    formData.set("action", action);
    if (action === "commit") {
        formData.set("preview", previewToken);
        formData.set("selected_rows", checkedRows().join(","));
    }
    const enabledControls = Array.from(bankForm.querySelectorAll("input:enabled, select:enabled, button:enabled"));
    for (const control of enabledControls) control.disabled = true;
    statusNotice.textContent = action === "commit" ? "Importing…" : "Reading statement…";

    let result;
    try {
        const response = await fetch(bankForm.getAttribute("action"), {method: "POST", body: formData});
        if (response.redirected) {
            window.location.assign(response.url);
            return;
        }
        if (response.status === 413) throw new Error("CSV file must be 1 MB or smaller.");
        if (!response.headers.get("Content-Type")?.includes("application/json")) {
            throw new Error("Could not read the server response. Refresh the page and try again.");
        }
        result = await response.json();
        if (!response.ok) throw new Error(result.error || "Could not import this statement.");
    } catch (error) {
        errorNotice.textContent = error.message;
        errorNotice.hidden = false;
        errorNotice.scrollIntoView({block: "nearest"});
        return;
    } finally {
        for (const control of enabledControls) control.disabled = false;
        statusNotice.textContent = "";
        if (action === "commit" && previewToken) updateSelection();
    }

    if (action === "inspect") {
        showColumns(result.headers);
        mapping.querySelector("select").focus();
    } else if (action === "preview") {
        showPreview(result);
        review.querySelector("input").focus();
    } else {
        window.location.assign(result.redirect);
    }
});
