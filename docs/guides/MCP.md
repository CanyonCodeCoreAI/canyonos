# MCP server

The CanyonOS MCP server lets an AI tool, such as Claude Code, Codex or Cursor, deploy and
operate your workflows: on this computer and on your own machines.
<!-- Until the CanyonOS platform is released:
operate your workflows: on this computer, on your own machines, and on CanyonOS Stage and
Production.
-->

## Requirements

- [Node.js](https://nodejs.org/) 18 or newer.
- macOS 13 or newer, Linux or Windows, on arm64 or x64.
- The `canyonos` CLI, [installed](../INSTALLATION.md), to deploy on this computer or on
  your own machines.

## Install

```bash
npx -y @canyoncode/canyonos-mcp install
```

It puts the server at `~/.canyonos/bin/canyonos-mcp` and adds it, as `canyonos`, to the AI
tools it finds: Claude Code, Codex, Cursor and VS Code. Restart them, and `canyonos` shows
in their list of MCP servers (`/mcp` in Claude Code).

**Estimated time:** about 1 minute.

## Add it to one AI tool

When `install` found no AI tool, or you want it in only one, name the tool:

```bash
~/.canyonos/bin/canyonos-mcp register --client cursor
```

The tools are `claude-code`, `claude-code-vscode`, `claude-desktop`, `codex`,
`codex-vscode`, `cursor` and `vscode`.

An AI tool that takes a command instead starts the server through npx:

```json
{
  "mcpServers": {
    "canyonos": { "command": "npx", "args": ["-y", "@canyoncode/canyonos-mcp"] }
  }
}
```

<!-- Until the CanyonOS platform and desktop app are released:
## Stage and Production

Deploying to CanyonOS Stage or Production needs a CanyonOS account. Ask your AI tool to sign
in to CanyonOS, and it opens the sign-in page in your browser. The sign-in is shared with
the `canyonos` CLI and the [desktop app](DESKTOP_APP.md).
-->

## Upgrade

Run the install command again. It updates the server and never replaces it with an older
version.

## Uninstall

```bash
~/.canyonos/bin/canyonos-mcp unregister    # remove it from every AI tool
rm ~/.canyonos/bin/canyonos-mcp
```

On Windows the server is `%USERPROFILE%\.canyonos\bin\canyonos-mcp.exe`.
