- **`search_sessions` finds messages, even for a whole question:** the [MCP tool](docs/mcp.md) used to need every word
  of the query in one message, so a question asked in plain words (or in Chinese or Japanese, written without spaces)
  usually found nothing. It now lists the best-matching messages, 8 by default: those with every word first, then
  those with any of them, ranked by relevance (BM25). Each shows the user's prompt before it and the agent's reply
  after it, and its position, so `get_transcript(offset=…)` opens it. The dashboard's search is unchanged.
