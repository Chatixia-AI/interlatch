- **`search_sessions` matches words, and short replies by their exchange:** the [MCP tool](docs/mcp.md) now searches a
  word index beside the existing one: other forms of a word count ("redirects" finds "redirecting", and in Portuguese
  "mostrava" finds "mostrando"), two-letter words and Chinese words of two characters are found, a word or number
  written straight before Japanese ("md2pdfで", "3月に") is looked up apart from it, and question filler ("what did we…")
  is left out. Each message is ranked with the prompt and reply around it counting a little too, so a short reply such
  as "yes, do that" is found by what it answered. Existing archives are indexed once on upgrade. An older Interlatch,
  or the `sqlite3` shell, can still write to an upgraded archive: what it writes is indexed the next time Interlatch
  opens the archive or searches it. The dashboard's search is unchanged.
