#!/usr/bin/env node
// Copied from dev-notes/tools/check-personal-data.mjs; bring fixes back there.
//
// Fails when a tracked file contains a term from a private list, such as a
// real name, email address or account number. With no arguments it checks
// every file git tracks; a pre-commit hook passes the staged ones.
//
// - The lists are not in the repository, because a committed list would
//   publish what it protects.
// - Everyone with a clone keeps their own list, so a missing one fails. An
//   empty one passes: that is how someone chooses not to have a list.
// - The number of terms is printed on every run, so a check that looked for
//   nothing is visible.

const { execFileSync } = require("node:child_process");
const { readFileSync } = require("node:fs");
const path = require("node:path");

// An ignored folder, from the repository's root. It holds:
// - personal-data-terms.txt: one term per line.
// - personal-data-allow.txt (optional): exact phrases a term may appear in,
//   such as a copyright line, and `path:` lines for files to skip.
const LISTS_DIR = "data";
const TERMS_FILE = `${LISTS_DIR}/personal-data-terms.txt`;
const ALLOW_FILE = `${LISTS_DIR}/personal-data-allow.txt`;

const git = (...args) => execFileSync("git", args, { encoding: "utf8", maxBuffer: 1 << 28 });
const root = git("rev-parse", "--show-toplevel").trim();

/** The list's entries, without blank and `#` lines, or null with no file. */
function readList(file) {
  let text;
  try {
    text = readFileSync(path.join(root, file), "utf8");
  } catch (error) {
    if (error.code === "ENOENT") return null;
    throw error;
  }
  return text
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line && !line.startsWith("#"));
}

// - Digits alone are an account number's ending, so they must not match
//   inside a longer number.
// - Other terms ignore case, and match whole words only where the term's own
//   edge is a letter or digit: "Pat" must not match "path", but a term ending
//   in punctuation has no word edge.
function toPattern(term) {
  const escaped = term.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  if (/^\d+$/.test(term)) return new RegExp(`(?<!\\d)${escaped}(?!\\d)`);
  const left = /^[\p{L}\p{N}_]/u.test(term) ? "(?<![\\p{L}\\p{N}_])" : "";
  const right = /[\p{L}\p{N}_]$/u.test(term) ? "(?![\\p{L}\\p{N}_])" : "";
  return new RegExp(`${left}${escaped}${right}`, "iu");
}

const terms = readList(TERMS_FILE);
if (terms === null) {
  console.error(
    `Personal data check: ${path.join(root, TERMS_FILE)} is missing, so nothing was checked.\n` +
      "Restore it from your backup, or create it with one term per line: the real names, email\n" +
      `addresses and account numbers to keep out. If you don't want a list, create an empty file.\n` +
      `Git must ignore ${LISTS_DIR}/, so the list is never pushed.`,
  );
  process.exit(1);
}
if (terms.length === 0) {
  console.log(`Personal data check: ${TERMS_FILE} is empty, so nothing was checked.`);
  process.exit(0);
}

const allow = readList(ALLOW_FILE) ?? [];
const skippedPaths = allow
  .filter((entry) => entry.startsWith("path:"))
  .map((entry) => entry.slice("path:".length).trim())
  .filter(Boolean);
const phrases = allow.filter((entry) => !entry.startsWith("path:"));
const patterns = terms.map((term) => ({ term, pattern: toPattern(term) }));

const named = process.argv.slice(2);
const files = named.length ? named : git("-C", root, "ls-files", "-z").split("\0").filter(Boolean);
console.log(`Personal data check: ${terms.length} terms, ${files.length} files.`);

let found = 0;
for (const file of files) {
  const relative = path.relative(root, path.resolve(root, file)).replaceAll(path.sep, "/");
  if (skippedPaths.some((prefix) => relative.startsWith(prefix))) continue;
  let bytes;
  try {
    bytes = readFileSync(path.join(root, relative));
  } catch (error) {
    // Deleted but still tracked, or a submodule.
    if (error.code === "ENOENT" || error.code === "EISDIR") continue;
    throw error;
  }
  // Git's own test for binary: a short term can turn up by chance in an
  // image's bytes.
  if (bytes.subarray(0, 8000).includes(0)) continue;
  const lines = bytes.toString("utf8").split(/\r?\n/);
  for (const [index, line] of lines.entries()) {
    // Replaced rather than removed, so the text on each side can't join up.
    const checked = phrases.reduce((text, phrase) => text.replaceAll(phrase, "\0"), line);
    for (const { term, pattern } of patterns) {
      if (!pattern.test(checked)) continue;
      console.error(`${relative}:${index + 1}: "${term}"`);
      console.error(`    ${line.trim().slice(0, 160)}`);
      found += 1;
    }
  }
}

if (found > 0) {
  console.error(
    `Personal data check: ${found} found. Replace them with made-up values ` +
      `(docs/collaboration-notes.md lists names to use), or add an allowed phrase or path to ${ALLOW_FILE}.`,
  );
  process.exit(1);
}
