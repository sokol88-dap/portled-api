// Signs out in place. POST /api/v1/auth/logout answers 204 No Content, and a
// browser leaves the page as it was after a plain form post that gets 204, so
// the form is sent with fetch and the page reloaded. Without JavaScript the
// form still ends the session (docs/security.md#sessions-and-cookies).
const signOut = document.getElementById("sign-out");
const failure = document.getElementById("sign-out-failed");

signOut?.addEventListener("submit", async (event) => {
  event.preventDefault();
  let response;
  try {
    response = await fetch(signOut.action, {
      method: "POST",
      body: new URLSearchParams(new FormData(signOut)),
    });
  } catch {
    showFailure("Signing out failed: the server can't be reached. Try again.");
    return;
  }
  // 401 means the session had already ended, so the user is signed out anyway.
  if (response.ok || response.status === 401) {
    window.location.assign("/login");
    return;
  }
  // A 403 after the server's key changed, for one: the reload brings a new token.
  showFailure(
    `Signing out failed (HTTP ${response.status}). You are still signed in. ` +
      "Reload the page, then sign out again.",
  );
});

function showFailure(message) {
  failure.textContent = message;
  failure.hidden = false;
}
