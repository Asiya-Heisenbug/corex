document.addEventListener("click", async (event) => {
  const copyButton = event.target.closest("[data-copy-token]");
  if (copyButton) {
    const tokenInput = document.getElementById(copyButton.dataset.copyToken);
    const status = document.getElementById(copyButton.dataset.copyStatus);
    if (!tokenInput || !status) return;

    copyButton.disabled = true;
    try {
      if (!navigator.clipboard || !window.isSecureContext) {
        throw new Error("Clipboard access is unavailable.");
      }
      await navigator.clipboard.writeText(tokenInput.value);
      status.textContent = "Token copied to clipboard.";
    } catch (error) {
      tokenInput.type = "text";
      tokenInput.focus();
      tokenInput.select();
      status.textContent = "Copy failed. The token is revealed and selected so you can copy it manually.";
    } finally {
      copyButton.disabled = false;
    }
    return;
  }

  const revealButton = event.target.closest("[data-reveal-token]");
  if (!revealButton) return;

  const tokenInput = document.getElementById(revealButton.dataset.revealToken);
  if (!tokenInput) return;
  const reveal = tokenInput.type === "password";
  tokenInput.type = reveal ? "text" : "password";
  revealButton.setAttribute("aria-pressed", String(reveal));
  revealButton.textContent = reveal ? "Hide" : "Reveal";
});

document.addEventListener("click", (event) => {
  const row = event.target.closest("tr[data-href]");
  if (!row) return;
  if (event.target.closest("a, button, input, select, textarea, summary, details, form")) return;
  window.location.assign(row.dataset.href);
});
