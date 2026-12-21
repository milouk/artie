"""Main application module for Artie Scraper with optimized structure."""

import concurrent.futures
import sys
import threading
import time
from pathlib import Path
from typing import Any, List, Optional, Tuple

# Add current directory to Python path to ensure module resolution
# This fixes the ModuleNotFoundError when running from different directories
current_dir = Path(__file__).parent
if str(current_dir) not in sys.path:
    sys.path.insert(0, str(current_dir))

import exceptions
import input
from backup import backup_catalogue
from cache_manager import get_cache_manager
from config_manager import ConfigManager, ScraperConfig
from defaults import THEMES
from graphic import GUI
from i18n import _, N_, configure, ngettext, pgettext
from image_processor import get_image_processor
from logger import LoggerSingleton as logger
from rom_manager import Rom, RomManager
from scraper import (
    check_destination,
    download_video_direct,
    fetch_box,
    fetch_metadata,
    fetch_preview,
    fetch_synopsis,
    get_game_data,
    get_image_files_without_extension,
    get_txt_files_without_extension,
    get_user_data,
    get_video_files_without_extension,
)
from settings import SettingsScreen, SystemSelectionScreen, VirtualKeyboard
from updater import check_for_update, download_and_apply_update

VERSION = "4.1.1"

# Catalogue files and ScreenScraper keys remain in their original format.
# Only their display labels are localized in the ROM details screen.
METADATA_LABELS = {
    "Genre": N_("Genre"),
    "Developer": N_("Developer"),
    "Publisher": N_("Publisher"),
    "Players": N_("Players"),
    "Released": N_("Released"),
}


class _ScrapeCancelledError(Exception):
    """Raised inside worker threads when scraping is cancelled."""

    pass


# Constants
DEFAULT_MAX_ELEMENTS = 11
DEFAULT_LOG_WAIT_TIME = 2
LARGE_NAVIGATION_STEP = 100


class RomsData:
    """Data container for ROM-related information."""

    def __init__(
        self,
        roms_list: List[Rom],
        roms_to_scrape: List[Rom],
        roms_without_box: List[Rom],
        roms_without_preview: List[Rom],
        roms_without_synopsis: List[Rom],
        roms_without_video: List[Rom],
        system_config: dict,
        system_id: str,
    ):
        self.roms_list = roms_list
        self.roms_to_scrape = roms_to_scrape
        self.roms_without_box = set(roms_without_box)
        self.roms_without_preview = set(roms_without_preview)
        self.roms_without_synopsis = set(roms_without_synopsis)
        self.roms_without_video = set(roms_without_video)
        self.system_config = system_config
        self.system_id = system_id

        # Derived properties
        self.box_dir = Path(system_config["box"])
        self.preview_dir = Path(system_config["preview"])
        self.synopsis_dir = Path(system_config["synopsis"])
        self.video_dir = Path(system_config["video"])


class App:
    """
    Main application class with proper separation of concerns and optimized structure.

    This class orchestrates the application flow using specialized managers for
    configuration, ROM management, and caching.
    """

    LOG_WAIT = DEFAULT_LOG_WAIT_TIME

    def __init__(self):
        """Initialize application with managers and state."""
        # Managers
        self.config_manager = ConfigManager()
        self.rom_manager: Optional[RomManager] = None
        self.cache_manager = get_cache_manager()

        # Configuration
        self.config: Optional[ScraperConfig] = None

        # Application state
        self.selected_position = 0
        self.roms_selected_position = 0
        self.selected_system = ""
        self.current_window = "emulators"
        self.max_elem = DEFAULT_MAX_ELEMENTS
        self.skip_input_check = False

        # Transition state management for atomic transitions
        self.pending_transition = False
        self.transition_data: Optional[RomsData] = None
        self.transition_target_system = ""

        # ROM data caching
        self.cached_roms_data: Optional[RomsData] = None
        self.cached_system: Optional[str] = None

        # Emulator list caching (avoid filesystem scan every frame)
        self._cached_available_systems: Optional[List[str]] = None

        # Dirty flags — skip re-render when nothing changed
        self._emulators_dirty = True
        self._roms_dirty = True

        # Network reachability (None = unknown, True/False once polled)
        self._network_online: Optional[bool] = None
        self._network_monitor_stop = threading.Event()

        # Scraping cancellation
        self._scrape_cancelled = threading.Event()
        # Suppresses the retry prompt inside a retry batch so permanently-
        # failing ROMs can't trap the user in a loop.
        self._in_retry: bool = False
        # If the user confirms exit mid-batch, we finish cancellation
        # gracefully and then exit — this flag carries that intent back to
        # _scrape_all_roms.
        self._exit_after_scrape: bool = False

        # OTA update state
        self._update_available = False
        self._update_version: Optional[str] = None
        self._update_url: Optional[str] = None

        # Settings directory (set in start())
        self._settings_dir: str = ""

        # Display resolution (0,0 = use internal default)
        self._display_width: int = 0
        self._display_height: int = 0

        # API-reported max threads (updated after credential validation)
        self._max_threads: int = 20

        # GUI
        self.gui: Optional[GUI] = None

        logger.log_info(f"Artie Scraper v{VERSION} initialized")

    def start(self, settings_dir: str) -> None:
        """
        Start the application.

        Args:
            settings_dir: Directory containing settings.json
        """
        try:
            # Load configuration
            self._settings_dir = settings_dir
            self.config = self.config_manager.load_settings(settings_dir)
            self.config_manager.setup_logging()

            # Initialize managers (pass full root list so RomManager
            # scans both SD1 and SD2 on muOS Jacaranda).
            self.rom_manager = RomManager(self.config.roms_paths)

            # Validate configuration
            self.config_manager.validate_paths()

            # Validate mask settings
            self.config_manager.validate_mask_settings()

            # Initialize GUI
            self._initialize_gui()

            if not self.config.offline_mode:
                # Prompt for credentials if missing
                self._ensure_credentials()

                # Validate credentials and configure threads in one API call
                self._validate_and_configure_threads()

                # Check for updates (non-blocking, don't fail startup)
                self._check_for_updates()

                # Background connectivity check so we can show an
                # online/offline dot in the header.
                self._start_network_monitor()
            else:
                logger.log_info("Offline mode enabled — skipping API checks")

            # Start main interface
            self._start_main_interface()

        except exceptions.ConfigurationError as e:
            logger.log_error(f"Configuration error: {e}")
            sys.exit(1)
        except Exception as e:
            logger.log_error(f"Failed to start application: {e}")
            sys.exit(1)

    def _initialize_gui(self) -> None:
        """Initialize GUI with proper error handling."""
        try:
            self.gui = GUI()
            theme_name = self.config.theme if self.config else "dark"
            theme = THEMES.get(theme_name, THEMES["dark"])
            self.gui.apply_theme(theme)
            input.open_persistent()
            self.gui.draw_start(self._display_width, self._display_height)
            main_gui = self.gui.create_image()
            self.gui.draw_active(main_gui)
            # Paint a branded loading state immediately so the user isn't
            # staring at a black screen while credentials validate, etc.
            self._draw_loading_splash(_("Loading..."))
        except Exception as e:
            logger.log_error(f"Failed to initialize GUI: {e}")
            raise exceptions.ScraperError(f"GUI initialization failed: {e}")

    def _draw_loading_splash(self, message: str) -> None:
        """Paint a simple branded splash so startup doesn't look broken."""
        if not self.gui:
            return
        scr = self.gui.create_image()
        self.gui.draw_active(scr)
        self.gui.draw_text(
            (320, 220),
            _("ARTIE SCRAPER"),
            font=18,
            color=self.gui.COLOR_PRIMARY,
            anchor="mm",
        )
        self.gui.draw_text(
            (320, 260),
            message,
            font=13,
            color=self.gui.COLOR_MUTED,
            anchor="mm",
        )
        self.gui.draw_paint()

    def _start_main_interface(self) -> None:
        """Start the main GUI interface."""
        try:
            self.load_emulators()
        except Exception as e:
            logger.log_error(f"Failed to start main interface: {e}")
            raise

    def _validate_and_configure_threads(self) -> None:
        """Validate API credentials and configure thread limits in a single API call."""
        try:
            self._draw_loading_splash(_("Checking credentials..."))
            logger.log_info("Validating API credentials and configuring threads...")
            user_info = get_user_data(
                self.config.dev_id,
                self.config.dev_password,
                self.config.username,
                self.config.password,
            )

            # Validate response structure
            if not user_info or "response" not in user_info:
                logger.log_error("Invalid API response during startup")
                raise exceptions.ScraperError("Invalid API response structure")

            response = user_info.get("response", {})

            if "erreur" in response:
                error_msg = response["erreur"]
                logger.log_error(f"API error during startup: {error_msg}")
                raise exceptions.ScraperError(f"API error: {error_msg}")

            ssuser = response.get("ssuser", {})
            if not ssuser:
                logger.log_error("No user information in API response")
                raise exceptions.ScraperError("No user information returned by API")

            # Credentials are valid — extract user info
            username = ssuser.get("nom", "Unknown")
            user_level = ssuser.get("niveau", "Unknown")
            max_threads = int(ssuser.get("maxthreads", 10))

            logger.log_info(
                f"API credentials validated - User: {username}, "
                f"Level: {user_level}, Max threads: {max_threads}"
            )

            # Clamp configured threads to API limit
            self._max_threads = max_threads
            self.config.threads = min(self.config.threads, max_threads)
            logger.log_info(f"Thread configuration: {self.config.threads} threads")

        except exceptions.ForbiddenError as e:
            logger.log_error(f"API access forbidden: {e}")
            logger.log_warning(
                "Continuing with configured settings - scraping may fail"
            )

        except exceptions.RateLimitError as e:
            logger.log_error(f"API rate limit exceeded during startup: {e}")
            logger.log_warning(
                "Continuing with configured settings - reduce thread count or wait"
            )

        except exceptions.NetworkError as e:
            logger.log_warning(f"Network error during startup: {e}")
            logger.log_warning(
                "Continuing with configured settings - API limits may not be enforced"
            )

        except exceptions.ScraperError as e:
            logger.log_error(f"API error during startup: {e}")
            logger.log_warning(
                f"Continuing with {self.config.threads} threads (unvalidated)"
            )

        except Exception as e:
            logger.log_error(f"Unexpected error during startup: {e}")
            logger.log_warning(
                f"Continuing with {self.config.threads} threads (unvalidated)"
            )

    def _start_network_monitor(self) -> None:
        """Background thread that keeps self._network_online up to date.

        Does a cheap TCP connect to the ScreenScraper host every 30 s. No
        API quota consumed, no credentials used. The result drives the
        connectivity dot in the header.
        """
        import socket

        def _probe() -> bool:
            try:
                with socket.create_connection(
                    ("api.screenscraper.fr", 443), timeout=3.0
                ):
                    return True
            except OSError:
                return False

        def _loop():
            # Short initial delay so the first check doesn't race startup
            if self._network_monitor_stop.wait(2.0):
                return
            while True:
                new_state = _probe()
                if new_state != self._network_online:
                    self._network_online = new_state
                    # Force the emulator screen to repaint so the header
                    # dot colour updates; the main loop only redraws on
                    # dirty-flag changes.
                    self._emulators_dirty = True
                if self._network_monitor_stop.wait(30.0):
                    return

        threading.Thread(target=_loop, daemon=True).start()

    def _check_for_updates(self) -> None:
        """Check for OTA updates on startup (non-blocking)."""

        def _check():
            try:
                available, version, url = check_for_update(VERSION)
                if available:
                    self._update_available = True
                    self._update_version = version
                    self._update_url = url
                    logger.log_info(f"Update available: v{version}")
            except Exception as e:
                logger.log_warning(f"Update check failed: {e}")

        threading.Thread(target=_check, daemon=True).start()

    def _apply_update(self) -> None:
        """Download and apply an OTA update."""
        if not self._update_url:
            self.gui.draw_log(_("No download URL available for update"))
            self.gui.draw_paint()
            time.sleep(self.LOG_WAIT)
            return

        self.gui.draw_log(_("Downloading v{version}...").format(version=self._update_version))
        self.gui.draw_paint()

        success = download_and_apply_update(self._update_url)
        if success:
            self.gui.draw_log(_("Updated to v{version}! Restarting...").format(version=self._update_version))
            self.gui.draw_paint()
            time.sleep(1)
            self.gui.draw_end()
            sys.exit(42)  # Signal mux_launch.sh to restart
        else:
            self.gui.draw_log(_("Update failed. Check logs for details."))
        self.gui.draw_paint()
        time.sleep(self.LOG_WAIT * 2)
        self.skip_input_check = True

    def _ensure_credentials(self) -> None:
        """Prompt the user to configure credentials if they are missing."""
        assert self.config is not None
        assert self.gui is not None
        while not self.config.username or not self.config.password:
            # Go straight to the settings screen — showing an "error-
            # looking" popup first felt broken. The settings screen's own
            # Username/Password rows are the prompt.
            screen = SettingsScreen(
                self.gui,
                self.config_manager.settings_path,
                self.config_manager.settings,
            )
            saved = screen.show()

            if saved:
                self.config = self.config_manager.load_settings(self._settings_dir)
            else:
                # User cancelled — exit gracefully
                self.gui.draw_log(_("Credentials required. Exiting..."))
                self.gui.draw_paint()
                time.sleep(self.LOG_WAIT)
                self.gui.draw_end()
                sys.exit(0)

    def _open_settings(self) -> None:
        """Open the settings screen and reload config if saved."""
        if not self._settings_dir:
            return

        screen = SettingsScreen(
            self.gui,
            self.config_manager.settings_path,
            self.config_manager.settings,
            max_threads=self._max_threads,
        )
        saved = screen.show()

        if saved:
            try:
                self.config = self.config_manager.load_settings(self._settings_dir)
                # Re-apply theme in case it changed
                theme = THEMES.get(self.config.theme, THEMES["dark"])
                self.gui.apply_theme(theme)
                logger.log_info("Configuration reloaded after settings change")
            except Exception as e:
                logger.log_error(f"Failed to reload config: {e}")

        # Force redraw
        self._emulators_dirty = True
        self._roms_dirty = True
        self.skip_input_check = True

    def _backup_catalogue(self) -> None:
        """Backup catalogue data to SD2."""
        self.gui.draw_log(_("Backing up to SD2..."))
        self.gui.draw_paint()

        try:
            systems = list(self.config.systems_mapping.values())
            copied, skipped, errors = backup_catalogue(systems)
            if errors:
                message = ngettext(
                    "Backup done: {copied} copied, {skipped} unchanged, {errors} error",
                    "Backup done: {copied} copied, {skipped} unchanged, {errors} errors",
                    errors,
                ).format(copied=copied, skipped=skipped, errors=errors)
            else:
                message = _("Backup done: {copied} copied, {skipped} unchanged").format(
                    copied=copied, skipped=skipped
                )
            self.gui.draw_log(message)
        except FileNotFoundError as e:
            self.gui.draw_log(_(str(e)))
        except Exception as e:
            logger.log_error(f"Backup failed: {e}")
            self.gui.draw_log(_("Backup failed: {error}").format(error=str(e)[:40]))

        self.gui.draw_paint()
        time.sleep(self.LOG_WAIT * 2)
        self.skip_input_check = True

    def update(self) -> None:
        """Main update loop with atomic transition handling and proper state management."""
        try:
            # ATOMIC TRANSITION HANDLING: Check for pending transitions FIRST
            if self.pending_transition:
                self._handle_pending_transition()
                return  # Skip normal processing during transition

            self._handle_input_state()

            if input.key_pressed("MENUF"):
                self._cleanup_and_exit()

            if self.current_window == "emulators":
                self.load_emulators()
            elif self.current_window == "roms":
                self.load_roms()
            else:
                logger.log_error(
                    f"Unknown current_window state: '{self.current_window}'"
                )

        except Exception as e:
            logger.log_error(f"Error in update loop: {e}")
            self._show_error_and_exit(N_("Application error: {error}"), error=e)

    def _handle_pending_transition(self) -> None:
        """Handle pending transition atomically with single paint operation."""
        if not self.transition_data:
            logger.log_error(
                "No transition data available, clearing pending transition"
            )
            self.pending_transition = False
            return

        try:
            # ATOMIC STATE CHANGE: Change state and cache data in one operation
            self.current_window = "roms"
            self.cached_roms_data = self.transition_data
            self.cached_system = self.transition_target_system
            self.roms_selected_position = 0  # Reset ROM selection position
            self._roms_dirty = True

            # SINGLE PAINT OPERATION: Render ROM interface directly
            self._render_roms_interface(self.transition_data)

            # Clear transition state
            self.pending_transition = False
            self.transition_data = None
            self.transition_target_system = ""

            # Ensure input is properly reset after transition
            self.skip_input_check = True

        except Exception as e:
            logger.log_error(f"Error during atomic transition: {e}")
            # On error, revert to emulator view and clear transition state
            self.current_window = "emulators"
            self.pending_transition = False
            self.transition_data = None
            self.transition_target_system = ""
            self.skip_input_check = True

    def _handle_input_state(self) -> None:
        """Handle input state management with simple full reset."""
        if self.skip_input_check:
            input.reset_input()
            self.skip_input_check = False
            # Force re-render after actions that skip input
            self._emulators_dirty = True
            self._roms_dirty = True
        else:
            input.check_input()

    def _cleanup_and_exit(self) -> None:
        """Clean up resources and exit application."""
        try:
            # PERFORMANCE: Save all caches to disk for persistence
            logger.log_info("PERFORMANCE: Saving caches for next application run...")
            self.cache_manager.save_all_caches()

            # Show cache statistics (hash stats removed)
            stats = self.cache_manager.get_stats()
            logger.log_info(
                f"PERFORMANCE STATS: API cache hit rate: {stats.get('hit_rate_percent', 0):.1f}%"
            )
            logger.log_info(
                "PERFORMANCE STATS: Total cache entries: "
                f"{stats.get('memory_cache_size', 0) + stats.get('api_cache_size', 0)}"
            )

            logger.log_info("Application cleanup complete")

            # Cleanup network resources
            from scraper import cleanup_network_resources

            cleanup_network_resources()

            # Close persistent input fd
            input.close_persistent()

            # Cleanup GUI
            if self.gui:
                self.gui.draw_end()

            logger.log_info("Application shutdown complete")
        except Exception as e:
            logger.log_warning(f"Error during cleanup: {e}")
        finally:
            sys.exit(0)

    def _show_error_and_exit(self, message: str, **values) -> None:
        """Show error message and exit application."""
        logger.log_error(message.format(**values))
        if self.gui:
            self.gui.draw_log(_(message).format(**values))
            self.gui.draw_paint()
            time.sleep(self.LOG_WAIT)
        sys.exit(1)

    def _invalidate_systems_cache(self) -> None:
        """Invalidate cached available systems list, forcing a rescan on next frame."""
        self._cached_available_systems = None

    def load_emulators(self) -> None:
        """Load and display emulator selection screen with optimized rendering."""
        try:
            if self._cached_available_systems is None:
                self._cached_available_systems = self.rom_manager.get_available_systems(
                    self.config.systems_mapping
                )
            available_systems = self._cached_available_systems

            # Handle input first
            if available_systems:
                old_pos = self.selected_position
                self._handle_emulator_input(available_systems)
                if self.selected_position != old_pos:
                    self._emulators_dirty = True

            # Only re-render when something changed
            if self._emulators_dirty:
                self._render_complete_emulator_interface(available_systems)
                self._emulators_dirty = False

        except Exception as e:
            import traceback

            logger.log_error(f"Error in load_emulators: {e}")
            logger.log_error(traceback.format_exc())
            self._show_error_and_exit(N_("Failed to load emulators: {error}"), error=e)

    def _render_complete_emulator_interface(self, available_systems: List[str]) -> None:
        """Render complete emulator interface with double-buffering to prevent flashing."""
        # Create new image buffer for complete interface
        screen_image = self.gui.create_image()
        self.gui.draw_active(screen_image)

        # Header bar
        self.gui.draw_rectangle_r([0, 0, 640, 36], 0, fill=self.gui.COLOR_HEADER_BG)
        self.gui.draw_text(
            (20, 18),
            _("ARTIE SCRAPER"),
            font=18,
            color=self.gui.COLOR_PRIMARY,
            anchor="lm",
        )
        # Version badge
        self.gui.draw_rectangle_r(
            [200, 8, 270, 28], 10, fill=self.gui.COLOR_SECONDARY_LIGHT
        )
        self.gui.draw_text(
            (235, 18), f"v{VERSION}", font=11, color=self.gui.COLOR_MUTED, anchor="mm"
        )

        # Connectivity icon (3 signal bars) at the far-right of the
        # header. Hidden while offline mode is on — that's its own big
        # badge. Green = reachable, red = unreachable, muted = unknown.
        if not (self.config and self.config.offline_mode):
            if self._network_online is True:
                sig_color = self.gui.COLOR_SUCCESS
            elif self._network_online is False:
                sig_color = "#c94c4c"
            else:
                sig_color = self.gui.COLOR_MUTED
            # Three bars, bottoms aligned at y=22, heights 3/5/7
            base_y = 22
            for i, (x, h) in enumerate([(608, 3), (612, 5), (616, 7)]):
                self.gui.draw_rectangle_r(
                    [x, base_y - h, x + 3, base_y], 1, fill=sig_color
                )

        # Offline mode badge
        if self.config and self.config.offline_mode:
            self.gui.draw_rectangle_r([276, 8, 350, 28], 10, fill=self.gui.COLOR_MUTED)
            self.gui.draw_text(
                (313, 18), _("OFFLINE"), font=10, color=self.gui.COLOR_WHITE, anchor="mm"
            )

        # Update available indicator
        if self._update_available and not (self.config and self.config.offline_mode):
            update_label = _("v{version} available").format(version=self._update_version)
            badge_width = max(104, self.gui.fontFile[10].size(update_label)[0] + 16)
            self.gui.draw_rectangle_r(
                [276, 8, 276 + badge_width, 28], 10, fill=self.gui.COLOR_SUCCESS
            )
            self.gui.draw_text(
                (276 + badge_width // 2, 18),
                update_label,
                font=10,
                color=self.gui.COLOR_WHITE,
                anchor="mm",
            )

        # Content area
        self.gui.draw_rectangle_r(
            [10, 42, 630, 438], 10, fill=self.gui.COLOR_SECONDARY_DARK
        )

        if available_systems:
            self._draw_available_systems(available_systems)
            # Page indicator (left of the connectivity dot at x=614)
            total_pages = (len(available_systems) + self.max_elem - 1) // self.max_elem
            current_page = (self.selected_position // self.max_elem) + 1
            self.gui.draw_text(
                (600, 18),
                f"{current_page}/{total_pages}",
                font=11,
                color=self.gui.COLOR_MUTED,
                anchor="rm",
            )
        else:
            self._draw_no_emulators_message()

        # Separator line above controls
        self.gui.draw_line(
            (10, 443), (630, 443), fill=self.gui.COLOR_SECONDARY_LIGHT, width=1
        )

        self._draw_emulator_controls()

        # Paint complete interface in single operation
        self.gui.draw_paint()

    def _draw_available_systems(self, available_systems: List[str]) -> None:
        """Draw the list of available systems with pagination."""
        start_idx = (self.selected_position // self.max_elem) * self.max_elem
        end_idx = start_idx + self.max_elem

        for i, system in enumerate(available_systems[start_idx:end_idx]):
            is_selected = i == (self.selected_position % self.max_elem)
            self._draw_system_row(system, i, is_selected)

    def _draw_system_row(self, system: str, index: int, selected: bool) -> None:
        """Draw a single system row with accent bar and optional logo."""
        y_pos = 50 + (index * 35)

        # Row background
        row_fill = (
            self.gui.COLOR_ROW_HOVER if selected else self.gui.COLOR_SECONDARY_DARK
        )
        self.gui.draw_rectangle_r(
            [20, y_pos, 620, y_pos + 32],
            6,
            fill=row_fill,
        )

        # Left accent bar for selected row
        if selected:
            self.gui.draw_rectangle_r(
                [20, y_pos, 24, y_pos + 32],
                2,
                fill=self.gui.COLOR_ACCENT_BAR,
            )

        # Try to show system logo if enabled
        LOGO_AREA_W = 170  # Fixed width reserved for logos
        show_logos = (
            self.config and self.config.show_logos and self.config.systems_logo_path
        )
        if show_logos:
            logo_path = f"{self.config.systems_logo_path}/" f"{system.upper()}.png"
            logo = self.gui.load_logo(logo_path, max_height=20)
            if logo:
                max_logo_w = LOGO_AREA_W - 10
                logo_y = y_pos + (32 - logo.get_height()) // 2
                self.gui.draw_image_at(
                    (30, logo_y),
                    logo,
                    max_logo_w,
                    20,
                )

        # Text always starts at a fixed column
        text_x = 30 + LOGO_AREA_W if show_logos else 30

        self.gui.draw_text(
            (text_x, y_pos + 16),
            system,
            font=14 if selected else 13,
            color=(self.gui.COLOR_WHITE if selected else self.gui.COLOR_MUTED),
            anchor="lm",
        )

    def _draw_no_emulators_message(self) -> None:
        """Draw message when no emulators are found."""
        self.gui.draw_text(
            (320, 220),
            _("No Emulators Found"),
            font=18,
            color=self.gui.COLOR_MUTED,
            anchor="mm",
        )
        self.gui.draw_text(
            (320, 250),
            _("Check path: {path}").format(path=self.config.roms_path),
            font=11,
            color=self.gui.COLOR_MUTED,
            anchor="mm",
        )

    def _draw_emulator_controls(self) -> None:
        """Draw control buttons for emulator screen."""
        y = 453
        self.gui.draw_controls(
            y,
            [
                (15, "ST", _("All")),
                (95, "A", _("Select")),
                (200, "X", _("Delete")),
                (300, "SE", _("Backup")),
                (420, "Y", _("Settings")),
                (540, "M", _("Exit")),
            ],
        )

    def _handle_emulator_input(self, available_systems: List[str]) -> None:
        """Handle input for emulator selection screen."""
        if self.current_window != "emulators":
            return

        if input.key_pressed("DY"):
            self._handle_vertical_navigation(len(available_systems))
        elif input.key_pressed("A"):
            self._select_system(available_systems)
        elif input.key_pressed("X"):
            self._delete_system_media(available_systems)
        elif input.key_pressed("L1"):
            self._handle_page_navigation(len(available_systems), -self.max_elem)
        elif input.key_pressed("R1"):
            self._handle_page_navigation(len(available_systems), self.max_elem)
        elif input.key_pressed("L2"):
            self._handle_page_navigation(len(available_systems), -LARGE_NAVIGATION_STEP)
        elif input.key_pressed("R2"):
            self._handle_page_navigation(len(available_systems), LARGE_NAVIGATION_STEP)
        elif input.key_pressed("START"):
            self._scrape_all_systems(available_systems)
        elif input.key_pressed("SELECT"):
            self._backup_catalogue()
        elif input.key_pressed("Y"):
            self._open_settings()

    def _handle_vertical_navigation(self, max_items: int) -> None:
        """Handle up/down navigation."""
        if input.current_value == 1 and self.selected_position < max_items - 1:
            self.selected_position += 1
        elif input.current_value == -1 and self.selected_position > 0:
            self.selected_position -= 1

    def _handle_page_navigation(self, max_items: int, step: int) -> None:
        """Handle page-based navigation for emulator selection."""
        if step > 0 and self.selected_position < max_items - 1:
            self.selected_position = min(max_items - 1, self.selected_position + step)
        elif step < 0 and self.selected_position > 0:
            self.selected_position = max(0, self.selected_position + step)

    def _handle_roms_page_navigation(self, max_items: int, step: int) -> None:
        """Handle page-based navigation for ROM selection."""
        if step > 0 and self.roms_selected_position < max_items - 1:
            self.roms_selected_position = min(
                max_items - 1, self.roms_selected_position + step
            )
        elif step < 0 and self.roms_selected_position > 0:
            self.roms_selected_position = max(0, self.roms_selected_position + step)

    def _clear_rom_cache(self) -> None:
        """Clear the ROM data cache and image cache."""
        self.cached_roms_data = None
        self.cached_system = None
        if self.gui:
            self.gui.clear_image_cache()

    def _select_system(self, available_systems: List[str]) -> None:
        """Select a system and prepare for atomic transition to ROM view."""
        new_system = available_systems[self.selected_position]

        # Clear cache if system is changing
        if self.selected_system != new_system:
            self._clear_rom_cache()

        self.selected_system = new_system

        try:
            # Prepare ROM data synchronously - this is the blocking operation
            roms_data = self._prepare_roms_data()

            if roms_data is None:
                # ROM loading failed - show error and stay in emulator view
                loading_image = self.gui.create_image()
                self.gui.draw_active(loading_image)
                self.gui.draw_log(_("Failed to load ROMs for {system}").format(system=self.selected_system))
                self.gui.draw_paint()
                time.sleep(self.LOG_WAIT)
                self.skip_input_check = True
                return

            # ATOMIC TRANSITION: ROM data is prepared, now set up for immediate transition
            self.pending_transition = True
            self.transition_data = roms_data
            self.transition_target_system = self.selected_system

        except Exception as e:
            logger.log_error(
                f"Exception in ROM transition preparation for '{self.selected_system}': {e}"
            )
            # On error, show error message and stay in emulator view
            loading_image = self.gui.create_image()
            self.gui.draw_active(loading_image)
            self.gui.draw_log(_("Error loading ROMs: {error}...").format(error=str(e)[:50]))
            self.gui.draw_paint()
            time.sleep(self.LOG_WAIT)

        # Use simple full reset to eliminate race conditions
        self.skip_input_check = True

    def _delete_system_media(self, available_systems: List[str]) -> None:
        """Delete all media for selected system."""
        self.selected_system = available_systems[self.selected_position]
        system_config = self.config.systems_mapping.get(self.selected_system)

        if system_config:
            if not self._confirm_delete_system_media(self.selected_system):
                self.skip_input_check = True  # also redraws over the prompt
                return

            self.gui.draw_log(_("Deleting all {system} media...").format(system=self.selected_system))
            self.gui.draw_paint()

            enabled_media_types = self.config_manager.get_enabled_media_types()
            self.rom_manager.delete_system_media(
                self.selected_system, system_config, enabled_media_types
            )
            # Clear cache after deleting system media
            self._clear_rom_cache()

            self.gui.draw_log(_("Deleted all {system} media").format(system=self.selected_system))
        else:
            self.gui.draw_log(_("Unknown system: {system}").format(system=self.selected_system))

        self.gui.draw_paint()
        self.skip_input_check = True
        time.sleep(self.LOG_WAIT)

    def _confirm_delete_system_media(self, system: str) -> bool:
        """Blocking prompt: wiping a whole system's media can't be undone."""
        self._show_overlay(_("Delete all {system} media?  A=yes  B=no").format(system=system))
        while True:
            input.check_input()
            if input.key_pressed("A"):
                return True
            if input.key_pressed("B") or input.key_pressed("MENUF"):
                return False

    def _show_overlay(self, message: str) -> None:
        """Draw a message overlay on the current view without clearing it."""
        self.gui.draw_log(message)
        self.gui.draw_paint()

    def _scrape_all_systems(self, available_systems: List[str]) -> None:
        """Scrape all ROMs across all available systems sequentially."""
        if not available_systems:
            return

        if self.config.offline_mode:
            self._show_overlay(_("Offline mode — scraping disabled"))
            time.sleep(self.LOG_WAIT)
            self.skip_input_check = True
            return

        if not self._any_media_enabled():
            self._warn_no_media_enabled()
            return

        # Show system selection screen
        selection_screen = SystemSelectionScreen(self.gui, available_systems)
        chosen = selection_screen.show()
        if not chosen:
            self.skip_input_check = True
            return

        total_systems = len(chosen)
        self._show_overlay(
            ngettext("Scraping {count} system...", "Scraping {count} systems...", total_systems).format(
                count=total_systems
            )
        )

        systems_completed = 0
        systems_skipped = 0

        for i, system_name in enumerate(chosen):
            # Check for cancellation between systems
            if input.check_input_nonblocking() and input.key_pressed("B"):
                self._show_overlay(
                    _("Cancelled after {completed}/{total} systems.").format(
                        completed=systems_completed, total=total_systems
                    )
                )
                time.sleep(2)
                break

            self.selected_system = system_name
            self._clear_rom_cache()

            self._show_overlay(
                _("[{index}/{total}] Loading {system}...").format(
                    index=i + 1, total=total_systems, system=system_name
                )
            )

            roms_data = self._prepare_roms_data()
            if roms_data is None or not roms_data.roms_to_scrape:
                logger.log_info(f"Skipping {system_name}: no ROMs to scrape")
                systems_skipped += 1
                continue

            count = len(roms_data.roms_to_scrape)
            self._show_overlay(
                ngettext(
                    "[{index}/{total}] Scraping {system} ({count} ROM)...",
                    "[{index}/{total}] Scraping {system} ({count} ROMs)...",
                    count,
                ).format(index=i + 1, total=total_systems, system=system_name, count=count)
            )

            self._scrape_all_roms(roms_data)

            if self._scrape_cancelled.is_set():
                systems_completed += 1
                self._show_overlay(
                    _("Cancelled during {system}. Completed {completed}/{total} systems.").format(
                        system=system_name, completed=systems_completed, total=total_systems
                    )
                )
                time.sleep(2)
                break

            systems_completed += 1

        else:
            self._show_overlay(
                _("All systems done! {completed} scraped, {skipped} skipped.").format(
                    completed=systems_completed, skipped=systems_skipped
                )
            )
            time.sleep(2)

        self._clear_rom_cache()
        self.skip_input_check = True

    def load_roms(self) -> None:
        """Load and display ROM selection screen with optimized structure and caching."""
        try:
            # Validate we should be in ROM view
            if self.current_window != "roms":
                return

            def _get_roms_data():
                """Return cached ROM data or rebuild on miss."""
                if (
                    self.cached_system == self.selected_system
                    and self.cached_roms_data is not None
                ):
                    return self.cached_roms_data
                data = self._prepare_roms_data()
                if data is not None:
                    self.cached_roms_data = data
                    self.cached_system = self.selected_system
                return data

            roms_data = _get_roms_data()
            if roms_data is None:
                self._exit_roms_menu()
                return

            # Handle input. Some actions (e.g. SELECT to toggle missing-
            # only) invalidate the ROM cache mid-frame; re-fetch afterwards
            # so we render the new filter immediately instead of next tick.
            old_pos = self.roms_selected_position
            if self._handle_roms_input(roms_data):
                self._exit_roms_menu()
                return
            if self.roms_selected_position != old_pos:
                self._roms_dirty = True
            if self.cached_roms_data is None:
                roms_data = _get_roms_data()
                if roms_data is None:
                    self._exit_roms_menu()
                    return

            # Only re-render when something changed
            if self._roms_dirty:
                self._render_roms_interface(roms_data)
                self._roms_dirty = False

        except Exception as e:
            logger.log_error(f"Error in load_roms: {e}")
            # On error, revert to emulator view
            self.current_window = "emulators"
            self.gui.draw_log(_("ROM loading error: {error}...").format(error=str(e)[:50]))
            self.gui.draw_paint()
            time.sleep(self.LOG_WAIT)

    def _prepare_roms_data(self) -> Optional[RomsData]:
        """Prepare all ROM-related data for the interface."""
        try:
            # Get ROM list
            roms_list = self.rom_manager.get_roms(self.selected_system)
            if not roms_list:
                self.gui.draw_log(_("No roms found in {system}...").format(system=self.selected_system))
                self.gui.draw_paint()
                time.sleep(self.LOG_WAIT)
                return None

            # Get system configuration
            system_config = self.config.systems_mapping.get(self.selected_system)
            if not system_config:
                self.gui.draw_log(_("System is unknown..."))
                self.gui.draw_paint()
                time.sleep(self.LOG_WAIT)
                return None

            # Get ROMs missing different media types
            roms_without_box = self._get_roms_missing_media(
                roms_list, system_config, "box", self.config.box_enabled
            )
            roms_without_preview = self._get_roms_missing_media(
                roms_list, system_config, "preview", self.config.preview_enabled
            )
            roms_without_synopsis = self._get_roms_missing_media(
                roms_list, system_config, "synopsis", self.config.synopsis_enabled
            )
            roms_without_video = self._get_roms_missing_media(
                roms_list, system_config, "video", self.config.video_enabled
            )

            # Determine ROMs to scrape
            roms_to_scrape = self._determine_roms_to_scrape(
                roms_list, roms_without_box, roms_without_preview, roms_without_synopsis
            )

            if not roms_to_scrape and not self.config.show_scraped_roms:
                self.gui.draw_log(_("No roms with missing media found..."))
                self.gui.draw_paint()
                time.sleep(self.LOG_WAIT)
                return None

            return RomsData(
                roms_list=roms_list,
                roms_to_scrape=roms_to_scrape,
                roms_without_box=roms_without_box,
                roms_without_preview=roms_without_preview,
                roms_without_synopsis=roms_without_synopsis,
                roms_without_video=roms_without_video,
                system_config=system_config,
                system_id=system_config["id"],
            )

        except Exception as e:
            logger.log_error(f"Exception in _prepare_roms_data(): {e}")
            return None

    def _get_roms_missing_media(
        self, roms_list: List[Rom], system_config: dict, media_type: str, enabled: bool
    ) -> List[Rom]:
        """Get ROMs missing a specific media type."""
        if not enabled:
            return []

        media_path = Path(system_config.get(media_type, ""))

        if media_type == "synopsis":
            get_files_func = get_txt_files_without_extension
        elif media_type == "video":
            get_files_func = get_video_files_without_extension
        else:
            get_files_func = get_image_files_without_extension

        return self.rom_manager.get_roms_without_files(
            enabled, media_path, roms_list, get_files_func
        )

    def _determine_roms_to_scrape(
        self,
        roms_list: List[Rom],
        roms_without_box: List[Rom],
        roms_without_preview: List[Rom],
        roms_without_synopsis: List[Rom],
    ) -> List[Rom]:
        """Determine which ROMs need to be scraped."""
        if self.config.show_scraped_roms:
            return roms_list

        # Combine all ROMs missing any media type
        missing_roms = (
            set(roms_without_box)
            | set(roms_without_preview)
            | set(roms_without_synopsis)
        )
        return sorted(list(missing_roms), key=lambda rom: rom.name.lower())

    def _handle_roms_input(self, roms_data: RomsData) -> bool:
        """
        Handle input for ROM selection screen.

        Returns:
            True if should exit ROM menu, False otherwise
        """
        if self.current_window != "roms":
            return False

        if input.key_pressed("DY"):
            # Use roms_selected_position for ROM navigation, not selected_position
            if (
                input.current_value == 1
                and self.roms_selected_position < len(roms_data.roms_to_scrape) - 1
            ):
                self.roms_selected_position += 1
            elif input.current_value == -1 and self.roms_selected_position > 0:
                self.roms_selected_position -= 1
        elif input.key_pressed("A"):
            self._scrape_single_rom(roms_data)
        elif input.key_pressed("X"):
            self._delete_single_rom_media(roms_data)
        elif input.key_pressed("Y"):
            self._show_rom_detail(roms_data)
        elif input.key_pressed("B"):
            return True  # Exit to emulator menu
        elif input.key_pressed("START"):
            self._scrape_all_roms(roms_data)
        elif input.key_pressed("L1"):
            self._handle_roms_page_navigation(
                len(roms_data.roms_to_scrape), -self.max_elem
            )
        elif input.key_pressed("R1"):
            self._handle_roms_page_navigation(
                len(roms_data.roms_to_scrape), self.max_elem
            )
        elif input.key_pressed("L2"):
            self._handle_roms_page_navigation(
                len(roms_data.roms_to_scrape), -LARGE_NAVIGATION_STEP
            )
        elif input.key_pressed("R2"):
            self._handle_roms_page_navigation(
                len(roms_data.roms_to_scrape), LARGE_NAVIGATION_STEP
            )
        elif input.key_pressed("SELECT"):
            self._toggle_show_scraped_roms()

        return False

    def _toggle_show_scraped_roms(self) -> None:
        """Flip show_scraped_roms and rebuild the ROM list.

        Quick hotkey alternative to digging through settings to switch
        between "show all ROMs" and "show only ROMs missing media".
        """
        new_value = not self.config.show_scraped_roms
        self.config_manager.persist_setting("show_scraped_roms", new_value)
        message = _("Showing all") if new_value else _("Showing missing media only")
        self.gui.draw_log(message)
        self.gui.draw_paint()
        # Invalidate caches so the list rebuilds with the new filter
        self.cached_roms_data = None
        self.roms_selected_position = 0
        self._roms_dirty = True
        time.sleep(0.3)

    def _any_media_enabled(self) -> bool:
        """True if at least one media type is enabled in settings."""
        c = self.config
        return bool(
            c
            and (
                c.box_enabled
                or c.preview_enabled
                or c.synopsis_enabled
                or c.video_enabled
            )
        )

    def _warn_no_media_enabled(self) -> None:
        """Tell the user nothing will be scraped and bail gracefully."""
        self.gui.draw_log(_("Enable Box, Preview, Synopsis or Video in Settings"))
        self.gui.draw_paint()
        time.sleep(self.LOG_WAIT * 2)
        self.skip_input_check = True

    def _scrape_single_rom(self, roms_data: RomsData) -> None:
        """Scrape a single ROM with proper error handling."""
        if not roms_data.roms_to_scrape:
            return

        if self.config.offline_mode:
            self.gui.draw_log(_("Offline mode — scraping disabled"))
            self.gui.draw_paint()
            time.sleep(self.LOG_WAIT)
            self.skip_input_check = True
            return

        if not self._any_media_enabled():
            self._warn_no_media_enabled()
            return

        self._scrape_cancelled.clear()
        rom = roms_data.roms_to_scrape[self.roms_selected_position]
        self.gui.draw_log(_("Scraping {name}...").format(name=rom.name))
        self.gui.draw_paint()

        try:
            scraped_box, scraped_preview, scraped_synopsis = self._process_rom(
                rom, roms_data
            )[:3]
            if not scraped_box and not scraped_preview and not scraped_synopsis:
                # Nothing was scraped — offer refine search
                self.gui.draw_log(_("Not found. Press A to search manually."))
                self.gui.draw_paint()
                self._offer_refine_search(rom, roms_data)
                self.skip_input_check = True
                return
            self.gui.draw_log(_("Completed scraping {name}").format(name=rom.name))
            self._clear_rom_cache()
        except exceptions.RateLimitError as e:
            logger.log_error(f"Rate limit error for ROM {rom.name}: {e}")
            self.gui.draw_log(_("API Rate limit exceeded. Check logs for details."))
        except exceptions.ForbiddenError as e:
            logger.log_error(f"API access forbidden for ROM {rom.name}: {e}")
            self.gui.draw_log(_("API access forbidden. Check your credentials."))
        except Exception as e:
            logger.log_error(f"Error scraping ROM {rom.name}: {e}")
            self.gui.draw_log(_("Error scraping {name}: {error}...").format(name=rom.name, error=str(e)[:50]))

        self.gui.draw_paint()
        time.sleep(self.LOG_WAIT)
        self.skip_input_check = True

    def _offer_refine_search(self, rom: Rom, roms_data: RomsData) -> None:
        """Offer the user a chance to manually search for a ROM by name."""
        while True:
            input.check_input()
            if input.key_pressed("A"):
                break
            elif input.key_pressed("B") or input.key_pressed("MENUF"):
                return

        from api.search_api import search_game_by_name

        kb = VirtualKeyboard(
            self.gui,
            title=_("Search ROM"),
            initial=rom.name,
        )
        query = kb.run()
        if not query:
            return

        self.gui.draw_log(_("Searching for '{query}'...").format(query=query[:30]))
        self.gui.draw_paint()

        try:
            search_result = search_game_by_name(
                query,
                roms_data.system_id,
                self.config.dev_id,
                self.config.dev_password,
                self.config.username,
                self.config.password,
            )
            if search_result:
                # Wrap search result in the format expected by fetch_* functions
                game = {"response": {"jeu": search_result}}
                name = str(search_result.get("nom", "Unknown"))[:40]
                self.gui.draw_log(_("Found: {name}").format(name=name))
                self.gui.draw_paint()
                time.sleep(1)
                self._process_rom_with_game(rom, roms_data, game)
                self.gui.draw_log(_("Completed scraping {name}").format(name=rom.name))
                self._clear_rom_cache()
            else:
                self.gui.draw_log(_("No results found"))
        except Exception as e:
            logger.log_error(f"Refine search error: {e}")
            self.gui.draw_log(_("Search error: {error}").format(error=str(e)[:40]))

        self.gui.draw_paint()
        time.sleep(self.LOG_WAIT)

    def _process_rom_with_game(self, rom: Rom, roms_data: RomsData, game: dict) -> None:
        """Process a single ROM using pre-fetched game data (from refine search)."""
        scraped_box, scraped_preview, scraped_synopsis, scraped_metadata = (
            self._scrape_media_from_game(game)
        )
        self._save_scraped_media(
            rom,
            roms_data,
            scraped_box,
            scraped_preview,
            scraped_synopsis,
            scraped_metadata,
        )
        # Download video if enabled
        game_id = game.get("response", {}).get("jeu", {}).get("id", "")
        if self.config.video_enabled and game_id:
            self._download_video_for_rom(rom, roms_data, str(game_id))

    def _scrape_media_from_game(
        self, game: dict
    ) -> Tuple[Any, Any, Any, Optional[dict]]:
        """Scrape media using pre-fetched game data."""
        scraped_box = scraped_preview = scraped_synopsis = None
        scraped_metadata = None
        content = self.config.content

        if self.config.box_enabled:
            scraped_box = fetch_box(game, content)
        if self.config.preview_enabled:
            scraped_preview = fetch_preview(game, content)
        if self.config.synopsis_enabled:
            scraped_synopsis = fetch_synopsis(game, content)
            scraped_metadata = fetch_metadata(game, content)

        return scraped_box, scraped_preview, scraped_synopsis, scraped_metadata

    def _delete_single_rom_media(self, roms_data: RomsData) -> None:
        """Delete media for a single ROM."""
        if not roms_data.roms_to_scrape:
            return

        rom = roms_data.roms_to_scrape[self.roms_selected_position]
        enabled_media_types = self.config_manager.get_enabled_media_types()

        self.rom_manager.delete_rom_media(
            rom, roms_data.system_config, enabled_media_types
        )

        # Clear cache after deleting media to ensure fresh data on next load
        self._clear_rom_cache()

        self.gui.draw_log(_("Deleted media for {name}").format(name=rom.name))
        self.gui.draw_paint()
        time.sleep(self.LOG_WAIT)
        self.skip_input_check = True

    def _check_scrape_cancelled(self) -> bool:
        """Poll for B/MENUF during batch scraping (non-blocking).

        B cancels the batch gracefully. MENUF (the muOS exit button) opens
        a confirm overlay — users frequently hit it by reflex, and silently
        killing a half-finished batch would waste API quota. A confirms
        exit (sets _exit_after_scrape, cancels the batch); B dismisses and
        keeps scraping.
        """
        if not input.check_input_nonblocking():
            return self._scrape_cancelled.is_set()

        if input.key_pressed("B"):
            self._scrape_cancelled.set()
            return True

        if input.key_pressed("MENUF"):
            if self._confirm_exit_during_scrape():
                self._exit_after_scrape = True
                self._scrape_cancelled.set()
                return True

        return self._scrape_cancelled.is_set()

    def _confirm_exit_during_scrape(self) -> bool:
        """Blocking prompt shown when the user hits MENU mid-batch."""
        self.gui.draw_log(_("Batch in progress. Exit anyway? A=yes  B=keep scraping"))
        self.gui.draw_paint()
        while True:
            input.check_input()
            if input.key_pressed("A"):
                return True
            if input.key_pressed("B") or input.key_pressed("MENUF"):
                return False

    def _scrape_all_roms(self, roms_data: RomsData) -> None:
        """Scrape all ROMs using thread pool with performance monitoring and progress indicators."""
        if not roms_data.roms_to_scrape:
            return

        if not self._any_media_enabled():
            self._warn_no_media_enabled()
            return

        total_roms = len(roms_data.roms_to_scrape)
        self._scrape_cancelled.clear()
        self._exit_after_scrape = False

        # Keep a persistent input fd open so B presses are queued by the
        # kernel between polls (evdev queues events per open fd).
        input.start_nonblocking()

        cache_stats = self.cache_manager.get_stats()

        self.gui.draw_log(
            ngettext(
                "Starting batch scraping of {count} ROM...",
                "Starting batch scraping of {count} ROMs...",
                total_roms,
            ).format(count=total_roms)
        )
        entries = cache_stats.get("api_cache_size", 0)
        self.gui.draw_log(
            ngettext(
                "API cache: {entries} entry, hit rate: {hit_rate:.1f}%",
                "API cache: {entries} entries, hit rate: {hit_rate:.1f}%",
                entries,
            ).format(entries=entries, hit_rate=cache_stats.get("hit_rate_percent", 0))
        )
        self.gui.draw_paint()

        completed = 0
        failed = 0
        failed_roms: List[Rom] = []
        cancelled = False
        quota_exceeded = False
        start_time = time.time()

        # Start progress bar animation from 0%
        self.gui.reset_progress_animation()

        try:
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=self.config.threads
            ) as executor:
                # Submit all ROM processing tasks
                future_to_rom = {
                    executor.submit(
                        self._process_rom_with_monitoring, rom, roms_data
                    ): rom
                    for rom in roms_data.roms_to_scrape
                }

                # Process completed tasks with cancellation polling
                pending = set(future_to_rom.keys())
                total_roms_count = len(pending)
                while pending:
                    # Check for user cancellation
                    if self._check_scrape_cancelled():
                        cancelled = True
                        logger.log_info("Batch scraping cancelled by user")
                        self.gui.draw_log(_("Cancelling... waiting for active threads"))
                        self.gui.draw_paint()
                        for f in pending:
                            f.cancel()
                        break

                    # Short poll timeout (70ms) gives smooth ~14 FPS progress
                    # bar animation while still allowing quick cancellation.
                    done, pending = concurrent.futures.wait(
                        pending,
                        timeout=0.07,
                        return_when=concurrent.futures.FIRST_COMPLETED,
                    )

                    # Redraw progress every poll iteration (not just on
                    # completion) so the animated bar plays out smoothly
                    # even when no task has finished yet. This one never
                    # logs — the once-per-completion log happens below.
                    if not done:
                        self._draw_batch_progress(
                            completed + failed,
                            total_roms_count,
                            start_time,
                        )

                    done_count = len(done)
                    for future in done:
                        rom = future_to_rom[future]
                        try:
                            result = future.result()
                            if result.get("success"):
                                completed += 1
                            else:
                                failed += 1
                                if not result.get("skipped"):
                                    failed_roms.append(rom)
                        except exceptions.RateLimitError as e:
                            logger.log_error(
                                f"Rate limit error during batch scraping: {e}"
                            )
                            quota_exceeded = True
                            for rf in pending:
                                rf.cancel()
                            pending = set()
                            break
                        except exceptions.ForbiddenError as e:
                            logger.log_error(
                                f"API access forbidden for ROM {rom.name}: {e}"
                            )
                            failed += 1
                            failed_roms.append(rom)
                        except Exception as e:
                            logger.log_error(f"Error scraping ROM {rom.name}: {e}")
                            failed += 1
                            failed_roms.append(rom)

                    if quota_exceeded:
                        break

                    # Show progress after processing the completed batch.
                    # Only logs when something actually changed — otherwise
                    # the 70 ms polling loop spams identical log lines.
                    if done_count:
                        self._draw_batch_progress(
                            completed + failed, total_roms, start_time, log=True
                        )

            total_time = time.time() - start_time
            performance_summary = [
                "PERFORMANCE SUMMARY:",
                f"• Total time: {total_time/60:.1f} minutes",
                (
                    f"• Average time per ROM: {total_time/completed:.1f}s"
                    if completed > 0
                    else "• No ROMs completed"
                ),
            ]

            for msg in performance_summary:
                logger.log_info(msg)

            # Clear cache after batch scraping to ensure fresh data on next load
            if completed > 0:
                self._clear_rom_cache()

            # Build summary string
            time_str = (
                f"{total_time:.0f}s" if total_time < 60 else f"{total_time/60:.1f}m"
            )
            if cancelled:
                template = (
                    _("Cancelled: {completed}/{total} scraped, {failed} failed in {duration}")
                    if failed
                    else _("Cancelled: {completed}/{total} scraped in {duration}")
                )
            elif quota_exceeded:
                template = (
                    _("Quota hit: {completed} scraped, {failed} failed in {duration}")
                    if failed
                    else _("Quota hit: {completed} scraped in {duration}")
                )
            else:
                template = (
                    _("Done: {completed}/{total} scraped, {failed} failed in {duration}")
                    if failed
                    else _("Done: {completed}/{total} scraped in {duration}")
                )
            self._show_overlay(
                template.format(completed=completed, total=total_roms, failed=failed, duration=time_str)
            )

        except Exception as e:
            logger.log_error(f"Error in batch scraping: {e}")
            self._show_overlay(_("Error: {error}").format(error=str(e)[:40]))

        finally:
            input.stop_nonblocking()

        time.sleep(1)

        # If the user confirmed exit mid-batch, honour that now rather than
        # bouncing them back into the UI.
        if self._exit_after_scrape:
            self._exit_after_scrape = False
            self._cleanup_and_exit()
            return

        # Offer to retry failed ROMs (but not after cancel/quota — user had a
        # reason to stop; don't silently hammer the API again). Also don't
        # re-offer inside a retry itself: some ROMs (hacks, homebrew) will
        # fail forever and we'd loop holding A down.
        if failed_roms and not cancelled and not quota_exceeded and not self._in_retry:
            self._offer_retry_failed(failed_roms, roms_data)

        self.skip_input_check = True

    @staticmethod
    def _fmt_duration(seconds: float) -> str:
        """Compact, live-feeling duration: '12s', '1m12s', '1h12m'."""
        s = max(0, int(seconds))
        if s < 60:
            return f"{s}s"
        if s < 3600:
            return f"{s // 60}m{s % 60:02d}s"
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"

    def _draw_batch_progress(
        self,
        processed: int,
        total: int,
        start_time: float,
        log: bool = False,
    ) -> None:
        """Render the batch progress overlay with elapsed, ETA, and cache.

        `log=True` also writes the same line to the log file — set only on
        real completions, not on animation-polling redraws (we don't want
        hundreds of identical log lines per batch).
        """
        if processed <= 0 or total <= 0:
            return
        elapsed = time.time() - start_time
        eta = (elapsed / processed) * (total - processed)
        hit_rate = self.cache_manager.get_stats().get("hit_rate_percent", 0)
        template = N_("{processed}/{total} • {elapsed} / ETA {eta} • cache {hit_rate:.0f}% • [B] Cancel")
        values = {
            "processed": processed,
            "total": total,
            "elapsed": self._fmt_duration(elapsed),
            "eta": self._fmt_duration(eta),
            "hit_rate": hit_rate,
        }
        if log:
            logger.log_info(template.format(**values))
        self.gui.draw_log_with_progress(_(template).format(**values), processed / total)
        self.gui.draw_paint()

    def _offer_retry_failed(self, failed_roms: List[Rom], roms_data: RomsData) -> None:
        """Prompt the user to retry ROMs that failed during batch scraping."""
        count = len(failed_roms)
        self.gui.draw_log(
            ngettext(
                "{count} ROM failed. A=retry B=skip",
                "{count} ROMs failed. A=retry B=skip",
                count,
            ).format(count=count)
        )
        self.gui.draw_paint()

        input.start_nonblocking()
        try:
            # Wait up to 10s for A/B; default to skip
            deadline = time.time() + 10.0
            while time.time() < deadline:
                input.check_input_nonblocking()
                if input.key_pressed("A"):
                    break
                if input.key_pressed("B") or input.key_pressed("MENUF"):
                    return
                time.sleep(0.1)
            else:
                return
        finally:
            input.stop_nonblocking()

        # Retry: re-run batch scrape on just the failed ROMs. _in_retry
        # suppresses the retry prompt inside this nested call so the user
        # can't trap themselves in an infinite retry loop when a ROM
        # genuinely can't be scraped (e.g. romhacks not in the database).
        original_list = roms_data.roms_to_scrape
        roms_data.roms_to_scrape = failed_roms
        self._in_retry = True
        try:
            self._scrape_all_roms(roms_data)
        finally:
            roms_data.roms_to_scrape = original_list
            self._in_retry = False

    def _process_rom(self, rom: Rom, roms_data: RomsData) -> Tuple[Any, Any, Any, str]:
        """Process a single ROM (scrape and save media)."""
        scraped_box, scraped_preview, scraped_synopsis, scraped_metadata, game_id = (
            self._scrape_rom_media(rom, roms_data.system_id)
        )
        self._save_scraped_media(
            rom,
            roms_data,
            scraped_box,
            scraped_preview,
            scraped_synopsis,
            scraped_metadata,
        )

        # Download video if enabled and game was found
        if self.config.video_enabled and game_id:
            self._download_video_for_rom(rom, roms_data, game_id)

        return scraped_box, scraped_preview, scraped_synopsis, rom.name

    def _save_scraped_media(
        self,
        rom: Rom,
        roms_data: RomsData,
        scraped_box: Any,
        scraped_preview: Any,
        scraped_synopsis: Any,
        scraped_metadata: Optional[dict],
    ) -> None:
        """Save scraped media to disk with optional mask processing."""
        image_processor = get_image_processor()

        if scraped_box:
            processed_box = image_processor.process_image_with_mask(
                scraped_box, self.config.content.get("box", {})
            )
            destination = roms_data.box_dir / f"{rom.name}.png"
            self._save_file_to_disk(processed_box, destination)

        if scraped_preview:
            processed_preview = image_processor.process_image_with_mask(
                scraped_preview, self.config.content.get("preview", {})
            )
            destination = roms_data.preview_dir / f"{rom.name}.png"
            self._save_file_to_disk(processed_preview, destination)

        if scraped_synopsis or scraped_metadata:
            parts = []
            if scraped_synopsis:
                parts.append(scraped_synopsis)
            if scraped_metadata:
                parts.append("")
                for key, value in scraped_metadata.items():
                    parts.append(f"{key}: {value}")
            text = "\n".join(parts)
            destination = roms_data.synopsis_dir / f"{rom.name}.txt"
            self._save_file_to_disk(text.encode("utf-8"), destination)

    def _download_video_for_rom(
        self, rom: Rom, roms_data: RomsData, game_id: str
    ) -> None:
        """Download video for a ROM if not already present."""
        video_path = roms_data.video_dir / f"{rom.name}.mp4"
        if video_path.exists():
            return
        try:
            video_data = download_video_direct(
                game_id,
                self.config.dev_id,
                self.config.dev_password,
                self.config.username,
                self.config.password,
            )
            if video_data:
                self._save_file_to_disk(video_data, video_path)
                logger.log_info(f"Video saved for {rom.name}")
        except Exception as e:
            logger.log_warning(f"Video download failed for {rom.name}: {e}")

    def _process_rom_with_monitoring(self, rom: Rom, roms_data: RomsData) -> dict:
        """Process a single ROM with performance monitoring."""
        if self._scrape_cancelled.is_set():
            return {"success": False, "rom_name": rom.name, "skipped": True}

        start_time = time.time()

        try:
            scraped_box, scraped_preview, scraped_synopsis, rom_name = (
                self._process_rom(rom, roms_data)
            )

            processing_time = time.time() - start_time

            return {
                "success": True,
                "rom_name": rom_name,
                "processing_time": processing_time,
                "scraped_box": scraped_box is not None,
                "scraped_preview": scraped_preview is not None,
                "scraped_synopsis": scraped_synopsis is not None,
            }

        except _ScrapeCancelledError:
            return {"success": False, "rom_name": rom.name, "skipped": True}
        except (exceptions.ForbiddenError, exceptions.RateLimitError) as e:
            raise e
        except Exception as e:
            processing_time = time.time() - start_time
            logger.log_error(f"Error processing ROM {rom.name}: {e}")

            return {
                "success": False,
                "rom_name": rom.name,
                "processing_time": processing_time,
                "error": str(e),
            }

    def _scrape_rom_media(
        self, rom: Rom, system_id: str
    ) -> Tuple[Any, Any, Any, Optional[dict], str]:
        """Scrape media for a ROM. Raises _ScrapeCancelledError if cancelled.

        Returns:
            Tuple of (box_data, preview_data, synopsis_text, metadata_dict, game_id)
        """
        scraped_box = scraped_preview = scraped_synopsis = None
        scraped_metadata = None
        game_id = ""

        if self._scrape_cancelled.is_set():
            raise _ScrapeCancelledError()

        game = get_game_data(
            system_id,
            str(rom.path),
            self.config.dev_id,
            self.config.dev_password,
            self.config.username,
            self.config.password,
        )

        if game:
            content = self.config.content
            game_id = game.get("id", "")
            if self._scrape_cancelled.is_set():
                raise _ScrapeCancelledError()
            if self.config.box_enabled:
                scraped_box = fetch_box(game, content)
            if self._scrape_cancelled.is_set():
                raise _ScrapeCancelledError()
            if self.config.preview_enabled:
                scraped_preview = fetch_preview(game, content)
            if self._scrape_cancelled.is_set():
                raise _ScrapeCancelledError()
            if self.config.synopsis_enabled:
                scraped_synopsis = fetch_synopsis(game, content)
                scraped_metadata = fetch_metadata(game, content)
            if self._scrape_cancelled.is_set():
                raise _ScrapeCancelledError()

        return scraped_box, scraped_preview, scraped_synopsis, scraped_metadata, game_id

    def _save_file_to_disk(self, data: bytes, destination: Path) -> bool:
        """Save data to disk with comprehensive error handling."""
        try:
            check_destination(str(destination))
            destination.write_bytes(data)
            logger.log_debug(f"Saved file to {destination}")
            return True
        except Exception as e:
            raise exceptions.MediaProcessingError(
                f"Error saving file {destination}: {e}"
            )

    def _render_roms_interface(self, roms_data: RomsData) -> None:
        """Render the ROM selection interface with optimized double-buffering."""
        interface_image = self.gui.create_image()
        self.gui.draw_active(interface_image)

        # Header bar
        self.gui.draw_rectangle_r(
            [0, 0, 640, 36],
            0,
            fill=self.gui.COLOR_HEADER_BG,
        )

        # Draw header information
        self._draw_roms_header(roms_data)

        # Content area
        self.gui.draw_rectangle_r(
            [10, 42, 630, 438],
            10,
            fill=self.gui.COLOR_SECONDARY_DARK,
        )

        # Draw ROM list
        self._draw_roms_list(roms_data)

        # Separator line above controls
        self.gui.draw_line(
            (10, 443),
            (630, 443),
            fill=self.gui.COLOR_SECONDARY_LIGHT,
            width=1,
        )

        # Draw controls
        self._draw_roms_controls()

        # Paint complete interface in single operation
        self.gui.draw_paint()

    def _draw_roms_header(self, roms_data: RomsData) -> None:
        """Draw header with ROM statistics."""
        # System name
        self.gui.draw_text(
            (20, 18),
            self.selected_system.upper(),
            font=18,
            color=self.gui.COLOR_PRIMARY,
            anchor="lm",
        )

        # Total ROMs badge
        total = len(roms_data.roms_list)
        total_label = ngettext("{count} ROM", "{count} ROMs", total).format(count=total)
        badge_x = max(160, 20 + self.gui.fontFile[18].size(self.selected_system.upper())[0] + 12)
        badge_width = max(70, self.gui.fontFile[11].size(total_label)[0] + 16)
        self.gui.draw_rectangle_r(
            [badge_x, 8, badge_x + badge_width, 28],
            10,
            fill=self.gui.COLOR_SECONDARY_LIGHT,
        )
        self.gui.draw_text(
            (badge_x + badge_width // 2, 18),
            total_label,
            font=11,
            color=self.gui.COLOR_MUTED,
            anchor="mm",
        )

        # Missing media stats on the right
        stats = []
        if self.config.box_enabled and roms_data.roms_without_box:
            badge = pgettext("media badge", "B")
            stats.append(f"{badge}:{len(roms_data.roms_without_box)}")
        if self.config.preview_enabled and roms_data.roms_without_preview:
            badge = pgettext("media badge", "P")
            stats.append(f"{badge}:{len(roms_data.roms_without_preview)}")
        if self.config.synopsis_enabled and roms_data.roms_without_synopsis:
            badge = pgettext("media badge", "T")
            stats.append(f"{badge}:{len(roms_data.roms_without_synopsis)}")

        if stats:
            missing_text = "  ".join(stats)
            self.gui.draw_text(
                (620, 18),
                missing_text,
                font=11,
                color=self.gui.COLOR_MUTED,
                anchor="rm",
            )

        # Page indicator
        total_pages = max(
            1,
            (len(roms_data.roms_to_scrape) + self.max_elem - 1) // self.max_elem,
        )
        current_page = (self.roms_selected_position // self.max_elem) + 1
        self.gui.draw_text(
            (400, 18),
            f"{current_page}/{total_pages}",
            font=11,
            color=self.gui.COLOR_MUTED,
            anchor="mm",
        )

    def _draw_roms_list(self, roms_data: RomsData) -> None:
        """Draw the list of ROMs with pagination."""
        start_idx = (self.roms_selected_position // self.max_elem) * self.max_elem
        end_idx = start_idx + self.max_elem

        for i, rom in enumerate(roms_data.roms_to_scrape[start_idx:end_idx]):
            is_selected = i == (self.roms_selected_position % self.max_elem)
            self._draw_rom_row(rom, i, is_selected, roms_data)

    def _draw_rom_row(
        self, rom: Rom, index: int, selected: bool, roms_data: RomsData
    ) -> None:
        """Draw a single ROM row with status badges."""
        y_pos = 50 + (index * 35)

        # Determine what media already exists
        has_box = self.config.box_enabled and rom not in roms_data.roms_without_box
        has_preview = (
            self.config.preview_enabled and rom not in roms_data.roms_without_preview
        )
        has_text = (
            self.config.synopsis_enabled and rom not in roms_data.roms_without_synopsis
        )

        # Truncate ROM name if too long
        max_length = 45
        display_name = (
            rom.name[:max_length] + "..." if len(rom.name) > max_length else rom.name
        )

        # Row background
        row_fill = (
            self.gui.COLOR_ROW_HOVER if selected else self.gui.COLOR_SECONDARY_DARK
        )
        self.gui.draw_rectangle_r(
            [20, y_pos, 620, y_pos + 32],
            6,
            fill=row_fill,
        )

        # Left accent bar for selected
        if selected:
            self.gui.draw_rectangle_r(
                [20, y_pos, 24, y_pos + 32],
                2,
                fill=self.gui.COLOR_ACCENT_BAR,
            )

        # ROM name
        self.gui.draw_text(
            (30, y_pos + 16),
            display_name,
            font=14 if selected else 13,
            color=(self.gui.COLOR_WHITE if selected else self.gui.COLOR_MUTED),
            anchor="lm",
        )

        # Status badges (small colored dots/pills)
        badge_x = 615
        badges = []
        if self.config.box_enabled:
            badges.append((pgettext("media badge", "B"), has_box))
        if self.config.preview_enabled:
            badges.append((pgettext("media badge", "P"), has_preview))
        if self.config.synopsis_enabled:
            badges.append((pgettext("media badge", "T"), has_text))

        for label, has_it in reversed(badges):
            color = self.gui.COLOR_SUCCESS if has_it else self.gui.COLOR_SECONDARY_LIGHT
            self.gui.draw_rectangle_r(
                [badge_x - 18, y_pos + 8, badge_x, y_pos + 24],
                4,
                fill=color,
            )
            self.gui.draw_text(
                (badge_x - 9, y_pos + 16),
                label,
                font=10,
                color=self.gui.COLOR_WHITE if has_it else "#555555",
                anchor="mm",
            )
            badge_x -= 22

    def _draw_roms_controls(self) -> None:
        """Draw control buttons for ROM screen."""
        y = 453
        # SE label tracks the state that SELECT will switch to — clearer
        # than a generic "Filter".
        filter_label = (
            _("Missing") if (self.config and self.config.show_scraped_roms) else _("All")
        )
        self.gui.draw_controls(
            y,
            [
                (10, "ST", _("All")),
                (78, "A", _("Scrape")),
                (150, "X", _("Del")),
                (210, "Y", _("View")),
                (275, "SE", filter_label),
                (370, "B", _("Back")),
                (445, "M", _("Exit")),
            ],
        )

    def _show_rom_detail(self, roms_data: RomsData) -> None:
        """Show detailed view of selected ROM with scraped media previews.

        Up/Down while in this view cycles through the ROM list without
        making the user back out and press Y again.
        """
        if not roms_data.roms_to_scrape:
            return

        def _media_flags(rom, data):
            return (
                self.config.box_enabled and rom not in data.roms_without_box,
                self.config.preview_enabled and rom not in data.roms_without_preview,
                self.config.synopsis_enabled and rom not in data.roms_without_synopsis,
            )

        rom = roms_data.roms_to_scrape[self.roms_selected_position]
        has_box, has_preview, has_text = _media_flags(rom, roms_data)
        self._render_rom_detail(rom, roms_data, has_box, has_preview, has_text)

        # Blocking input loop — wait for user action
        while True:
            input.check_input()
            if input.key_pressed("B") or input.key_pressed("MENUF"):
                break

            if input.key_pressed("DY"):
                # Cycle through ROMs without leaving the detail view.
                total = len(roms_data.roms_to_scrape)
                if input.current_value == 1:
                    self.roms_selected_position = (
                        self.roms_selected_position + 1
                    ) % total
                else:
                    self.roms_selected_position = (
                        self.roms_selected_position - 1
                    ) % total
                rom = roms_data.roms_to_scrape[self.roms_selected_position]
                has_box, has_preview, has_text = _media_flags(rom, roms_data)
                self._render_rom_detail(rom, roms_data, has_box, has_preview, has_text)
                continue

            if input.key_pressed("A"):
                missing_media = (
                    (self.config.box_enabled and not has_box)
                    or (self.config.preview_enabled and not has_preview)
                    or (self.config.synopsis_enabled and not has_text)
                )
                if not missing_media:
                    continue
                self._scrape_single_rom(roms_data)
                self._clear_rom_cache()
                roms_data = self._prepare_roms_data()
                if roms_data is None:
                    break
                self.cached_roms_data = roms_data
                self.cached_system = self.selected_system
                has_box, has_preview, has_text = _media_flags(rom, roms_data)
                self._render_rom_detail(rom, roms_data, has_box, has_preview, has_text)

        self.skip_input_check = True

    def _render_rom_detail(
        self,
        rom: Rom,
        roms_data: RomsData,
        has_box: bool,
        has_preview: bool,
        has_text: bool,
    ) -> None:
        """Render the ROM detail screen."""
        interface_image = self.gui.create_image()
        self.gui.draw_active(interface_image)

        # Header bar
        self.gui.draw_rectangle_r([0, 0, 640, 36], 0, fill=self.gui.COLOR_HEADER_BG)
        display_name = rom.name[:50] + "..." if len(rom.name) > 50 else rom.name
        self.gui.draw_text(
            (20, 18),
            display_name,
            font=18,
            color=self.gui.COLOR_PRIMARY,
            anchor="lm",
        )

        # Content area
        self.gui.draw_rectangle_r(
            [10, 42, 630, 438], 10, fill=self.gui.COLOR_SECONDARY_DARK
        )

        # Determine layout based on what's enabled
        show_box = self.config.box_enabled
        show_preview = self.config.preview_enabled
        img_y = 52
        img_max_h = 180
        synopsis_y = img_y + img_max_h + 25

        if show_box and show_preview:
            # Side by side: box left, preview right
            self._draw_detail_media(
                roms_data.box_dir,
                rom.name,
                has_box,
                _("Box Art"),
                _("No Box Art"),
                20,
                img_y,
                285,
                img_max_h,
            )
            self._draw_detail_media(
                roms_data.preview_dir,
                rom.name,
                has_preview,
                _("Preview"),
                _("No Preview"),
                325,
                img_y,
                295,
                img_max_h,
            )
        elif show_box:
            # Box only, centered larger
            self._draw_detail_media(
                roms_data.box_dir,
                rom.name,
                has_box,
                _("Box Art"),
                _("No Box Art"),
                120,
                img_y,
                400,
                img_max_h,
            )
        elif show_preview:
            # Preview only, centered larger
            self._draw_detail_media(
                roms_data.preview_dir,
                rom.name,
                has_preview,
                _("Preview"),
                _("No Preview"),
                80,
                img_y,
                480,
                img_max_h,
            )
        else:
            synopsis_y = img_y

        # Synopsis and metadata sections
        if self.config.synopsis_enabled:
            synopsis_text = ""
            metadata_lines = []

            if has_text:
                synopsis_path = roms_data.synopsis_dir / f"{rom.name}.txt"
                try:
                    raw = synopsis_path.read_text(encoding="utf-8").strip()
                    synopsis_text, metadata_lines = self._parse_synopsis_file(raw)
                except Exception:
                    synopsis_text = ""

            # Synopsis header
            self.gui.draw_text(
                (25, synopsis_y),
                _("Synopsis"),
                font=14,
                color=self.gui.COLOR_PRIMARY,
            )
            self.gui.draw_line(
                (25, synopsis_y + 18),
                (120, synopsis_y + 18),
                fill=self.gui.COLOR_PRIMARY_DARK,
                width=1,
            )

            max_synopsis_lines = 4 if metadata_lines else 7
            if has_text and synopsis_text:
                self._draw_wrapped_text(
                    synopsis_text,
                    25,
                    synopsis_y + 25,
                    590,
                    max_lines=max_synopsis_lines,
                )
            elif not has_text:
                self.gui.draw_text(
                    (25, synopsis_y + 25),
                    _("Not yet scraped"),
                    font=11,
                    color=self.gui.COLOR_MUTED,
                )

            # Metadata card
            if metadata_lines:
                meta_y = synopsis_y + 25 + max_synopsis_lines * 16 + 8
                # Clamp to available space
                max_meta_bot = 436
                avail = max_meta_bot - meta_y - 12
                max_meta_lines = max(0, avail // 18)
                visible_meta = metadata_lines[:max_meta_lines]
                if visible_meta:
                    meta_bot = meta_y + len(visible_meta) * 18 + 12
                    self.gui.draw_rectangle_r(
                        [20, meta_y, 620, meta_bot],
                        6,
                        fill=self.gui.COLOR_ROW_HOVER,
                    )
                    for i, (key, value) in enumerate(visible_meta):
                        ly = meta_y + 8 + i * 18
                        label = _(METADATA_LABELS[key]) if key in METADATA_LABELS else key
                        self.gui.draw_text(
                            (30, ly),
                            f"{label}:",
                            font=11,
                            color=self.gui.COLOR_PRIMARY,
                        )
                        self.gui.draw_text(
                            (130, ly),
                            value,
                            font=11,
                            color=self.gui.COLOR_WHITE,
                        )

        # Separator line above controls
        self.gui.draw_line(
            (10, 443), (630, 443), fill=self.gui.COLOR_SECONDARY_LIGHT, width=1
        )

        # Controls
        y = 453
        missing_media = (
            (self.config.box_enabled and not has_box)
            or (self.config.preview_enabled and not has_preview)
            or (self.config.synopsis_enabled and not has_text)
        )
        if missing_media:
            self.gui.draw_controls(
                y,
                [
                    (15, "A", _("Scrape")),
                    (130, "B", _("Back")),
                ],
            )
        else:
            self.gui.draw_controls(
                y,
                [
                    (15, "B", _("Back")),
                ],
            )

        self.gui.draw_paint()

    def _draw_detail_media(
        self,
        media_dir: Path,
        rom_name: str,
        has_media: bool,
        label: str,
        missing_label: str,
        x: int,
        y: int,
        max_w: int,
        max_h: int,
    ) -> None:
        """Draw a media thumbnail or placeholder in the detail view."""
        # Background panel
        self.gui.draw_rectangle_r(
            [x, y, x + max_w, y + max_h],
            6,
            fill=self.gui.COLOR_SECONDARY_LIGHT,
        )

        if has_media:
            media_path = media_dir / f"{rom_name}.png"
            pad = 4
            img = self.gui.load_image_cached(
                str(media_path), max_w - pad * 2, max_h - pad * 2
            )
            if img:
                # Center within panel
                cx = x + (max_w - img.get_width()) // 2
                cy = y + (max_h - img.get_height()) // 2
                self.gui.blit(img, (cx, cy))
            else:
                self.gui.draw_text(
                    (x + max_w // 2, y + max_h // 2),
                    _("Load error"),
                    font=11,
                    color=self.gui.COLOR_MUTED,
                    anchor="mm",
                )
        else:
            self.gui.draw_text(
                (x + max_w // 2, y + max_h // 2),
                missing_label,
                font=13,
                color=self.gui.COLOR_MUTED,
                anchor="mm",
            )

        # Label below panel
        self.gui.draw_text(
            (x + max_w // 2, y + max_h + 4),
            label,
            font=10,
            color=self.gui.COLOR_MUTED,
            anchor="mt",
        )

    @staticmethod
    def _parse_synopsis_file(raw: str) -> tuple:
        """Split a synopsis file into description text and metadata key-value pairs."""
        lines = raw.split("\n")
        synopsis_lines = []
        metadata = []
        in_metadata = False

        for line in lines:
            if not in_metadata and line == "" and synopsis_lines:
                in_metadata = True
                continue
            if in_metadata and ": " in line:
                key, _, value = line.partition(": ")
                metadata.append((key.strip(), value.strip()))
            else:
                if not in_metadata:
                    synopsis_lines.append(line)

        return "\n".join(synopsis_lines).strip(), metadata

    def _draw_wrapped_text(
        self, text: str, x: int, y: int, max_x: int, max_lines: int = 5
    ) -> None:
        """Draw word-wrapped text within bounds using actual font measurement."""
        font = self.gui.fontFile[11]
        max_width = max_x - x
        words = text.split()
        lines = []
        current_line = ""
        for word in words:
            test = f"{current_line} {word}".strip()
            if font.size(test)[0] > max_width:
                if current_line:
                    lines.append(current_line)
                current_line = word
            else:
                current_line = test
        if current_line:
            lines.append(current_line)

        for i, line in enumerate(lines[:max_lines]):
            if i == max_lines - 1 and len(lines) > max_lines:
                # Truncate with ellipsis using measured width
                while font.size(line + "...")[0] > max_width and len(line) > 0:
                    line = line[:-1]
                line = line + "..."
            self.gui.draw_text(
                (x, y + i * 16), line, font=11, color=self.gui.COLOR_WHITE
            )

    def _exit_roms_menu(self) -> None:
        """Exit ROM menu and return to emulator selection."""
        self.current_window = "emulators"
        self.roms_selected_position = 0
        self._emulators_dirty = True

        # Clear any pending transitions to prevent conflicts
        self.pending_transition = False
        self.transition_data = None
        self.transition_target_system = ""

        self.skip_input_check = True


if __name__ == "__main__":
    configure()
    app = App()

    # argv[1] is screen resolution (e.g. "640x480")
    if len(sys.argv) > 1 and "x" in sys.argv[1]:
        try:
            w, h = sys.argv[1].split("x")
            app._display_width = int(w)
            app._display_height = int(h)
        except ValueError:
            pass

    settings_dir = str(Path.cwd())
    logger.log_info(f"Starting application from: {settings_dir}")
    logger.log_info(f"Display: {app._display_width}x{app._display_height}")

    app.start(settings_dir)

    while True:
        try:
            app.update()
        except KeyboardInterrupt:
            logger.log_info("KeyboardInterrupt received, exiting...")
            break
        except Exception as e:
            logger.log_error(f"Exception in main loop: {e}")
            logger.log_error("Application will exit due to unhandled exception")
            break
