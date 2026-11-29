# Changelog

Notes for releases before 4.1.1 are on the
[GitHub releases page](https://github.com/milouk/artie/releases).

## 4.1.1 - 2026-11-29

### Fixed

- **Mixed-up buttons on muOS 2606.0 Andromeda.** Artie now reads the button
  layout from muOS's own controller database. This also corrects devices that
  number their buttons differently, such as the TrimUI Brick
  ([#58](https://github.com/milouk/artie/issues/58),
  [#59](https://github.com/milouk/artie/pull/59), thanks to f-liva).
- **Artwork saved to the wrong SD card.** When muOS keeps its catalogue on SD2,
  Artie now saves there too, not to SD1 where muOS never looked.
- **Backup with no SD2 card** no longer writes to internal storage and reports
  success. It now says that SD2 was not found.

### Changed

- **Buttons follow your muOS layout.** If muOS is set to the Modern layout, A/B
  and X/Y are swapped in Artie compared with 4.1.0.
- **Deleting a whole system's media now asks first.** Press X on the systems
  screen, then A to delete or B to keep.
- Updated Pillow to 13.0.0 and requests to 2.34.2.

### Upgrading

- Install by hand. The "update available" badge cannot install updates in
  Artie 4.x. Download `Artie.muxapp`, copy it to the `ARCHIVE` folder on your SD
  card, and install it from **Applications > Archive Manager**.
- If your muOS catalogue is on SD2, artwork scraped earlier is still on SD1 and
  will show as missing. Copy `MUOS/info/catalogue` from SD1 to SD2, or scrape
  again.
