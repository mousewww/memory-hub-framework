# Claude Code adapter (experimental)

Example adapter that indexes a local Claude Code session transcript into the
hub. **Experimental**: it reads the private on-disk JSONL format under
`~/.claude/projects/*/*.jsonl`, which upstream may change at any time. Only
human user text and assistant text replies are indexed; tool calls, tool
results, thinking blocks and raw JSONL lines are not persisted.

Configuration (env or `.env`):

- `MEMORY_HUB_CC_PROJECTS` — override the projects directory
- `CLAUDE_CONFIG_DIR` — base Claude config dir (default `~/.claude`)
- `MEMORY_HUB_UPLOAD_HOST`, `MEMORY_HUB_UPLOAD_USER`, `MEMORY_HUB_UPLOAD_KEY`
  — target for `upload-cc` via the `MH2D` SSH channel

Run:

```bash
python mh.py sync-cc      # incremental JSONL -> local SQLite (source=claude-code)
python mh.py upload-cc    # optional: push local claude-code rows to a remote hub
```

The adapter is registered in `src/memory_hub/core/source_adapters.py`
(`module="examples/adapters/claude_code/cc_sync.py"`, `experimental=True`).
Adding a different source only requires registering another `SourceAdapter`
with its own module; the core allowlist derives from the registry.
