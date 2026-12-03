// The script of the signed-in page (docs/api.md#sign-in-tokens-and-pages).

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

// Lists, issues and revokes personal API tokens with the session. Every write
// sends the session's CSRF token, which the page puts in a meta tag
// (docs/security.md#csrf). A new token's secret is shown once, and never
// stored by the page.
const TOKENS = "/api/v1/auth/tokens";
const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content;
const issueForm = document.getElementById("issue-token");
const tokenRows = document.getElementById("tokens");
const newToken = document.getElementById("new-token");
const newTokenSecret = document.getElementById("new-token-secret");
const tokensFailure = document.getElementById("tokens-failed");

// One issue at a time. A second click while the first request is on its way
// would issue a second token, whose secret could replace the first one's on the
// page before the owner copied it. The button comes back however it ends.
const issueButton = issueForm?.querySelector('button[type="submit"]');
let issuing = false;

issueForm?.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (issuing) {
    return;
  }
  issuing = true;
  issueButton.disabled = true;
  try {
    await issue();
  } finally {
    issuing = false;
    issueButton.disabled = false;
  }
});

async function issue() {
  const form = new FormData(issueForm);
  const body = { name: form.get("name") };
  const expiresAt = form.get("expires_at");
  if (expiresAt) {
    // The input holds a local time without a zone. The API wants one.
    body.expires_at = new Date(expiresAt).toISOString();
  }
  const response = await send("POST", TOKENS, body);
  if (response?.status === 201) {
    const issued = await response.json();
    newTokenSecret.textContent = issued.token;
    newToken.hidden = false;
    issueForm.reset();
    await loadTokens();
  } else if (response?.status === 422) {
    showTokensFailure(
      "Issuing failed: give a name, and an expiry in the future that is not too far away.",
    );
  } else if (response) {
    showTokensFailure(`Issuing failed (HTTP ${response.status}).`);
  }
}

async function loadTokens() {
  const response = await send("GET", TOKENS);
  if (response?.ok) {
    showTokens(await response.json());
  } else if (response) {
    showTokensFailure(`Listing the tokens failed (HTTP ${response.status}).`);
  }
}

async function revoke(token) {
  const response = await send("DELETE", `${TOKENS}/${token.id}`);
  if (response?.ok) {
    await loadTokens();
  } else if (response) {
    showTokensFailure(`Revoking ${token.name} failed (HTTP ${response.status}).`);
  }
}

// Sends a request with the session's CSRF token, and returns the response, or
// nothing once it has handled the failure itself.
async function send(method, url, body) {
  tokensFailure.hidden = true;
  const headers = { "X-CSRF-Token": csrfToken };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  let response;
  try {
    response = await fetch(url, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    showTokensFailure("The server can't be reached. Try again.");
    return undefined;
  }
  // The session has ended: the page then shows the sign-in form.
  if (response.status === 401) {
    window.location.assign("/login");
    return undefined;
  }
  return response;
}

// Builds the rows with textContent only, so a token's name is never read as HTML.
function showTokens(tokens) {
  tokenRows.replaceChildren(
    ...tokens.map((token) => {
      const row = document.createElement("tr");
      for (const text of [
        token.name,
        token.status,
        when(token.created_at),
        when(token.expires_at),
        token.last_used_at ? when(token.last_used_at) : "never",
      ]) {
        const cell = document.createElement("td");
        cell.textContent = text;
        row.append(cell);
      }
      const action = document.createElement("td");
      if (token.status === "active") {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = "Revoke";
        button.addEventListener("click", () => revoke(token));
        action.append(button);
      }
      row.append(action);
      return row;
    }),
  );
}

function when(timestamp) {
  return new Date(timestamp).toLocaleString();
}

function showTokensFailure(message) {
  tokensFailure.textContent = message;
  tokensFailure.hidden = false;
}

if (tokenRows) {
  loadTokens();
}
