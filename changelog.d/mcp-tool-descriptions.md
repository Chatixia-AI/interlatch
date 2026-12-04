- **Clearer MCP tools:** every tool of the [MCP server](docs/mcp.md) now says what it returns and when to use it rather
  than the others, and every argument is described. Counts such as `limit` stay within a range (a negative `limit` no
  longer returns everything), a wrong argument is refused with what was wrong, and a fault inside a tool is reported as
  that tool failing, redacted like its results.
