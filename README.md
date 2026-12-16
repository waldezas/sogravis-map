# Sogravis Map

<table>
  <tr>
    <td width="50%"><a href="media/Sogravis%20%281%29.png"><img src="media/Sogravis%20%281%29.png" alt="Sogravis Map showing tracks grouped by sound and mood" /></a></td>
    <td width="50%"><a href="media/Sogravis%20%282%29.png"><img src="media/Sogravis%20%282%29.png" alt="Sogravis Map Control Panel with mood profile settings" /></a></td>
  </tr>
</table>

Click either image to view it full size.

[![Watch the Sogravis Map promo on YouTube](media/button-youtube.svg)](https://www.youtube.com/watch?v=_CMhZIgHcq0)

Sogravis Map helps you explore a large music library without reorganizing it. It places each track on an interactive map using sound similarity, so you can browse related music, find tracks for a project, and play them from their existing folders. Search and filters help narrow the library; custom moods let you organize tracks by the qualities you care about. Sogravis never moves, renames, or edits your music files.

CLAP provides sound embeddings for the map. Essentia can add detected moods, genres, instruments, and vocal labels. When Essentia is unavailable, the map can use CLAP fallback labels.

## Install on Windows

- Windows 11 (64-bit, <u>with Windows Subsystem for Linux 2 enabled</u>), an internet connection, and at least 8 GB free for setup (about 1.5–2 GB downloaded; 4–6 GB installed). WSL setup may require an extra step and a restart; see below.
- Extract the complete ZIP to a writable folder and run `Start-Sogravis.bat`. Follow the setup prompts and choose your music folder.
- Keep the terminal open while Sogravis is running. Chrome or Edge is recommended for playing local audio.
- Setup installs the app runtime, CLAP, FFmpeg, and Sogravis's dedicated Essentia environment. If setup reports that WSL 2 is not ready, run `wsl --install --no-distribution` in an administrator terminal, restart Windows if prompted, then run `Start-Sogravis.bat` again. Otherwise, no separate WSL step is needed.

## Explore and play

The map uses dots for tracks. Nearby dots tend to have similar sound; map positions can change after a rebuild. A square marks a track with vocals and a circle marks an instrumental track. The mood legend filters the map when you select a mood, and the zone labels show groups of tracks with shared characteristics.

<img src="media/map-zones-and-tracks.png" alt="Map detail with numbered markers for a zone label, zone outline, instrumental track, and vocal track" width="600" />

1. **Zone label** — this zone is described as “indie rock · drums,” with its dominant mood, track count, and vocal percentage below.
2. **Zone outline** — the faint boundary shows the tracks grouped in this zone.
3. **Instrumental track** — a round dot marks an instrumental track. Nearby positions indicate similar sound.
4. **Vocal track** — a square marks a track with vocals. Dot colors correspond to the mood legend.

| Control | What it does |
|---|---|
| Search | Find tracks by title or folder. Press `/` to focus search and `Esc` to clear or close it. |
| Vocal filter | Show all tracks, vocals only, instrumental only, or tracks added recently. |
| Sort | Change the order of tracks in the list. |
| Previous / Play / Next | Move through the filtered track list and play or pause the selected track. |
| Seek and Volume | Change the playback position and volume. Turn on **Autoplay** to continue to the next track when one ends. |
| Focus selected track | Center the map on the selected track. |
| Fit full map | Zoom out to show the full map. Double-click empty map space to do the same. |
| Hide / Show track panel | Give the map more room or restore the track list. |
| Fullscreen map | Expand the map page; the track panel can still be hidden or restored. |

Scroll over the map to zoom, or hold Alt and drag up or down with the left mouse button. Drag with the left or middle mouse button to pan. Use the up and down arrow keys to browse tracks and Space to play or pause. Number keys 0–9 seek to 0–90% of the current track. Selecting a dot or row selects that track. Right-click a track for **Select in Explorer**, **Show only [mood]**, **Copy title**, and **Copy file path**. Select in Explorer requires the Sogravis local helper to be running and only opens tracks inside configured music folders.

## Quick List and clipboard

Right-click a track and choose **Add to Quick List**, then open **Quick List** using the list button on the map. Play tracks from the list, select them with the checkboxes, or remove selected tracks. Playback controls and Autoplay follow the Quick List order when playing from it.

To copy files, check the tracks and choose **Copy to Clipboard** in the Quick List header, then paste them into a folder in Windows File Explorer. This requires the Sogravis local helper to be running. The track menu also offers **Copy title** and **Copy file path** for copying text.

## Moods, library updates, and saved maps

Open **Control Panel** to manage library folders, moods, and map updates. Add or remove folders under **Libraries**. Mood groups can use Essentia mood weights, optional genres or styles, and optional filename keywords. Filename keywords match the track name, not its folder. Choose **Show on map** to include a mood in the legend. **Mood Profiles** save and load sets of mood rules.

- **Update Map** applies mood edits and includes new or changed tracks while preserving existing positions where possible. If new tracks need Essentia analysis, the action switches to **Smart Rebuild**. Removing tracks alone does not run Essentia.
- **Smart Rebuild** recalculates the map positions while reusing valid audio analysis. Tracks may move.
- **Full Rebuild** forces fresh audio analysis and recalculates every position. Use it when you want to rebuild from the audio again.
- **Stop** halts a running operation and keeps the last completed map.

These actions are user-triggered. Sogravis can report when the library changes, but does not scan or rebuild the map automatically.

Use **Saved maps** to save the current map under a name, switch between saved maps, or update the active saved map. The **new track highlight** menu chooses how many recent map updates to highlight.

In **Control Panel → Map Settings**:

- **Zone label opacity** adjusts the visibility of map zone names.
- **Dynamic Filtering** limits the track panel to matching tracks visible in the current map view. Turn it off to show the full filtered list. Quick List is managed separately.
- **Default track start** sets where playback begins in each track, from 0% to 90%. You can also drag the marker above the seek bar.
- **Export Map** creates a portable JSON with map data and path hints, but no audio files.
- **Import Map** previews track matches and asks you to choose the destination music folders before replacing the current map. A recovery copy is saved first.
- **Create Shortcut** adds a Sogravis shortcut to the Windows desktop.
- **Reset User Edits** restores detected mood and vocal labels.
- **Full Rebuild** forces a complete audio analysis and map recalculation.

## Your music and app data

Music folders are read-only. Settings, maps, profiles, analysis, and caches are stored under `user_data/`. Back up `user_data/` to preserve your settings and saved work. The map opens as a local `file://` page; keep the starter's terminal open for library actions, profiles, map updates, and **Select in Explorer**.

## Uninstall

Close Sogravis and run `Uninstall-Sogravis.bat`. Choose **U** to remove recognized app data, including its managed runtime, or **K** to keep maps and settings. Either choice removes Sogravis's dedicated Essentia WSL distribution; other WSL distributions and your music folders are left alone.

To remove WSL completely from Windows:

1. Back up anything you need from other WSL distributions. In PowerShell, run `wsl --list --all`. For each remaining distribution you want to remove, run `wsl --unregister <DistributionName>`, replacing the placeholder with its listed name. This permanently deletes that distribution's data, settings, and software ([Microsoft WSL command reference](https://learn.microsoft.com/en-us/windows/wsl/basic-commands)).
2. Open **Settings → Apps → Installed apps**. Uninstall any remaining Linux distribution apps and **Windows Subsystem for Linux** if it is listed.
3. Open Start and search for **Turn Windows features on or off**. Clear **Windows Subsystem for Linux** and **Virtual Machine Platform**, select **OK**, and restart Windows if prompted. Allow administrator approval if requested.

Turning off these Windows features disables WSL for all apps and can affect other software that uses Virtual Machine Platform.

## Music and Copyright Disclaimer

Music titles, artist names, and library contents shown in screenshots, examples, or other presentation materials are included solely to demonstrate Sogravis Map's functionality. The application does not include, sell, or distribute music files. Rights to third-party music, recordings, and associated content remain with their respective holders; users are responsible for ensuring they have the rights and permissions needed to use their music collections.

## Additional Credits

Essentia models are licensed under CC BY-NC-SA 4.0 for personal, non-commercial use. Sogravis Map uses models from [Essentia](https://essentia.upf.edu/index.html), created by [MTG](https://www.upf.edu/web/mtg/home) and shared under the CC BY-NC-SA license. See [model licensing](development/docs/licenses/models.md).
