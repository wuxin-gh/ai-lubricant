"""One-shot seed script: insert built-in cdp-bridge and MCP market catalog templates."""
import asyncio
import json
import os
import sys


async def main():
    try:
        import config
        file_cfg = config.Config._load().get("postgres", {})
    except Exception:
        file_cfg = {}

    db_config = {
        "host": os.getenv("POSTGRES_HOST", file_cfg.get("host", "10.31.2.56")),
        "port": int(os.getenv("POSTGRES_PORT", file_cfg.get("port", 15432))),
        "user": os.getenv("POSTGRES_USER", file_cfg.get("user", "docmost")),
        "password": os.getenv("POSTGRES_PASSWORD", file_cfg.get("password", "123456")),
        "database": os.getenv("POSTGRES_DATABASE", os.getenv("POSTGRES_DB", file_cfg.get("database", "model-api"))),
    }
    print(f"[mcp-seed] connecting: host={db_config['host']} port={db_config['port']} user={db_config['user']} db={db_config['database']}")

    try:
        import asyncpg
    except ImportError:
        print("[mcp-seed] asyncpg not installed in this environment; cannot run directly", file=sys.stderr)
        sys.exit(2)

    conn = await asyncpg.connect(**db_config)
    try:
        # 现状
        rows = await conn.fetch(
            "SELECT name, builtin, template, source, enabled FROM mcp_services"
        )
        if rows:
            print(f"[mcp-seed] existing rows ({len(rows)}):")
            for r in rows:
                print(
                    f"    name={r['name']} builtin={r['builtin']} template={r['template']} "
                    f"source={r['source']} enabled={r['enabled']}"
                )
        else:
            print("[mcp-seed] table is currently EMPTY")

        # 系统内置 cdp-bridge（vendored in-tree，由 mcp_runtime 直接加载）
        await conn.execute(
            """
            INSERT INTO mcp_services(
                name, display_name, description, category, transport, command,
                builtin, template, source, version, author, install_command, docs_url, kind
            )
            VALUES(
                'cdp-bridge', 'CDP Bridge',
                'Chrome browser automation via CDP protocol. Connects to a real browser with login sessions preserved.',
                'browser', 'sse', '',
                true, false, 'system', '0.1.19', 'Unagi-cq',
                '', 'https://github.com/unagi-cq/cdp-bridge', 'builtin'
            )
            ON CONFLICT(name) DO UPDATE SET
                builtin = TRUE,
                template = FALSE,
                source = 'system',
                kind = 'builtin',
                command = '',
                install_command = '',
                updated_at = now()
            """
        )
        print("[mcp-seed] upserted cdp-bridge (builtin vendored, source=system)")

        # 市场目录模板
        catalog = [
            ("fetch", "Fetch", "Web content fetching and conversion for efficient LLM usage. Supports HTML/Markdown/Text extraction with length limits.", "search", "stdio", "uvx mcp-server-fetch", "{}", "smithery", "2024.12.16", "mcp-get", "uvx mcp-server-fetch", "https://github.com/modelcontextprotocol/servers/tree/main/src/fetch"),
            ("filesystem", "Filesystem", "Read/write/search local files within allowed directories. Configurable root paths.", "file", "stdio", "npx -y @modelcontextprotocol/server-filesystem", "{\"allowed_directories\": \"/tmp\"}", "official", "0.6.3", "modelcontextprotocol", "npx -y @modelcontextprotocol/server-filesystem", "https://github.com/modelcontextprotocol/servers/tree/main/src/filesystem"),
            ("github", "GitHub", "GitHub API integration: repos, issues, PRs, workflows, code search. Requires a personal access token.", "code", "stdio", "npx -y @modelcontextprotocol/server-github", "{\"GITHUB_PERSONAL_ACCESS_TOKEN\": \"<your-pat>\"}", "official", "0.6.2", "modelcontextprotocol", "npx -y @modelcontextprotocol/server-github", "https://github.com/modelcontextprotocol/servers/tree/main/src/github"),
            ("git", "Git", "Read/search Git repositories locally: status, diff, log, branch, commit, show.", "code", "stdio", "uvx mcp-server-git", "{}", "smithery", "2024.12.18", "mcp-get", "uvx mcp-server-git", "https://github.com/modelcontextprotocol/servers/tree/main/src/git"),
            ("brave-search", "Brave Search", "Web search via Brave Search API. Returns clean results with snippets. Requires BRAVE_API_KEY.", "search", "stdio", "npx -y @modelcontextprotocol/server-brave-search", "{\"BRAVE_API_KEY\": \"<your-brave-api-key>\"}", "official", "0.6.2", "modelcontextprotocol", "npx -y @modelcontextprotocol/server-brave-search", "https://github.com/modelcontextprotocol/servers/tree/main/src/brave-search"),
            ("playwright", "Playwright", "Browser automation via Playwright: navigate, click, fill forms, screenshots, accessibility tree. Headless.", "browser", "stdio", "npx -y @microsoft/mcp-playwright", "{}", "mcp.so", "0.0.1", "microsoft", "npx -y @microsoft/mcp-playwright", "https://github.com/microsoft/playwright-mcp"),
            ("sqlite", "SQLite", "Query and modify SQLite databases. Read schema, run SELECT/INSERT/UPDATE with prepared statements.", "file", "stdio", "uvx mcp-server-sqlite", "{\"db_path\": \"./data.db\"}", "official", "0.6.2", "modelcontextprotocol", "uvx mcp-server-sqlite", "https://github.com/modelcontextprotocol/servers/tree/main/src/sqlite"),
            ("memory", "Memory", "Knowledge graph-based persistent memory: entities, relations, observations. Useful for long-term recall.", "code", "stdio", "npx -y @modelcontextprotocol/server-memory", "{}", "official", "0.6.3", "modelcontextprotocol", "npx -y @modelcontextprotocol/server-memory", "https://github.com/modelcontextprotocol/servers/tree/main/src/memory"),
            ("puppeteer", "Puppeteer", "Browser automation via Puppeteer: navigate, click, type, screenshots, console logs.", "browser", "stdio", "npx -y @modelcontextprotocol/server-puppeteer", "{}", "official", "0.6.1", "modelcontextprotocol", "npx -y @modelcontextprotocol/server-puppeteer", "https://github.com/modelcontextprotocol/servers/tree/main/src/puppeteer"),
            ("time", "Time", "Get current time, convert timezones, parse datetime strings using IANA names.", "custom", "stdio", "uvx mcp-server-time", "{}", "smithery", "2024.11.4", "modelcontextprotocol", "uvx mcp-server-time", "https://github.com/modelcontextprotocol/servers/tree/main/src/time"),
        ]
        inserted = 0
        for row in catalog:
            name, display_name, description, category, transport, command, env_template_json, source, version, author, install_command, docs_url = row
            await conn.execute(
                """
                INSERT INTO mcp_services(
                    name, display_name, description, category, transport, command, args, env_template,
                    builtin, template, source, version, author, install_command, docs_url, enabled
                )
                VALUES($1,$2,$3,$4,$5,$6,'[]'::jsonb,$7::jsonb, false, true, $8,$9,$10,$11,$12, false)
                ON CONFLICT(name) DO NOTHING
                """,
                name, display_name, description, category, transport, command,
                env_template_json, source, version, author, install_command, docs_url,
            )
            inserted += 1

        await conn.execute(
            """
            INSERT INTO mcp_services(
                name, display_name, description, category, transport, command, args, env_template,
                builtin, template, source, version, author, install_command, docs_url, enabled
            )
            VALUES(
                'playwright', 'Playwright Playwright',
                'Browser automation via Playwright (installed).',
                'browser', 'stdio', 'npx -y @microsoft/mcp-playwright',
                '[]'::jsonb, '{}'::jsonb, false, true, 'official', '0.0.1',
                'microsoft', 'npx -y @microsoft/mcp-playwright',
                'https://github.com/microsoft/playwright-mcp', false
            )
            ON CONFLICT(name) DO NOTHING
            """
        ) if False else None  # noop guard
        print(f"[mcp-seed] ensured {inserted} catalog templates")

        # 现状
        rows = await conn.fetch(
            "SELECT name, builtin, template, source, enabled "
            "FROM mcp_services ORDER BY builtin DESC, template ASC, source NULLS LAST, name"
        )
        print(f"[mcp-seed] final state ({len(rows)} rows):")
        for r in rows:
            print(
                f"    {r['name']:15s} builtin={str(r['builtin']):5s} template={str(r['template']):5s} "
                f"source={(r['source'] or '-'):10s} enabled={r['enabled']}"
            )
        print("[mcp-seed] done.")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
