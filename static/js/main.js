"use strict";

const themeButtons = document.querySelectorAll(".theme-toggle");
const root = document.documentElement;
root.classList.add("js");

function updateThemeControls() {
    const dark = root.dataset.theme === "dark";
    for (const button of themeButtons) button.setAttribute("aria-pressed", String(dark));
}

updateThemeControls();
for (const button of themeButtons) {
    button.addEventListener("click", () => {
        const dark = root.dataset.theme !== "dark";
        if (dark) root.dataset.theme = "dark";
        else delete root.dataset.theme;
        try {
            localStorage.setItem("expense-tracker-theme", dark ? "dark" : "light");
        } catch (_) {
            // The theme still works for the current page without storage.
        }
        updateThemeControls();
        document.dispatchEvent(new Event("expense-theme-change"));
    });
}

const sidebar = document.getElementById("sidebar");
const menuToggle = document.querySelector(".menu-toggle");
function setNavigation(open) {
    sidebar?.classList.toggle("is-open", open);
    menuToggle?.setAttribute("aria-expanded", String(open));
}

menuToggle?.addEventListener("click", () => setNavigation(menuToggle.getAttribute("aria-expanded") !== "true"));
sidebar?.addEventListener("click", event => {
    if (event.target.closest("a")) setNavigation(false);
});

document.addEventListener("click", event => {
    if (event.target.closest("[data-dismiss-notice]")) event.target.closest(".notice").remove();
    if (!event.target.closest("#sidebar, .menu-toggle")) setNavigation(false);
});

const dialog = document.getElementById("confirmation-dialog");
const acceptButton = dialog.querySelector("[data-confirm-accept]");
let formToConfirm = null;
let returnFocus = null;

function confirmAction(form, title, description, label, trigger) {
    formToConfirm = form;
    returnFocus = trigger;
    dialog.querySelector("#confirmation-title").textContent = title;
    dialog.querySelector("#confirmation-description").textContent = description;
    acceptButton.textContent = label;
    dialog.showModal();
    dialog.querySelector("[data-confirm-cancel]").focus();
}

document.addEventListener("submit", event => {
    const form = event.target;
    if (!form.matches("[data-confirm-title]")) return;
    event.preventDefault();
    confirmAction(form, form.dataset.confirmTitle, form.dataset.confirmMessage, form.dataset.confirmLabel,
        event.submitter || document.activeElement);
});

dialog.querySelector("[data-confirm-cancel]").addEventListener("click", () => dialog.close());
dialog.addEventListener("close", () => {
    formToConfirm = null;
    returnFocus?.focus();
    returnFocus = null;
});
acceptButton.addEventListener("click", () => {
    if (formToConfirm) HTMLFormElement.prototype.submit.call(formToConfirm);
    dialog.close();
});

function showToast(message) {
    const toast = document.createElement("div");
    toast.className = "notice notice-warning";
    toast.setAttribute("role", "status");
    const mark = document.createElement("span");
    mark.className = "notice-mark";
    mark.setAttribute("aria-hidden", "true");
    mark.textContent = "!";
    const text = document.createElement("p");
    text.textContent = message;
    const close = document.createElement("button");
    close.type = "button";
    close.className = "icon-button notice-dismiss";
    close.setAttribute("aria-label", "Dismiss message");
    close.dataset.dismissNotice = "";
    close.textContent = "×";
    toast.append(mark, text, close);
    document.getElementById("toast-container").replaceChildren(toast);
}

const actionToggle = document.getElementById("action-dropdown-btn");
const actionMenu = document.getElementById("action-dropdown-menu");
function setActions(open) {
    if (!actionMenu) return;
    actionMenu.hidden = !open;
    actionToggle.setAttribute("aria-expanded", String(open));
}

actionToggle?.addEventListener("click", () => setActions(actionMenu.hidden));
document.addEventListener("click", event => {
    if (!event.target.closest(".action-dropdown")) setActions(false);
});
document.addEventListener("keydown", event => {
    if (event.key !== "Escape" || dialog.open) return;
    if (actionMenu && !actionMenu.hidden) {
        setActions(false);
        actionToggle.focus();
    }
    if (menuToggle?.getAttribute("aria-expanded") === "true") {
        setNavigation(false);
        menuToggle.focus();
    }
});

let selectedExpense = null;
const expenseCheckboxes = document.querySelectorAll(".expense-checkbox");
const selectionInfo = document.getElementById("selected-expense-info");
function selectExpense(checkbox) {
    for (const candidate of expenseCheckboxes) {
        candidate.checked = candidate === checkbox;
        candidate.closest(".expense-row").classList.toggle("selected", candidate.checked);
    }
    selectedExpense = checkbox ? checkbox.dataset : null;
    selectionInfo.textContent = selectedExpense
        ? `Selected: ${selectedExpense.name}`
        : "Select an expense to manage it";
}

for (const checkbox of expenseCheckboxes) {
    checkbox.addEventListener("change", () => selectExpense(checkbox.checked ? checkbox : null));
    checkbox.closest(".expense-row").addEventListener("click", event => {
        if (event.target.closest("input, a, button")) return;
        checkbox.click();
    });
}

const restoredCheckbox = document.querySelector(".expense-checkbox:checked");
if (restoredCheckbox) selectExpense(restoredCheckbox);

document.getElementById("action-edit")?.addEventListener("click", () => {
    if (selectedExpense) window.location.assign(`/edit/${selectedExpense.id}`);
    else showToast("Select an expense to edit.");
    setActions(false);
    actionToggle.focus();
});

document.getElementById("action-delete")?.addEventListener("click", () => {
    if (selectedExpense) {
        const form = document.getElementById("delete-expense-form");
        form.action = `/delete/${selectedExpense.id}`;
        confirmAction(form, "Delete this expense?", `“${selectedExpense.name}” will be permanently removed.`,
            "Delete expense", actionToggle);
    } else {
        showToast("Select an expense to delete.");
        actionToggle.focus();
    }
    setActions(false);
});

if (window.lucide) {
    lucide.createIcons();
    root.classList.add("has-icons");
}
