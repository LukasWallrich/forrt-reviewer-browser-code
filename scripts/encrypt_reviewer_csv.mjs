#!/usr/bin/env node
import { createCipheriv, pbkdf2Sync, randomBytes } from "node:crypto";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";

function parseCsv(text) {
  const rows = [];
  let row = [];
  let cell = "";
  let inQuotes = false;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    const next = text[i + 1];
    if (inQuotes && ch === '"' && next === '"') {
      cell += '"';
      i += 1;
    } else if (ch === '"') {
      inQuotes = !inQuotes;
    } else if (!inQuotes && ch === ",") {
      row.push(cell);
      cell = "";
    } else if (!inQuotes && (ch === "\n" || ch === "\r")) {
      if (ch === "\r" && next === "\n") i += 1;
      row.push(cell);
      if (row.some((value) => value.length)) rows.push(row);
      row = [];
      cell = "";
    } else {
      cell += ch;
    }
  }
  row.push(cell);
  if (row.some((value) => value.length)) rows.push(row);
  const headers = rows.shift() || [];
  return rows.map((values) => Object.fromEntries(headers.map((header, i) => [header, values[i] || ""])));
}

// Allowlist for the encrypted payload. Contributor emails ARE included so the
// team and partner journals can contact reviewers; they stay behind the
// password-based AES-GCM encryption. Raw abstracts (central_works_json),
// evidence_text and orcid_websites remain EXCLUDED.
const PUBLIC_COLUMNS = [
  "name",
  "email",
  "email_source",
  "orcid",
  "orcid_valid",
  "affiliation",
  "orcid_employments",
  "forrt_projects",
  "forrt_roles",
  "openalex_id",
  "research_topics",
  "methods_tags",
  "disciplines",
  "llm_profile",
  "fit_notes",
  "evidence_strength",
  "works_total_attributed",
  "works_orcid_confirmed",
  "central_works_count",
  "do_not_contact",
  "last_contacted",
  "source_url",
  "fetched_at",
  "exclude_reason",
  "contact_source",
  // Semantic-search embedding (int8-quantized bge-small vector + metadata).
  "embedding",
  "embedding_scale",
  "embedding_dim",
  "doc_len",
  "doc_fallback",
];

function publicRows(rows) {
  return rows.map((row) => Object.fromEntries(PUBLIC_COLUMNS.map((column) => [column, row[column] || ""])));
}

// Envelope encryption: the payload is encrypted once with a random data key,
// and that key is wrapped once per access password (team, each journal). The
// browser tries the entered password against each slot. Revoking a journal =
// drop its row from the passwords file and rebuild (a fresh data key each run).
const [inputCsv, outputJson, passwordsCsv] = process.argv.slice(2);
if (!inputCsv || !outputJson || !passwordsCsv) {
  console.error("Usage: node scripts/encrypt_reviewer_csv.mjs input.csv public/reviewers.enc.json access_passwords.csv");
  process.exit(1);
}
const access = parseCsv(readFileSync(passwordsCsv, "utf8"));
if (!access.length || access.some((row) => !row.label || (row.password || "").length < 10)) {
  console.error(`${passwordsCsv} needs label,password rows with passwords of 10+ characters.`);
  process.exit(1);
}

// People who asked to be removed are left out of the payload entirely.
const rows = publicRows(parseCsv(readFileSync(inputCsv, "utf8")).filter((row) => !row.do_not_contact));
const publicPayload = {
  generatedAt: new Date().toISOString(),
  rowCount: rows.length,
  rows,
};

const iterations = 250000;

function seal(key, plaintext) {
  const iv = randomBytes(12);
  const cipher = createCipheriv("aes-256-gcm", key, iv);
  const ciphertext = Buffer.concat([cipher.update(plaintext), cipher.final()]);
  return { iv: iv.toString("base64"), tag: cipher.getAuthTag().toString("base64"), ciphertext: ciphertext.toString("base64") };
}

const dataKey = randomBytes(32);
const slots = access.map(({ password }) => {
  const salt = randomBytes(16);
  return { salt: salt.toString("base64"), ...seal(pbkdf2Sync(password, salt, iterations, 32, "sha256"), dataKey) };
});

mkdirSync(dirname(outputJson), { recursive: true });
writeFileSync(
  outputJson,
  JSON.stringify(
    {
      version: 2,
      kdf: "PBKDF2-SHA256",
      cipher: "AES-256-GCM",
      iterations,
      slots,
      ...seal(dataKey, Buffer.from(JSON.stringify(publicPayload), "utf8")),
    },
    null,
    2,
  ),
);

console.log(`Encrypted ${rows.length} rows to ${outputJson} for ${access.length} passwords (${access.map((row) => row.label).join(", ")})`);
