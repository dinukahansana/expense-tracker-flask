"use strict";

const bankForm = document.getElementById("bank-import-form");
const mapping = document.getElementById("bank-mapping");
const review = document.getElementById("bank-review");
const errorNotice = document.getElementById("bank-error");
const errorMessage = errorNotice.querySelector("p");
const statusNotice = document.getElementById("bank-status");
const rows = document.getElementById("bank-rows");
const importButton = document.getElementById("bank-commit");
const defaultCategory = document.getElementById("bank-category");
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
    const categoryOptions = document.createDocumentFragment();
    for (const option of defaultCategory.options) {
        if (option.value) categoryOptions.append(new Option(option.text, option.value));
    }
    for (const expense of data.expenses) {
        const row = document.createElement("tr");
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.value = expense.row;
        checkbox.checked = !expense.duplicate;
        checkbox.setAttribute("aria-label", `Import row ${expense.row}, ${expense.name}`);
        row.insertCell().append(checkbox);
        for (const text of [expense.date, expense.name, expense.amount]) {
            row.insertCell().textContent = text;
        }
        const category = document.createElement("select");
        category.className = "form-input form-select bank-row-category";
        category.setAttribute("aria-label", `Category for row ${expense.row}, ${expense.name}`);
        category.append(new Option(`Default (${defaultCategory.value})`, ""), categoryOptions.cloneNode(true));
        row.insertCell().append(category);
        row.insertCell().textContent = expense.duplicate ? "Possible duplicate" : "";
        fragment.append(row);
    }
    rows.replaceChildren(fragment);
    const found = data.expenses.length;
    document.getElementById("bank-summary").textContent =
        `${found} ${found === 1 ? "expense" : "expenses"} found. ${data.skipped} ${data.skipped === 1 ? "row" : "rows"} skipped.`;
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
        const checked = Array.from(rows.querySelectorAll("input:checked"));
        const overrides = {};
        for (const checkbox of checked) {
            const chosen = checkbox.closest("tr").querySelector(".bank-row-category").value;
            if (chosen) overrides[checkbox.value] = chosen;
        }
        formData.set("selected_rows", checked.map(checkbox => checkbox.value).join(","));
        formData.set("category_overrides", JSON.stringify(overrides));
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
        errorMessage.textContent = error instanceof TypeError ? "Could not connect. Check your connection and try again." : error.message;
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
