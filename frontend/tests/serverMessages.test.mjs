import assert from "node:assert/strict";
import { test } from "node:test";
import { serverMessage } from "../src/serverMessages.ts";

test("known server messages are German for German users", () => {
  assert.equal(serverMessage("Search query is required", "de"), "Bitte gib einen Suchbegriff oder Link ein.");
  assert.equal(
    serverMessage("Download queue is full. Please try again later.", "de-DE"),
    "Die Warteschlange ist voll. Bitte versuch es später noch einmal."
  );
  assert.equal(
    serverMessage("Storage limit for the music folder has been reached. Please try again later.", "de"),
    "Das Speicherlimit des Musikordners ist erreicht. Bitte versuch es später noch einmal."
  );
  assert.equal(
    serverMessage("This download has already been cleaned up or has expired.", "de"),
    "Dieser Download wurde bereits aufgeräumt oder ist abgelaufen."
  );
  assert.equal(
    serverMessage("Retry failed: disk error", "de"),
    "Erneuter Versuch fehlgeschlagen: disk error"
  );
});

test("prefixed failures keep their detail", () => {
  assert.equal(
    serverMessage("Download failed: No songs found for that search.", "de"),
    "Download fehlgeschlagen: Für deine Suche wurden keine Songs gefunden."
  );
  assert.equal(
    serverMessage("Download failed: No song could be downloaded.", "de"),
    "Download fehlgeschlagen: Kein Song konnte heruntergeladen werden."
  );
  assert.equal(serverMessage("Download failed: HTTP 403", "de"), "Download fehlgeschlagen: HTTP 403");
});

test("English and unknown messages stay as they are", () => {
  assert.equal(serverMessage("Download timed out.", "en"), "Download timed out.");
  assert.equal(serverMessage("Something odd", "de"), "Something odd");
  assert.equal(serverMessage("", "de"), "");
});

test("idle, max-runtime, and partial timeout messages are translated to German", () => {
  assert.equal(
    serverMessage("Download timed out due to inactivity.", "de"),
    "Der Download wurde wegen Inaktivität abgebrochen."
  );
  assert.equal(
    serverMessage("Download reached the maximum runtime limit.", "de"),
    "Der Download hat die maximale Laufzeit erreicht und wurde abgebrochen."
  );
  assert.match(
    serverMessage(
      "Download timed out due to inactivity. The songs downloaded so far are ready as a partial archive.",
      "de"
    ),
    /Teilergebnis.*Inaktivität/
  );
  assert.match(
    serverMessage(
      "Download reached the maximum runtime limit. The songs downloaded so far are ready as a partial archive.",
      "de"
    ),
    /Teilergebnis.*maximale Laufzeit/
  );
  assert.match(
    serverMessage(
      "Retry timed out due to inactivity. The songs recovered so far were added to the archive.",
      "de"
    ),
    /Teilergebnis.*Inaktivität/
  );
});
