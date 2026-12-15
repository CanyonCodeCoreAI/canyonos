# Desktop app

CanyonOS Desktop signs you in to CanyonOS and connects your AI tools to it. It's for macOS
for now.

## Requirements

- macOS 12 or newer, on Apple silicon or Intel.
- The `canyonos` CLI, [installed](../INSTALLATION.md), to deploy workflows on this
  computer.

## Install

1. [Download CanyonOS Desktop](https://canyonos.ai/download).
2. Open the `.dmg` and drag **CanyonOS** to **Applications**.
3. Open the app. Apple hasn't notarized it yet, so macOS says it can't check the app for
   malicious software: choose **Done**, not **Move to Trash**.
4. In **System Settings › Privacy & Security**, choose **Open Anyway** next to CanyonOS.
5. Choose **Sign in with your browser**. The sign-in is shared with the `canyonos` CLI and
   the [MCP server](MCP.md): signing in to one signs in all of them.

**Estimated time:** about 2 minutes.

## Connect your AI tools

The app is an MCP server too. Open **AI tools** in the app and connect the ones you use. You
don't need to install the [MCP server](MCP.md) separately.

## Upgrade

[Download](https://canyonos.ai/download) the new version and drag it to **Applications**,
replacing the old one.

## Uninstall

Drag **CanyonOS** from **Applications** to the Trash.
