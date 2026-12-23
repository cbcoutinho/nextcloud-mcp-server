# Vector Sync UI Guide

The MCP server no longer serves its own web UI. Astrolabe is the UI: the
[Astrolabe](https://apps.nextcloud.com/apps/astrolabe) Nextcloud app shows
vector sync status, provides the admin and search pages, and reads the
server's `/api/v1` management API (sync status comes from
`GET /api/v1/vector-sync/status`).

To query the index from an MCP client, use the `nc_semantic_search` MCP tool.

**Required configuration**:
```bash
VECTOR_SYNC_ENABLED=true
```

Webhook-based sync is configured in Nextcloud's Astrolabe admin settings — see
the [Webhook Management Guide](../webhook-management-guide.md).

## Related Documentation

- [Configuration Guide](../configuration.md) - Environment variables and settings
- [Authentication Modes](../authentication.md) - BasicAuth vs OAuth setup
- [Semantic Search Architecture](../semantic-search-architecture.md)
