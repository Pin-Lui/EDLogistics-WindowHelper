# WindowHelper for EDLogistics

A plugin for [EDLogistics](https://github.com/SmokeyRooster/EDLogistics) that adds a **WindowHelper** tab: a small window manager for running several Elite Dangerous clients on one PC. It finds the game windows, names each by its commander, puts them back where you saved them, frames the active one, and switches between them with a key or button.

![The WindowHelper tab with four game windows and three cycle groups](https://github.com/user-attachments/assets/bd56d0aa-ddb6-48c2-9f28-294b7ad7e88d)

## Install

1. You need EDLogistics **2.5.6 or newer**.
2. Download [`WindowHelper.zip`](../../releases/latest/download/WindowHelper.zip) from the [latest release](../../releases/latest).
3. Unpack it into your EDLogistics folder, the one that holds `EDLogistics.exe`. It adds `plugins\WindowHelper\plugin.py`.
4. Start EDLogistics, open **`☰ → Carrier & App Setup → Plugins`** and tick **WindowHelper**.

The plugin keeps itself up to date: when EDLogistics starts, it looks here for a newer release, takes it over and tells you to restart.

## The WindowHelper tab

- **Game windows**: Every running game with its commander, with one Windows user per commander or several games under one Windows user. No administrator rights needed.
- **Positions**: Save each commander's window place and size with **Save positions**, and put the windows back, by itself or with **Apply positions**. Works across several screens.
- **Edge highlight**: A coloured frame around the game window that has the focus, with a colour and thickness for all and, by right-click, for a single commander.
- **Cycle groups**: Groups of commanders with a forward and a backward bind that switch to the next window. A group with one commander is a direct bind for it.
- **Cursor release key**: Frees the mouse from the game; a cycle bind switches back.
- **Binds**: Any keyboard key, mouse button or controller button. A mouse or controller button still reaches the game, so pick one the game does not use.
- *Note*: Set Elite's display mode to **Windowed** or **Borderless**.

## Licence

GPL v3, like EDLogistics, whose look the tab follows.
