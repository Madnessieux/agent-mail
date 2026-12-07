// Autorise l'Agent Mail à accéder à ton Gmail et à ton agenda. À lancer UNE fois sur ton PC :
//   node autoriser.mjs
// Lit  C:\agents\secrets\client_secret.json  et écrit  C:\agents\secrets\token.json
// Aucune dépendance : seulement Node.js (déjà installé pour le connecteur).

import { createServer } from "node:http";
import { readFileSync, writeFileSync, existsSync } from "node:fs";
import { createHash, randomBytes } from "node:crypto";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { exec } from "node:child_process";

const here = dirname(fileURLToPath(import.meta.url));
const secretsDir = process.argv[2] ?? join(here, "secrets");
const clientFile = join(secretsDir, "client_secret.json");
const tokenFile = join(secretsDir, "token.json");

const SCOPES = [
  "https://www.googleapis.com/auth/gmail.modify",
  "https://www.googleapis.com/auth/gmail.compose",
  "https://www.googleapis.com/auth/calendar.events",
];

if (!existsSync(clientFile)) {
  console.error(`Introuvable : ${clientFile}\nPlace le fichier téléchargé depuis Google Cloud à cet endroit.`);
  process.exit(1);
}
const raw = JSON.parse(readFileSync(clientFile, "utf8"));
const client = raw.installed ?? raw.web;
if (!client?.client_id || !client?.client_secret) {
  console.error("client_secret.json invalide : il faut un client de type « Application de bureau ».");
  process.exit(1);
}

const b64url = (buf) => buf.toString("base64").replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const verifier = b64url(randomBytes(32));
const challenge = b64url(createHash("sha256").update(verifier).digest());
const state = b64url(randomBytes(16));

const server = createServer(async (req, res) => {
  const url = new URL(req.url, "http://127.0.0.1");
  if (url.pathname !== "/") return res.writeHead(404).end();
  const done = (msg, code = 200) => {
    res.writeHead(code, { "Content-Type": "text/html; charset=utf-8" });
    res.end(`<html><body style="font-family:sans-serif;max-width:480px;margin:60px auto"><h2>${msg}</h2><p>Tu peux fermer cet onglet.</p></body></html>`);
  };
  if (url.searchParams.get("state") !== state) return done("Requête inattendue, recommence.", 400);
  const err = url.searchParams.get("error");
  if (err) {
    done(`Autorisation refusée (${err}).`, 400);
    console.error(`Autorisation refusée : ${err}`);
    return server.close();
  }
  const code = url.searchParams.get("code");
  try {
    const r = await fetch("https://oauth2.googleapis.com/token", {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        code,
        client_id: client.client_id,
        client_secret: client.client_secret,
        redirect_uri: redirectUri,
        grant_type: "authorization_code",
        code_verifier: verifier,
      }),
    });
    const tok = await r.json();
    if (!r.ok || !tok.refresh_token) throw new Error(tok.error_description ?? tok.error ?? "pas de refresh_token");
    const granted = (tok.scope ?? "").split(" ");
    const missing = SCOPES.filter((s) => !granted.includes(s));
    writeFileSync(
      tokenFile,
      JSON.stringify(
        {
          type: "authorized_user",
          client_id: client.client_id,
          client_secret: client.client_secret,
          refresh_token: tok.refresh_token,
          token: tok.access_token,
          token_uri: "https://oauth2.googleapis.com/token",
          scopes: granted,
          expiry: new Date(Date.now() + (tok.expires_in ?? 3600) * 1000).toISOString(),
        },
        null,
        2,
      ),
    );
    done("C'est bon : autorisation enregistrée.");
    console.log(`\n✅ Autorisation enregistrée dans ${tokenFile}`);
    if (missing.length) console.log(`⚠️  Autorisations non accordées : ${missing.join(", ")} (coche toutes les cases et recommence).`);
    console.log("Ce fichier est un SECRET : envoie-le uniquement sur ton serveur, dans secrets/.\n");
  } catch (e) {
    done("Échec de l'échange du code, regarde la fenêtre PowerShell.", 500);
    console.error(`Échec : ${e.message}`);
  }
  server.close();
});

let redirectUri;
server.listen(0, "127.0.0.1", () => {
  redirectUri = `http://127.0.0.1:${server.address().port}/`;
  const auth = new URL("https://accounts.google.com/o/oauth2/v2/auth");
  auth.search = new URLSearchParams({
    client_id: client.client_id,
    redirect_uri: redirectUri,
    response_type: "code",
    scope: SCOPES.join(" "),
    access_type: "offline",
    prompt: "consent",
    code_challenge: challenge,
    code_challenge_method: "S256",
    state,
  });
  console.log("Ouverture de Google dans ton navigateur…\nSi rien ne s'ouvre, copie ce lien dans le navigateur :\n");
  console.log(auth.toString() + "\n");
  const opener = process.platform === "win32" ? `start "" "${auth}"` : process.platform === "darwin" ? `open "${auth}"` : `xdg-open "${auth}"`;
  exec(opener);
});
