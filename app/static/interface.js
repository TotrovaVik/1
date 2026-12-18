const returnLink = document.querySelector("#return-link");
if (returnLink && document.referrer && new URL(document.referrer).origin === location.origin) {
  returnLink.href = document.referrer;
  returnLink.hidden = false;
}

for (const button of document.querySelectorAll(".eye")) {
  button.addEventListener("click", () => {
    const field = button.previousElementSibling;
    const show = field.type === "password";
    field.type = show ? "text" : "password";
    button.setAttribute("aria-pressed", String(show));
    button.setAttribute("aria-label", show ? "Скрыть пароль" : "Показать пароль");
  });
}

const create = document.querySelector("#create");
if (create) {
  document.querySelector("[data-open]").onclick = () => create.showModal();
  create.onclose = () => {
    create.querySelector("form").reset();
    create.querySelector('[aria-pressed="true"]')?.click();
  };
}
const draft = document.querySelector("#project-draft:not([hidden])");
if (draft) {
  const fields = [...draft.querySelectorAll("input:not([type=hidden])")];
  const actions = document.querySelectorAll(".project-layout button:not(#project-draft button)");
  const hint = draft.querySelector(".hint");
  const savedHint = hint.textContent;
  function checkDetails() {
    const changed = fields.some(field => field.value !== field.defaultValue);
    for (const button of actions) button.disabled = changed;
    hint.textContent = changed
      ? "Сохраните изменения реквизитов или отмените правки, чтобы продолжить."
      : savedHint;
  }
  draft.addEventListener("input", checkDetails);
  draft.addEventListener("change", checkDetails);
  draft.addEventListener("reset", () => requestAnimationFrame(checkDetails));
  window.addEventListener("pageshow", checkDetails);
  checkDetails();
}
for (const button of document.querySelectorAll("[data-close]")) {
  button.onclick = () => button.closest("dialog").close();
}
for (const button of document.querySelectorAll("[data-dialog]")) {
  button.onclick = () => {
    const dialog = document.getElementById(button.dataset.dialog);
    const form = dialog.querySelector("form");
    form.reset();
    form.elements.selection?.dispatchEvent(new Event("change"));
    if (button.dataset.action) form.action = button.dataset.action;
    if (button.dataset.kind) form.elements.document_kind.value = button.dataset.kind;
    if (button.dataset.title) dialog.querySelector("h2").textContent = button.dataset.title;
    dialog.showModal();
  };
}
const disable = document.querySelector("#disable");
if (disable) {
  for (const button of document.querySelectorAll("[data-disable]")) {
    button.onclick = () => {
      disable.querySelector("form").action = button.dataset.disable;
      disable.querySelector("strong").textContent = button.dataset.name;
      disable.showModal();
    };
  }
  const search = document.querySelector(".toolbar input");
  const roles = document.querySelector(".toolbar select");
  function filterStaff() {
    const query = search.value.toLowerCase().trim();
    for (const row of document.querySelectorAll("tbody tr")) {
      row.hidden = (roles.value && row.dataset.role !== roles.value) ||
        !row.cells[0].textContent.toLowerCase().includes(query);
    }
    document.querySelector(".empty").hidden = !!document.querySelector("tbody tr:not([hidden])");
  }
  search.oninput = roles.onchange = filterStaff;
}

for (const select of document.querySelectorAll("select[name=selection]")) {
  const files = select.form.querySelector("fieldset");
  select.onchange = () => {
    files.disabled = files.hidden = select.value !== "selected";
  };
  select.onchange();
}
