"use strict";
api("/api/session").then(session => {
  if (session.user) location.replace(session.require_login ? "/" : "/admin");
  else if (!session.configured) {
    $("message").textContent = "There is no admin account yet. Create one in a terminal, in the app's folder:\n\n.venv/bin/python -m homenms set-password";
    $("form").hidden = true;
  }
});
$("form").addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.target, button = form.querySelector("button");
  button.disabled = true;
  $("message").textContent = "";
  try {
    await send("POST", "/api/session", { username: form.username.value, password: form.password.value });
    location.replace("/admin");
  } catch (error) {
    $("message").textContent = error.message;
    form.password.value = "";
    form.password.focus();
  } finally { button.disabled = false; }
});
