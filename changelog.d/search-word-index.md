- **`search_sessions` matches words, and short replies by their exchange:** the [MCP tool](docs/mcp.md) now searches a
  word index beside the existing one: other forms of a word count ("redirects" finds "redirecting", and in Portuguese
  "mostrava" finds "mostrando"), two-letter words and Chinese words of two characters are found, a word or number
  written straight before Japanese ("md2pdfで", "3月に") is looked up apart from it, and question filler ("what did we…")
  is left out. In a Japanese question, the parts with kana in them (particles, verb endings, the pieces of a katakana
  word) count half as much as words and kanji do, and a katakana word is also looked up whole. Each message is ranked
  with the prompt and reply around it counting a little too, so a short reply such as "yes, do that" is found by what it
  answered. Existing archives are indexed once on upgrade. An older Interlatch, or the `sqlite3` shell, can still write
  to an upgraded archive: what it writes is indexed the next time Interlatch opens the archive or searches it.
  `interlatch search` now ranks sessions on the same word index, each by its best message, with a session's next two
  best messages counting a little too, so a whole question finds its sessions there too (before, it needed every word
  in one message). The dashboard's search is unchanged.
