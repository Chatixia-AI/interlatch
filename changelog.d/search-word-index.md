- **`search_sessions` matches words, and short replies by their exchange:** the [MCP tool](docs/mcp.md) now searches
  a word index beside the existing one: other forms of a word count ("redirects" finds "redirecting"), two-letter
  words and Chinese words of two characters are found, and question filler ("what did we…") is left out. Each
  message is ranked with the prompt and reply around it counting a little too, so a short reply such as "yes, do
  that" is found by what it answered. Existing archives are indexed once on upgrade. The dashboard's search is
  unchanged.
