// Approval desk: live stream (polling), Block Kit buttons, confirm dialogs and modals.
(() => {
  "use strict";
  const desk = document.querySelector(".desk");
  if (!desk) return;
  const channel = desk.dataset.channel;
  const user = desk.dataset.user;
  const stream = document.getElementById("stream");
  const dialog = document.getElementById("dialog");
  const toast = document.getElementById("toast");
  let lastHtml = stream.innerHTML;
  let toastTimer = null;

  function notify(text, bad) {
    toast.textContent = text;
    toast.classList.toggle("bad", !!bad);
    toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { toast.hidden = true; }, 4200);
  }

  async function refresh() {
    try {
      const res = await fetch(`/ui/channels/${channel}/messages`, { cache: "no-store" });
      if (!res.ok) return;
      const html = await res.text();
      if (html !== lastHtml) {
        const atBottom = window.innerHeight + window.scrollY >= document.body.scrollHeight - 80;
        stream.innerHTML = html;
        lastHtml = html;
        if (atBottom) window.scrollTo({ top: document.body.scrollHeight });
      }
    } catch (_) { /* offline: try again on the next tick */ }
  }

  function openDialog({ title, text, input, ok }) {
    return new Promise((resolve) => {
      dialog.querySelector("#dialog-title").textContent = title;
      dialog.querySelector("#dialog-text").textContent = text || "";
      const area = dialog.querySelector("#dialog-input");
      area.hidden = input === undefined;
      area.value = input || "";
      const okBtn = dialog.querySelector("#dialog-ok");
      okBtn.textContent = ok;
      dialog.hidden = false;
      (input === undefined ? okBtn : area).focus();
      const close = (value) => { dialog.hidden = true; okBtn.onclick = null; resolve(value); };
      okBtn.onclick = () => close(input === undefined ? true : area.value);
      dialog.querySelectorAll("[data-close]").forEach((b) => { b.onclick = () => close(null); });
      dialog.onkeydown = (e) => { if (e.key === "Escape") close(null); };
    });
  }

  async function post(url, body) {
    const res = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    let data = {};
    try { data = await res.json(); } catch (_) { /* empty body */ }
    return { http: res.status, ...data };
  }

  const ERRORS = {
    not_an_approver: "You are not on the approver allow-list. Nothing happened.",
    already_decided: "Someone already decided on this draft.",
  };

  async function waitForView() {
    for (let i = 0; i < 20; i++) {
      const res = await fetch(`/ui/views?user_id=${encodeURIComponent(user)}`, { cache: "no-store" });
      const data = await res.json();
      if (data.views && data.views.length) return data.views[data.views.length - 1];
      await new Promise((r) => setTimeout(r, 400));
    }
    return null;
  }

  async function editFlow() {
    const opened = await waitForView();
    if (!opened) { notify("The editor did not open. Try again.", true); return; }
    const input = opened.view.blocks.find((b) => b.type === "input");
    const value = await openDialog({ title: opened.view.title.text, text: "Change the draft, then send it.", input: input.element.initial_value || "", ok: opened.view.submit.text });
    if (value === null) { await post(`/ui/views/${opened.id}/cancel`, {}); return; }
    const result = await post(`/ui/views/${opened.id}/submit`, { user_id: user, value });
    if (result.http_status && result.http_status < 300) notify("Edited reply approved. Sending…");
    else notify(ERRORS[result.error] || result.error || "Could not send the edit.", true);
    refresh();
  }

  stream.addEventListener("click", async (event) => {
    const button = event.target.closest("button[data-action]");
    if (!button) return;
    if (button.dataset.confirmTitle) {
      const ok = await openDialog({ title: button.dataset.confirmTitle, text: button.dataset.confirmText, ok: button.dataset.confirmOk });
      if (!ok) return;
    }
    button.disabled = true;
    const result = await post("/ui/actions", { channel, ts: button.dataset.ts, action_id: button.dataset.action, value: button.dataset.value, user_id: user });
    button.disabled = false;
    if (result.http_status && result.http_status < 300) {
      if (button.dataset.action === "edit") { editFlow(); return; }
      notify(button.dataset.action === "approve" ? "Approved. Sending the reply…" : "Rejected. Nothing will be sent.");
    } else {
      notify(ERRORS[result.error] || result.error || "Something went wrong.", true);
    }
    setTimeout(refresh, 600);
  });

  document.getElementById("as-user").addEventListener("change", (e) => {
    const url = new URL(window.location.href);
    url.searchParams.set("as_user", e.target.value);
    window.location.href = url.toString();
  });

  setInterval(refresh, 2000);
})();
