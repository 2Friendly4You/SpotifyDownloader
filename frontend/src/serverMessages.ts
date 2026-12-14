// The server answers in English. German users get these known messages in
// German; anything unknown (for example a raw spotDL error) is shown as is.
const GERMAN: Record<string, string> = {
  "Search query is required": "Bitte gib einen Suchbegriff oder Link ein.",
  "Search query is too long": "Dein Suchbegriff ist zu lang.",
  "Invalid output format": "Dieses Ausgabeformat gibt es nicht.",
  "Invalid input provided": "Die Eingabe ist ungültig.",
  "Download queue is full. Please try again later.":
    "Die Warteschlange ist voll. Bitte versuch es später noch einmal.",
  "Request is not running or queued.": "Dieser Download läuft nicht mehr.",
  "Request not found or expired.": "Diesen Download gibt es nicht mehr oder er ist abgelaufen.",
  "File was marked completed but is now missing.": "Die Datei war fertig, ist aber nicht mehr da.",
  "Download timed out.": "Der Download hat zu lange gedauert und wurde abgebrochen.",
  "Download timed out due to inactivity.": "Der Download wurde wegen Inaktivität abgebrochen.",
  "Download reached the maximum runtime limit.":
    "Der Download hat die maximale Laufzeit erreicht und wurde abgebrochen.",
  "Download timed out due to inactivity. The songs downloaded so far are ready as a partial archive.":
    "Teilergebnis: Der Download wurde wegen Inaktivität abgebrochen. Die bisher geladenen Songs sind in der ZIP-Datei enthalten – fehlende Songs kannst du unten erneut versuchen.",
  "Download reached the maximum runtime limit. The songs downloaded so far are ready as a partial archive.":
    "Teilergebnis: Der Download hat die maximale Laufzeit erreicht. Die bisher geladenen Songs sind in der ZIP-Datei enthalten – fehlende Songs kannst du unten erneut versuchen.",
  "Archive file was not created.": "Die ZIP-Datei wurde nicht erstellt.",
  "The downloaded archive is corrupted.": "Die ZIP-Datei ist beschädigt.",
  "The downloaded archive is empty.": "Die ZIP-Datei ist leer.",
  "No songs found for that search.": "Für deine Suche wurden keine Songs gefunden.",
  "No song could be downloaded.": "Kein Song konnte heruntergeladen werden.",
  "No files were downloaded.": "Es wurden keine Dateien heruntergeladen.",
  "This download is no longer available or has expired.":
    "Dieser Download ist nicht mehr verfügbar oder abgelaufen.",
  "This download has already been cleaned up or has expired.":
    "Dieser Download wurde bereits aufgeräumt oder ist abgelaufen.",
  "The download archive is damaged or no longer available.":
    "Die ZIP-Datei ist beschädigt oder nicht mehr verfügbar.",
  "There are no failed songs left to retry.":
    "Es gibt keine fehlgeschlagenen Songs mehr zum erneuten Versuch.",
  "This download is still in progress.": "Dieser Download läuft noch.",
  "Storage limit for the music folder has been reached. Please try again later.":
    "Das Speicherlimit des Musikordners ist erreicht. Bitte versuch es später noch einmal.",
  "Not enough disk space available to retry failed songs.":
    "Es ist nicht genug Speicherplatz frei, um fehlgeschlagene Songs erneut zu versuchen.",
  "Retry timed out.": "Der erneute Versuch hat zu lange gedauert und wurde abgebrochen.",
  "Retry timed out due to inactivity.": "Der erneute Versuch wurde wegen Inaktivität abgebrochen.",
  "Retry reached the maximum runtime limit.":
    "Der erneute Versuch hat die maximale Laufzeit erreicht und wurde abgebrochen.",
  "Retry timed out due to inactivity. The songs recovered so far were added to the archive.":
    "Teilergebnis: Der erneute Versuch wurde wegen Inaktivität abgebrochen. Die bisher nachgeladenen Songs wurden der ZIP-Datei hinzugefügt.",
  "Retry reached the maximum runtime limit. The songs recovered so far were added to the archive.":
    "Teilergebnis: Der erneute Versuch hat die maximale Laufzeit erreicht. Die bisher nachgeladenen Songs wurden der ZIP-Datei hinzugefügt.",
};

const GERMAN_PREFIXES: [string, string][] = [
  ["Download failed: ", "Download fehlgeschlagen: "],
  ["YouTube download failed: ", "YouTube-Download fehlgeschlagen: "],
  ["An unexpected error occurred during spotdl processing: ", "Unerwarteter Fehler bei spotDL: "],
  ["Retry failed: ", "Erneuter Versuch fehlgeschlagen: "],
];

export function serverMessage(message: string, language: string | undefined): string {
  if (!message || !(language || "").toLowerCase().startsWith("de")) return message;
  if (GERMAN[message]) return GERMAN[message];
  for (const [prefix, german] of GERMAN_PREFIXES) {
    if (message.startsWith(prefix)) {
      const rest = message.slice(prefix.length);
      return german + (GERMAN[rest] ?? rest);
    }
  }
  return message;
}
