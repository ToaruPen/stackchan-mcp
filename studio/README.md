# StackChan Studio

Desktop companion for stackchan-mcp, built with [Tauri v2](https://v2.tauri.app/) (Rust backend + React/TypeScript UI) for Windows and macOS. It runs the gateway for you, edits its settings, talks to the robot, updates firmware, and hosts a development chat backed by T3 Code.

Studio is a separate process. It starts the gateway as a child process in daemon mode (`stackchan-mcp serve --transport streamable-http`) and talks to it only over the gateway's Streamable HTTP MCP endpoint and `/status`. It adds no code to the gateway or the firmware.

## What it does

| Page | Purpose |
|---|---|
| Home | Start, stop, and restart the gateway. Run `--preflight`, watch the live log, see whether the robot is connected, and copy an MCP client snippet that points at the running daemon. |
| System map | A tree of the whole system, built at runtime rather than from a fixed feature list. Its sources are the gateway process and settings (env keys, extras), the gateway's MCP tools, every connected robot (`list_devices`, the firmware's own dotted tool names from `get_status`, and `get_device_info`), and T3 Code threads. Gateway tools are grouped under the robot part they drive. A tool is matched to the device tool whose name shares the most words with it, and tools with no match are listed as the gateway's own. Nodes expand and collapse; a tool node opens in Tools. |
| Dev chat | Start T3 Code threads in this repository and send follow-up messages through the `t3 thread` CLI. You can attach the gateway and robot status, and optionally the recent log, to a message. |
| Playground | Move the head, change faces, blink, set the LEDs, call `say`, take a photo, and read the touch state. |
| Device settings | Read and write persistent NVS settings: volume, brightness, screen-off timeout, auto sleep, external-power auto-off, charge protection and thresholds, touch detection, servo auto torque release, and the gateway URL and token stored on the device. |
| Tools | Call any MCP tool the gateway exposes, using a form generated from the tool's JSON Schema. |
| Firmware | Update over Wi-Fi through `upgrade_firmware`, or flash over USB with esptool (`app` mode writes 0x20000; `full` mode writes `merged-binary.bin` at 0x0). |
| Gateway settings | Choose how the gateway is launched (repository checkout with `uv run` and optional extras, or an installed `stackchan-mcp`) and edit its environment variables. You can import an existing `.env`. |
| Tool defaults | Edit `user-defaults.toml` with a form or as text. |

### How settings reach the gateway

Studio stores its own settings in `studio.json` in the app config directory (`%APPDATA%\com.stackchan-mcp.studio\` on Windows, `~/Library/Application Support/com.stackchan-mcp.studio/` on macOS). When it starts the gateway, it passes the environment variables from that file to the child process. python-dotenv never overrides variables that are already set, so values from Studio take precedence over `gateway/.env`. Keys left empty in Studio come from the environment Studio was started with, and then from `gateway/.env` in checkout mode. Studio resolves its own connection (token, port) and the client snippet on Home in the same order, and Gateway settings lists the keys that come from `gateway/.env`.

On Windows the gateway process tree runs in a Job Object, so it stops even if Studio crashes or is force-quit. On macOS it stops when Studio quits normally. After a crash, stop the leftover gateway yourself before you start a new one.

`user-defaults.toml` is written to the gateway's own location (`platformdirs.user_config_path("stackchan-mcp")`). The gateway reads it only at startup, so restart the gateway after changing it.

With the default `HOST=0.0.0.0`, the gateway refuses to start unless `STACKCHAN_TOKEN` is set. Gateway settings has a button that generates a random token. Store the same token on the robot under Device settings → Connection.

### Start at login

Pass `--hidden` to start in the tray without opening the window. With **Start the gateway when Studio launches** turned on, this keeps the gateway running in the background. On Windows you can register it as a login item:

```powershell
reg add "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v "StackChan Studio" /t REG_SZ /d "\"%LOCALAPPDATA%\StackChan Studio\stackchan-studio.exe\" --hidden" /f
```

### Dev chat (T3 Code)

The chat uses the `t3` CLI installed by the T3 Code desktop app (`~/.t3/bin`). Messages go through stdin, so quotes and newlines are passed unchanged. The agent runs inside T3 Code. Studio only starts threads, sends messages, and shows the latest replies.

The repository must be a T3 Code project. If it is not, the page shows an **Add project** button that runs `t3 project add`. If the agent asks a question, answer it in T3 Code. The **Open in T3 Code** button opens the project there.

## Develop

Requirements:

- Node.js 22 or later.
- Rust stable (rustup).
- On Windows, the Visual Studio C++ Build Tools and WebView2. WebView2 is preinstalled on Windows 11.
- On macOS, the Xcode Command Line Tools.
- [uv](https://docs.astral.sh/uv/), to run the gateway from a checkout and to run esptool.

```bash
cd studio
npm install
npm run tauri dev      # dev window with hot reload
npm run tauri build    # installers in src-tauri/target/release/bundle/
```

Checks:

```bash
npm run typecheck
cd src-tauri && cargo clippy && cargo test
```

A dev build started from inside the checkout defaults to launching that checkout's gateway with `uv run`.

To inspect the running WebView on Windows, start the dev build with `WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=--remote-debugging-port=9223`. Then connect a Chrome DevTools Protocol client to `http://127.0.0.1:9223`.

## Layout

```
studio/
  src/                 React UI (pages/, components/, api.ts, store.tsx)
  src-tauri/src/
    gateway.rs         spawn / stop (process tree) / logs / preflight
    mcp.rs             minimal Streamable HTTP MCP client
    config.rs          studio.json, dotenv import, user-defaults.toml
    firmware.rs        serial port listing, esptool flashing
    t3.rs              T3 Code bridge (t3 thread ...)
    process.rs         PATH augmentation, hidden windows, tree kill
    lib.rs             Tauri commands, tray, window lifecycle
```
