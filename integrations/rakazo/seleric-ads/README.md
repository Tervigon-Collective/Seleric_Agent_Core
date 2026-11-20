# Seleric ads plugin for Rakazo (D-239)

Connects a Rakazo bot to the Seleric MCP server (`https://mcp.seleric.com/mcp`) and teaches it the ads tools.

1. Publish this folder in a GitHub repository that Rakazo can read.
2. In Rakazo, open Integrations → + → From GitHub, paste the folder URL, then choose Preview → Connect.
3. Choose Add skills.
4. Set up auth:
   - Read-only: sign in with OAuth.
   - Writes: mint a per-agent key, then set it under Manage MCP servers → Advanced as the header `Authorization: Bearer <key>`. Mint the key with either:
     - `ads_admin_keys_mint` (`name=rakazo`, `role=operator`), or
     - `uv run python -m seleric_mcp.ads.cli mint --name rakazo --role operator`

   Never commit the key.

Rakazo's Auto Review reads each tool's `readOnlyHint` and `destructiveHint`. Reads run without asking. Writes ask in Rakazo, and they still go through Seleric's own policy and approval.
