/**
 * "Save to Spotify": creates a private playlist in the visitor's own account.
 *
 * Authorization Code + PKCE, entirely in the browser: no client secret, and the
 * visitor's token never reaches our API. Spotify apps in development mode only
 * let allowlisted users log in (Dashboard -> User Management); others get a
 * 403, which we turn into a plain message.
 *
 * Needs NEXT_PUBLIC_SPOTIFY_CLIENT_ID, and `${origin}/` registered as a
 * Redirect URI in the Spotify dashboard (Spotify requires 127.0.0.1, not
 * localhost, for local http).
 */

export const SPOTIFY_CLIENT_ID = process.env.NEXT_PUBLIC_SPOTIFY_CLIENT_ID ?? "";

const PENDING_KEY = "moodmix.spotifySave.pending";
const TOKEN_KEY = "moodmix.spotifySave.token";
const SCOPE = "playlist-modify-private";

export type SavePayload = { name: string; description: string; uris: string[] };
export type SaveOutcome = { ok: true; url: string } | { ok: false; message: string };

const redirectUri = () => `${window.location.origin}/`;

function randomString(bytes = 48) {
  const a = crypto.getRandomValues(new Uint8Array(bytes));
  return base64url(a);
}

function base64url(bytes: Uint8Array) {
  return btoa(Array.from(bytes, (b) => String.fromCharCode(b)).join(""))
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/, "");
}

async function challengeFor(verifier: string) {
  const data = new TextEncoder().encode(verifier).buffer as ArrayBuffer;
  const digest = await crypto.subtle.digest("SHA-256", data);
  return base64url(new Uint8Array(digest));
}

function cachedToken(): string | null {
  try {
    const t = JSON.parse(sessionStorage.getItem(TOKEN_KEY) || "null");
    return t && t.expiresAt > Date.now() + 60_000 ? t.token : null;
  } catch {
    return null;
  }
}

/** Save now with a token from earlier in this tab, or send the visitor to Spotify's login. */
export async function startSave(payload: SavePayload, restore: unknown): Promise<SaveOutcome | null> {
  const token = cachedToken();
  if (token) return createPlaylist(token, payload);
  const verifier = randomString();
  const state = randomString(16);
  sessionStorage.setItem(PENDING_KEY, JSON.stringify({ verifier, state, payload, restore }));
  const url = new URL("https://accounts.spotify.com/authorize");
  url.search = new URLSearchParams({
    response_type: "code",
    client_id: SPOTIFY_CLIENT_ID,
    scope: SCOPE,
    redirect_uri: redirectUri(),
    state,
    code_challenge_method: "S256",
    code_challenge: await challengeFor(verifier),
  }).toString();
  window.location.assign(url.toString());
  return null; // navigating away
}

/**
 * On page load: finish a save that went through Spotify's login.
 * Returns null when this page load isn't a return from Spotify.
 */
export async function finishSave(): Promise<{ restore: unknown; outcome: SaveOutcome } | null> {
  const params = new URLSearchParams(window.location.search);
  if (!params.has("code") && !params.has("error")) return null;
  const pending = JSON.parse(sessionStorage.getItem(PENDING_KEY) || "null");
  sessionStorage.removeItem(PENDING_KEY);
  window.history.replaceState(null, "", window.location.pathname); // drop ?code from the URL
  if (!pending) return null;
  const restore = pending.restore;
  if (params.get("state") !== pending.state) {
    return { restore, outcome: { ok: false, message: "Spotify login didn't match this page. Try saving again." } };
  }
  if (params.has("error")) {
    return { restore, outcome: { ok: false, message: "Spotify login was cancelled. Nothing was saved." } };
  }
  const r = await fetch("https://accounts.spotify.com/api/token", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({
      grant_type: "authorization_code",
      code: params.get("code") ?? "",
      redirect_uri: redirectUri(),
      client_id: SPOTIFY_CLIENT_ID,
      code_verifier: pending.verifier,
    }),
  }).catch(() => null);
  if (!r?.ok) {
    return { restore, outcome: { ok: false, message: "Couldn't finish the Spotify login. Try saving again." } };
  }
  const t = await r.json();
  sessionStorage.setItem(TOKEN_KEY, JSON.stringify({ token: t.access_token, expiresAt: Date.now() + t.expires_in * 1000 }));
  return { restore, outcome: await createPlaylist(t.access_token, pending.payload) };
}

async function createPlaylist(token: string, p: SavePayload): Promise<SaveOutcome> {
  const api = (path: string, body: unknown) =>
    fetch(`https://api.spotify.com/v1${path}`, {
      method: "POST",
      headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }).catch(() => null);

  const created = await api("/me/playlists", { name: p.name, description: p.description, public: false });
  if (created?.status === 401) sessionStorage.removeItem(TOKEN_KEY);
  if (created?.status === 403) {
    return {
      ok: false,
      message: "Saving to Spotify is open to invited testers only for now. Copy the links instead.",
    };
  }
  if (!created?.ok) return { ok: false, message: "Spotify didn't create the playlist. Try again in a moment." };
  const playlist = await created.json();
  for (let i = 0; i < p.uris.length; i += 100) {
    const added = await api(`/playlists/${playlist.id}/items`, { uris: p.uris.slice(i, i + 100) });
    if (!added?.ok) return { ok: false, message: "The playlist was created, but adding tracks failed. Try again." };
  }
  return { ok: true, url: playlist.external_urls?.spotify ?? `https://open.spotify.com/playlist/${playlist.id}` };
}
