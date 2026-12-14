# Desktop app

CanyonOS Desktop signs you in to CanyonOS and connects your AI tools to it, on macOS,
Windows and Linux.

## Requirements

- macOS 12 or newer, on Apple silicon or Intel.
- Windows, on x64.
- Linux on x64 or arm64, with GTK 4 and WebKitGTK 6, such as Ubuntu 24.04 or newer,
  Debian 13 or newer, or Fedora.
- The `canyonos` CLI, [installed](../INSTALLATION.md), to deploy workflows on this
  computer.

## Install

[Download CanyonOS Desktop][download] for your system, then install it:

<div class="tabs" markdown>

<div class="tab" data-label="macOS" markdown>

Open the `.dmg` and drag **CanyonOS** to **Applications**.

</div>

<div class="tab" data-label="Windows" markdown>

Run the installer `.exe`.

</div>

<div class="tab" data-label="Linux" markdown>

Install the `.deb` or `.rpm` with your package manager, or make the `.AppImage` executable
and run it.

</div>

</div>

Open the app and choose **Sign in with your browser**. The sign-in is shared with the
`canyonos` CLI and the [MCP server](MCP.md): signing in to one signs in all of them.

**Estimated time:** about 2 minutes.

## Connect your AI tools

The app is an MCP server too. Open **AI tools** in the app and connect the ones you use. You
don't need to install the [MCP server](MCP.md) separately.

## Upgrade

The app checks for a new version on its own and downloads it. Choose **Restart to update**
when it offers it.

## Uninstall

- **macOS:** drag **CanyonOS** from **Applications** to the Trash.
- **Windows:** remove **CanyonOS Desktop** in **Settings › Apps**.
- **Linux:** remove the package with your package manager, or delete the `.AppImage`.

[download]: DESKTOP_DOWNLOAD_URL
