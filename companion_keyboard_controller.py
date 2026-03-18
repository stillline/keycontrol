#!/usr/bin/env python3
"""
Bitfocus Companion Keyboard Controller
Controls Companion buttons directly via HTTP API using USB keyboard input.

Requirements:
- sudo privileges (to access input devices, not needed for --test-only)
- evdev library: pip install evdev
- requests library: pip install requests

Usage:
# Basic usage with default settings (localhost:8000)
sudo python3 companion_keyboard_controller.py

# Test connection without keyboard access
python3 companion_keyboard_controller.py --test-only

# Use custom host and port
sudo python3 companion_keyboard_controller.py --host 192.168.1.100 --port 8080

# Use with API authentication
sudo python3 companion_keyboard_controller.py --api-key your_api_key

# List available input devices
sudo python3 companion_keyboard_controller.py --list-devices

Features:
- Direct button triggering (no custom variables needed)
- Press-and-hold support (button stays pressed while key is held)
- Retry mechanism for failed API calls
- Support for API authentication
- Improved error handling and connection reliability
- Easy configuration of button mappings
- Automatic button release on script exit
"""

# ==========================================
# CONFIGURATION SECTION
# ==========================================
# Edit this section to change button mappings
# Format: {keyboard_key: (page, row, column)}

BUTTON_MAPPINGS = {
    # Companion buttons: key → {'type': 'companion', 'page': P, 'row': R, 'col': C}
    # HTTP actions:      key → {'type': 'http', 'method': 'POST', 'url': '...'}
    # Key names match evdev constants (e.g. 'KEY_1', 'KEY_EQUAL')

    # Companion buttons (existing 3-button mappings)
    'KEY_1':     {'type': 'companion', 'page': 1, 'row': 0, 'col': 0},
    'KEY_2':     {'type': 'companion', 'page': 1, 'row': 0, 'col': 2},
    'KEY_3':     {'type': 'companion', 'page': 1, 'row': 0, 'col': 1},

    'KEY_LEFTBRACE':  {'type': 'companion', 'page': 1, 'row': 1, 'col': 1},
    'KEY_RIGHTBRACE': {'type': 'companion', 'page': 1, 'row': 1, 'col': 0},

    # Knob 1 (left) - hardwired to volume keys in firmware
    'KEY_VOLUMEDOWN': {'type': 'companion', 'page': 1, 'row': 1, 'col': 0},  # CCW
    'KEY_VOLUMEUP':   {'type': 'companion', 'page': 1, 'row': 1, 'col': 1},  # CW

    # Knob 2 (right) - supports custom keys
    'KEY_J':          {'type': 'companion', 'page': 1, 'row': 1, 'col': 4},  # CCW
    'KEY_K':          {'type': 'companion', 'page': 1, 'row': 1, 'col': 3},  # CW

    'KEY_N':          {'type': 'companion', 'page': 1, 'row': 1, 'col': 2},
    'KEY_M':          {'type': 'companion', 'page': 1, 'row': 1, 'col': 5},

    # Scorebored HTTP actions (tap to increment)
    'KEY_0':     {'type': 'http', 'method': 'POST', 'url': 'http://localhost:3000/api/score/left/1'},
    'KEY_EQUAL': {'type': 'http', 'method': 'POST', 'url': 'http://localhost:3000/api/score/right/1'},

    # Add more mappings as needed:
    # 'KEY_4':     {'type': 'companion', 'page': 1, 'row': 1, 'col': 0},
}

# Combo mappings: hold modifier + press key → action
# Format: (modifier_key, action_key) → action_config
# The modifier key's normal action is suppressed when used in a combo
COMBO_MAPPINGS = {
    ('KEY_MINUS', 'KEY_0'):     {'type': 'http', 'method': 'POST', 'url': 'http://localhost:3000/api/score/left/-1'},
    ('KEY_MINUS', 'KEY_EQUAL'): {'type': 'http', 'method': 'POST', 'url': 'http://localhost:3000/api/score/right/-1'},
}
# ==========================================

import evdev
import requests
import signal
import sys
import time
import threading
import logging
import queue
from datetime import datetime
from threading import Thread, Lock
from concurrent.futures import ThreadPoolExecutor
from evdev import InputDevice, categorize, ecodes

class CompanionController:
    def __init__(self, companion_host="localhost", companion_port=8000, api_key=None):
        self.companion_host = companion_host
        self.companion_port = companion_port
        self.base_url = f"http://{companion_host}:{companion_port}"
        self.api_key = api_key
        self.device = None
        self.running = True
        self.session = requests.Session()

        # Performance tracking (must be before logging setup)
        self.last_event_time = time.time()
        self.event_count = 0
        self.hang_threshold = 2.0  # Log if any operation takes longer than 2 seconds
        self.total_api_time = 0.0
        self.api_call_count = 0

        # Thread-safe queues and state management
        self.http_queue = queue.Queue(maxsize=500)  # Queue for HTTP requests (increased for heavy testing)
        self.state_lock = Lock()  # Thread-safe state access
        self.pressed_buttons_threadsafe = set()  # Thread-safe pressed buttons tracking
        self.queue_stats = {'queued': 0, 'processed': 0, 'failed': 0}

        # Thread pool for HTTP requests (2 workers to handle concurrent requests)
        self.http_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="companion-http")
        self.worker_threads_running = True

        # Setup comprehensive logging (after performance vars are defined)
        self.setup_logging()

        # Set up authentication if API key provided
        if self.api_key:
            self.session.headers.update({"Authorization": f"Bearer {self.api_key}"})

        # Set default headers
        self.session.headers.update({"Content-Type": "application/json"})

        # Key mapping: evdev key code → action config
        self.key_mapping = {}

        # Track which buttons are currently pressed (to avoid duplicate calls)
        self.pressed_buttons = set()

        # Build key mapping from configuration
        for key_name, action in BUTTON_MAPPINGS.items():
            key_code = getattr(ecodes, key_name, None)
            if key_code is not None:
                self.key_mapping[key_code] = action
            else:
                print(f"⚠ Warning: {key_name} not found in evdev key codes")

        # Build combo mapping: (modifier_code, action_code) → action config
        self.combo_mapping = {}
        self.modifier_keys = set()  # Keys that can act as modifiers
        for (mod_name, act_name), action in COMBO_MAPPINGS.items():
            mod_code = getattr(ecodes, mod_name, None)
            act_code = getattr(ecodes, act_name, None)
            if mod_code is not None and act_code is not None:
                self.combo_mapping[(mod_code, act_code)] = action
                self.modifier_keys.add(mod_code)
            else:
                print(f"⚠ Warning: combo {mod_name}+{act_name} has invalid key names")

        # Keys that fire a single 'press' instead of down/up hold (knob encoders, etc.)
        # These keys generate rapid-fire events so hold behavior is not useful
        # They bypass the queue and use fire-and-forget with rate limiting
        self.instant_keys = set()
        instant_key_names = ['KEY_VOLUMEUP', 'KEY_VOLUMEDOWN', 'KEY_J', 'KEY_K']
        for name in instant_key_names:
            code = getattr(ecodes, name, None)
            if code is not None and code in self.key_mapping:
                self.instant_keys.add(code)

        # Rate limiting for instant keys: track last fire time per key
        self.instant_key_last_fire = {}
        self.instant_key_min_interval = 0.15  # Min seconds between fires for same key

        # Double-tap detection: key → (last_tap_time, action_config)
        # If the same key is tapped twice within double_tap_window seconds, fire the double-tap action
        self.double_tap_actions = {}
        self.double_tap_last_tap = {}
        self.double_tap_window = 0.4  # seconds
        double_tap_config = {
            'KEY_MINUS': {'type': 'http', 'method': 'POST', 'url': 'http://localhost:3000/api/swap-sides'},
        }
        for key_name, action in double_tap_config.items():
            code = getattr(ecodes, key_name, None)
            if code is not None:
                self.double_tap_actions[code] = action

        # Modifier state tracking
        self.held_keys = set()          # Currently physically held key codes
        self.modifier_used = set()      # Modifiers that were used in a combo (suppress their normal action)

        # Setup signal handler for graceful exit
        signal.signal(signal.SIGINT, self.signal_handler)
        signal.signal(signal.SIGTERM, self.signal_handler)

        # Start background HTTP worker threads
        self.start_http_workers()

    def setup_logging(self):
        """Setup comprehensive logging for debugging hangs and performance."""
        # Setup logger for this instance
        self.logger = logging.getLogger('companion_keyboard')
        self.logger.setLevel(logging.DEBUG)

        # Clear any existing handlers
        self.logger.handlers.clear()

        # Console handler with detailed format
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(logging.INFO)

        # File handler for detailed logs
        file_handler = logging.FileHandler('/tmp/companion_keyboard_debug.log')
        file_handler.setLevel(logging.DEBUG)

        # Detailed formatter for debugging
        formatter = logging.Formatter(
            '%(asctime)s.%(msecs)03d [%(levelname)s] %(message)s',
            datefmt='%Y-%m-%d %H:%M:%S'
        )

        console_handler.setFormatter(formatter)
        file_handler.setFormatter(formatter)

        self.logger.addHandler(console_handler)
        self.logger.addHandler(file_handler)

        self.logger.info("=== Companion Keyboard Controller Started ===")
        self.logger.info(f"Target: {self.base_url}")
        self.logger.info(f"Hang threshold: {self.hang_threshold}s")
        self.logger.info(f"Debug log: /tmp/companion_keyboard_debug.log")

    def log_timing(self, operation_name, start_time, end_time, success=True, details=None):
        """Log timing information for operations to detect hangs."""
        duration = end_time - start_time
        self.total_api_time += duration
        self.api_call_count += 1

        level = logging.INFO
        status = "✓" if success else "✗"

        # Highlight slow operations
        if duration > self.hang_threshold:
            level = logging.WARNING
            status = "⚠"

        message = f"{status} {operation_name}: {duration:.3f}s"
        if details:
            message += f" - {details}"

        self.logger.log(level, message)

        # Log cumulative stats periodically
        if self.api_call_count % 10 == 0:
            avg_time = self.total_api_time / self.api_call_count
            self.logger.info(f"API Stats: {self.api_call_count} calls, avg {avg_time:.3f}s/call")

    def log_event_timing(self):
        """Log timing between keyboard events to detect processing delays."""
        now = time.time()
        since_last = now - self.last_event_time
        self.last_event_time = now
        self.event_count += 1

        if since_last > self.hang_threshold and self.event_count > 1:
            self.logger.warning(f"⚠ Slow event processing: {since_last:.3f}s since last event")

        self.logger.debug(f"Event #{self.event_count}, {since_last:.3f}s since last")

    def start_http_workers(self):
        """Start background HTTP worker threads."""
        self.logger.info("🚀 Starting HTTP worker threads for non-blocking operation")
        # Workers are managed by ThreadPoolExecutor, no manual thread management needed

    def queue_http_request(self, request_type, page, row, column, callback=None):
        """Queue an HTTP request for background processing.

        Args:
            request_type: 'press', 'down', or 'up'
            page, row, column: Button coordinates
            callback: Optional function to call with (success, duration, details) when done
        """
        try:
            request_data = {
                'type': request_type,
                'page': page,
                'row': row,
                'column': column,
                'callback': callback,
                'queued_time': time.time()
            }

            self.http_queue.put(request_data, timeout=0.1)  # Non-blocking put with short timeout

            with self.state_lock:
                self.queue_stats['queued'] += 1

            self.logger.debug(f"🔄 Queued {request_type} request for [{page},{row},{column}]")

            # Submit to thread pool
            future = self.http_executor.submit(self._process_http_request, request_data)
            return True

        except queue.Full:
            self.logger.error(f"❌ HTTP queue full! Dropping {request_type} request for [{page},{row},{column}]")
            return False
        except Exception as e:
            self.logger.error(f"❌ Failed to queue HTTP request: {e}")
            return False

    def _process_http_request(self, request_data):
        """Process a single HTTP request in background thread."""
        request_type = request_data['type']
        page = request_data['page']
        row = request_data['row']
        column = request_data['column']
        callback = request_data['callback']
        queued_time = request_data['queued_time']

        start_time = time.time()
        queue_wait = start_time - queued_time

        if queue_wait > 0.1:  # Log if request waited more than 100ms in queue
            self.logger.warning(f"⏱️ Request waited {queue_wait:.3f}s in queue: {request_type} [{page},{row},{column}]")

        try:
            # Call the appropriate HTTP method based on request type
            if request_type == 'press':
                success = self._http_press_button(page, row, column)
            elif request_type == 'down':
                success = self._http_press_button_down(page, row, column)
            elif request_type == 'up':
                success = self._http_press_button_up(page, row, column)
            else:
                self.logger.error(f"❌ Unknown request type: {request_type}")
                success = False

            end_time = time.time()
            duration = end_time - start_time

            with self.state_lock:
                if success:
                    self.queue_stats['processed'] += 1
                else:
                    self.queue_stats['failed'] += 1

            # Call callback if provided
            if callback:
                callback(success, duration, f"{request_type} [{page},{row},{column}]")

            return success

        except Exception as e:
            end_time = time.time()
            duration = end_time - start_time

            # Log different types of exceptions with appropriate detail
            if isinstance(e, requests.exceptions.ConnectionError):
                self.logger.warning(f"🔌 Connection error in worker: {e}")
            elif isinstance(e, requests.exceptions.Timeout):
                self.logger.warning(f"⏱️ Timeout error in worker: {e}")
            elif isinstance(e, requests.exceptions.HTTPError):
                self.logger.warning(f"📡 HTTP error in worker: {e}")
            else:
                self.logger.error(f"❌ Unexpected worker exception: {type(e).__name__}: {e}")

            with self.state_lock:
                self.queue_stats['failed'] += 1

            if callback:
                callback(False, duration, f"Exception: {type(e).__name__}")

            return False

    def get_queue_stats(self):
        """Get thread-safe queue statistics."""
        with self.state_lock:
            stats = self.queue_stats.copy()
            stats['queue_size'] = self.http_queue.qsize()
            return stats

    def shutdown_workers(self):
        """Shutdown background HTTP workers gracefully."""
        self.logger.info("🛑 Shutting down HTTP workers...")
        self.worker_threads_running = False

        # Shutdown the thread pool executor
        self.http_executor.shutdown(wait=True, timeout=10)
        self.logger.info("✅ HTTP workers shut down completed")

    def signal_handler(self, signum, frame):
        """Handle Ctrl+C and other termination signals gracefully."""
        shutdown_start = time.time()
        print("\nShutdown signal received. Exiting gracefully...")
        self.logger.info(f"Shutdown signal {signum} received, starting graceful exit")
        self.running = False

        # Release any pressed buttons before exiting (using thread-safe state)
        with self.state_lock:
            pressed_buttons_copy = list(self.pressed_buttons_threadsafe)

        if pressed_buttons_copy:
            print("Releasing any held buttons...")
            self.logger.warning(f"Releasing {len(pressed_buttons_copy)} held buttons during shutdown")
            for page, row, column in pressed_buttons_copy:
                button_start = time.time()
                # Queue the release request (non-blocking)
                self.press_companion_button_up(page, row, column)
                # Remove from state immediately to prevent duplicates
                with self.state_lock:
                    self.pressed_buttons_threadsafe.discard((page, row, column))
                button_end = time.time()
                queue_time = button_end - button_start
                if queue_time > 0.1:
                    self.logger.warning(f"Slow shutdown button queue: {queue_time:.3f}s")

        # Shutdown HTTP workers
        self.shutdown_workers()

        if self.device:
            self.device.close()

        shutdown_end = time.time()
        shutdown_duration = shutdown_end - shutdown_start
        if shutdown_duration > 5.0:
            self.logger.error(f"⚠ SLOW SHUTDOWN: took {shutdown_duration:.3f}s")
        else:
            self.logger.info(f"Clean shutdown completed in {shutdown_duration:.3f}s")

        sys.exit(0)

    def list_input_devices(self):
        """List all available input devices."""
        devices = [evdev.InputDevice(path) for path in evdev.list_devices()]

        print("Available input devices:")
        print("-" * 50)
        for device in devices:
            print(f"Device: {device.path}")
            print(f"  Name: {device.name}")
            print(f"  Physical: {device.phys}")
            capabilities = device.capabilities()
            if ecodes.EV_KEY in capabilities:
                print(f"  Type: Keyboard/Input device")
            print()

        return devices

    def find_keyboard_device(self):
        """Find a USB keyboard device, preferring macro keyboards."""
        devices = [evdev.InputDevice(path) for path in evdev.list_devices()]

        # First, try to find PCsensor MK321G specifically
        for device in devices:
            if "pcsensor" in device.name.lower() and "keyboard" in device.name.lower():
                print(f"Found PCsensor macro keyboard: {device.name} at {device.path}")
                return device

        # Then try USB Composite Device (CH552-based macro keyboards)
        for device in devices:
            if "usb composite device" in device.name.lower() and "keyboard" in device.name.lower():
                print(f"Found USB macro keyboard: {device.name} at {device.path}")
                return device

        return None

    def _http_press_button(self, page, row, column, max_retries=3):
        """Press a Companion button using the location API."""
        operation_start = time.time()
        url = f"{self.base_url}/api/location/{page}/{row}/{column}/press"

        self.logger.debug(f"Starting button press: Page {page}, Row {row}, Column {column}")

        for attempt in range(max_retries):
            attempt_start = time.time()
            try:
                self.logger.debug(f"HTTP POST attempt {attempt + 1}/{max_retries}: {url}")
                response = self.session.post(url, timeout=5)
                attempt_end = time.time()

                attempt_duration = attempt_end - attempt_start
                if attempt_duration > 1.0:  # Log slow requests
                    self.logger.warning(f"Slow HTTP request: {attempt_duration:.3f}s for attempt {attempt + 1}")

                if response.status_code in [200, 201, 204]:
                    operation_end = time.time()
                    self.log_timing(f"Button Press [{page},{row},{column}]", operation_start, operation_end, True, f"HTTP {response.status_code}")
                    print(f"✓ Pressed button at Page {page}, Row {row}, Column {column}")
                    return True
                elif response.status_code == 404:
                    operation_end = time.time()
                    self.log_timing(f"Button Press [{page},{row},{column}]", operation_start, operation_end, False, "Button not found")
                    print(f"✗ Button not found at Page {page}, Row {row}, Column {column}")
                    print(f"  Make sure a button exists at this location in Companion.")
                    return False
                elif response.status_code == 400:
                    operation_end = time.time()
                    self.log_timing(f"Button Press [{page},{row},{column}]", operation_start, operation_end, False, "Invalid location")
                    print(f"✗ Invalid button location: Page {page}, Row {row}, Column {column}")
                    print(f"  Check that the page/row/column numbers are valid.")
                    return False
                else:
                    if attempt < max_retries - 1:
                        print(f"⚠ HTTP {response.status_code} on attempt {attempt + 1}. Retrying...")
                        self.logger.warning(f"HTTP {response.status_code} on attempt {attempt + 1}, retrying in 0.5s")
                        time.sleep(0.5)
                    else:
                        operation_end = time.time()
                        self.log_timing(f"Button Press [{page},{row},{column}]", operation_start, operation_end, False, f"HTTP {response.status_code}")
                        print(f"✗ Failed to press button: HTTP {response.status_code}")
                        if response.text:
                            print(f"  Response: {response.text[:100]}")

            except requests.exceptions.RequestException as e:
                attempt_end = time.time()
                attempt_duration = attempt_end - attempt_start

                if attempt < max_retries - 1:
                    print(f"⚠ Connection error on attempt {attempt + 1}: {e}. Retrying...")
                    self.logger.warning(f"Network error attempt {attempt + 1} ({attempt_duration:.3f}s): {type(e).__name__}: {e}")
                    time.sleep(0.5)
                else:
                    operation_end = time.time()
                    self.log_timing(f"Button Press [{page},{row},{column}]", operation_start, operation_end, False, f"Network error: {type(e).__name__}")
                    print(f"✗ Network error after {max_retries} attempts: {e}")

        operation_end = time.time()
        total_duration = operation_end - operation_start
        self.logger.error(f"Button press failed after {total_duration:.3f}s and {max_retries} attempts")
        return False

    def _http_press_button_down(self, page, row, column, max_retries=3):
        """Press and hold a Companion button (down action only)."""
        operation_start = time.time()
        url = f"{self.base_url}/api/location/{page}/{row}/{column}/down"

        self.logger.debug(f"Starting button DOWN: Page {page}, Row {row}, Column {column}")

        for attempt in range(max_retries):
            attempt_start = time.time()
            try:
                self.logger.debug(f"HTTP POST DOWN attempt {attempt + 1}/{max_retries}: {url}")
                response = self.session.post(url, timeout=5)
                attempt_end = time.time()

                attempt_duration = attempt_end - attempt_start
                if attempt_duration > 1.0:
                    self.logger.warning(f"Slow HTTP DOWN request: {attempt_duration:.3f}s for attempt {attempt + 1}")

                if response.status_code in [200, 201, 204]:
                    operation_end = time.time()
                    self.log_timing(f"Button DOWN [{page},{row},{column}]", operation_start, operation_end, True, f"HTTP {response.status_code}")
                    print(f"✓ Pressed DOWN button at Page {page}, Row {row}, Column {column}")
                    return True
                elif response.status_code == 404:
                    operation_end = time.time()
                    self.log_timing(f"Button DOWN [{page},{row},{column}]", operation_start, operation_end, False, "Button not found")
                    print(f"✗ Button not found at Page {page}, Row {row}, Column {column}")
                    return False
                else:
                    if attempt < max_retries - 1:
                        print(f"⚠ HTTP {response.status_code} on attempt {attempt + 1}. Retrying...")
                        self.logger.warning(f"HTTP {response.status_code} on DOWN attempt {attempt + 1}, retrying in 0.5s")
                        time.sleep(0.5)
                    else:
                        operation_end = time.time()
                        self.log_timing(f"Button DOWN [{page},{row},{column}]", operation_start, operation_end, False, f"HTTP {response.status_code}")
                        print(f"✗ Failed to press button down: HTTP {response.status_code}")

            except requests.exceptions.RequestException as e:
                attempt_end = time.time()
                attempt_duration = attempt_end - attempt_start

                if attempt < max_retries - 1:
                    print(f"⚠ Connection error on attempt {attempt + 1}: {e}. Retrying...")
                    self.logger.warning(f"Network error DOWN attempt {attempt + 1} ({attempt_duration:.3f}s): {type(e).__name__}: {e}")
                    time.sleep(0.5)
                else:
                    operation_end = time.time()
                    self.log_timing(f"Button DOWN [{page},{row},{column}]", operation_start, operation_end, False, f"Network error: {type(e).__name__}")
                    print(f"✗ Network error after {max_retries} attempts: {e}")

        operation_end = time.time()
        total_duration = operation_end - operation_start
        self.logger.error(f"Button DOWN failed after {total_duration:.3f}s and {max_retries} attempts")
        return False

    def _http_press_button_up(self, page, row, column, max_retries=3):
        """Release a Companion button (up action only)."""
        operation_start = time.time()
        url = f"{self.base_url}/api/location/{page}/{row}/{column}/up"

        self.logger.debug(f"Starting button UP: Page {page}, Row {row}, Column {column}")

        for attempt in range(max_retries):
            attempt_start = time.time()
            try:
                self.logger.debug(f"HTTP POST UP attempt {attempt + 1}/{max_retries}: {url}")
                response = self.session.post(url, timeout=5)
                attempt_end = time.time()

                attempt_duration = attempt_end - attempt_start
                if attempt_duration > 1.0:
                    self.logger.warning(f"Slow HTTP UP request: {attempt_duration:.3f}s for attempt {attempt + 1}")

                if response.status_code in [200, 201, 204]:
                    operation_end = time.time()
                    self.log_timing(f"Button UP [{page},{row},{column}]", operation_start, operation_end, True, f"HTTP {response.status_code}")
                    print(f"✓ Released UP button at Page {page}, Row {row}, Column {column}")
                    return True
                elif response.status_code == 404:
                    operation_end = time.time()
                    self.log_timing(f"Button UP [{page},{row},{column}]", operation_start, operation_end, False, "Button not found")
                    print(f"✗ Button not found at Page {page}, Row {row}, Column {column}")
                    return False
                else:
                    if attempt < max_retries - 1:
                        print(f"⚠ HTTP {response.status_code} on attempt {attempt + 1}. Retrying...")
                        self.logger.warning(f"HTTP {response.status_code} on UP attempt {attempt + 1}, retrying in 0.5s")
                        time.sleep(0.5)
                    else:
                        operation_end = time.time()
                        self.log_timing(f"Button UP [{page},{row},{column}]", operation_start, operation_end, False, f"HTTP {response.status_code}")
                        print(f"✗ Failed to release button: HTTP {response.status_code}")

            except requests.exceptions.RequestException as e:
                attempt_end = time.time()
                attempt_duration = attempt_end - attempt_start

                if attempt < max_retries - 1:
                    print(f"⚠ Connection error on attempt {attempt + 1}: {e}. Retrying...")
                    self.logger.warning(f"Network error UP attempt {attempt + 1} ({attempt_duration:.3f}s): {type(e).__name__}: {e}")
                    time.sleep(0.5)
                else:
                    operation_end = time.time()
                    self.log_timing(f"Button UP [{page},{row},{column}]", operation_start, operation_end, False, f"Network error: {type(e).__name__}")
                    print(f"✗ Network error after {max_retries} attempts: {e}")

        operation_end = time.time()
        total_duration = operation_end - operation_start
        self.logger.error(f"Button UP failed after {total_duration:.3f}s and {max_retries} attempts")
        return False

    def _http_generic_request(self, method, url, max_retries=3):
        """Make a generic HTTP request (for scorebored and other non-Companion APIs)."""
        operation_start = time.time()
        self.logger.debug(f"Starting {method} request to {url}")

        for attempt in range(max_retries):
            try:
                response = self.session.request(method, url, timeout=5)
                if response.status_code in [200, 201, 204]:
                    operation_end = time.time()
                    self.log_timing(f"HTTP {method} {url}", operation_start, operation_end, True, f"HTTP {response.status_code}")
                    print(f"✓ {method} {url} → {response.status_code}")
                    return True
                else:
                    if attempt < max_retries - 1:
                        self.logger.warning(f"HTTP {response.status_code} on attempt {attempt + 1}, retrying")
                        time.sleep(0.5)
                    else:
                        operation_end = time.time()
                        self.log_timing(f"HTTP {method} {url}", operation_start, operation_end, False, f"HTTP {response.status_code}")
                        print(f"✗ {method} {url} failed: HTTP {response.status_code}")
            except requests.exceptions.RequestException as e:
                if attempt < max_retries - 1:
                    self.logger.warning(f"Network error attempt {attempt + 1}: {type(e).__name__}: {e}")
                    time.sleep(0.5)
                else:
                    operation_end = time.time()
                    self.log_timing(f"HTTP {method} {url}", operation_start, operation_end, False, f"Network error: {type(e).__name__}")
                    print(f"✗ Network error after {max_retries} attempts: {e}")
        return False

    def press_companion_button(self, page, row, column):
        """Press a Companion button using non-blocking queue system."""
        def success_callback(success, duration, details):
            if success:
                self.logger.info(f"✓ Button Press [{page},{row},{column}]: {duration:.3f}s - {details}")
                print(f"✓ Pressed button at Page {page}, Row {row}, Column {column}")
            else:
                self.logger.error(f"✗ Button Press [{page},{row},{column}] failed: {details}")
                print(f"✗ Failed to press button at Page {page}, Row {row}, Column {column}")

        return self.queue_http_request('press', page, row, column, success_callback)

    def press_companion_button_down(self, page, row, column):
        """Press and hold a Companion button (down action) using non-blocking queue system."""
        def success_callback(success, duration, details):
            if success:
                self.logger.info(f"✓ Button DOWN [{page},{row},{column}]: {duration:.3f}s - {details}")
                print(f"✓ Pressed DOWN button at Page {page}, Row {row}, Column {column}")
                # Update pressed buttons state thread-safely
                with self.state_lock:
                    self.pressed_buttons_threadsafe.add((page, row, column))
            else:
                self.logger.error(f"✗ Button DOWN [{page},{row},{column}] failed: {details}")
                print(f"✗ Failed to press button down at Page {page}, Row {row}, Column {column}")

        return self.queue_http_request('down', page, row, column, success_callback)

    def press_companion_button_up(self, page, row, column):
        """Release a Companion button (up action) using non-blocking queue system."""
        def success_callback(success, duration, details):
            if success:
                self.logger.info(f"✓ Button UP [{page},{row},{column}]: {duration:.3f}s - {details}")
                print(f"✓ Released UP button at Page {page}, Row {row}, Column {column}")
                # Update pressed buttons state thread-safely
                with self.state_lock:
                    self.pressed_buttons_threadsafe.discard((page, row, column))
            else:
                self.logger.error(f"✗ Button UP [{page},{row},{column}] failed: {details}")
                print(f"✗ Failed to release button at Page {page}, Row {row}, Column {column}")

        return self.queue_http_request('up', page, row, column, success_callback)

    def trigger_button_action(self, page, row, column):
        """Trigger a button press action directly (for testing)."""
        return self.press_companion_button(page, row, column)

    def _fire_action(self, action_config, key_name, direct=False):
        """Fire an action (companion or http) based on config.

        Args:
            direct: If True, bypass the queue and fire directly in a thread.
                    Used for rapid-fire keys (knobs) to avoid queue overflow.
        """
        if action_config['type'] == 'http':
            url = action_config['url']
            method = action_config.get('method', 'POST')
            self.logger.info(f"🔽 Key pressed: {key_name} → {method} {url}")
            print(f"Key pressed: {key_name} → {method} {url}")
            self.http_executor.submit(self._http_generic_request, method, url)

        elif action_config['type'] == 'companion':
            page = action_config['page']
            row = action_config['row']
            col = action_config['col']
            self.logger.info(f"🔽 Key pressed: {key_name} → Companion Page {page}, Row {row}, Col {col}")
            print(f"Key pressed: {key_name} → Companion Page {page}, Row {row}, Col {col}")
            if direct:
                # Bypass queue - fire and forget directly in thread pool
                self.http_executor.submit(self._http_press_button, page, row, col, 1)
            else:
                self.press_companion_button(page, row, col)

    def handle_key_event(self, event):
        """Handle keyboard key events with modifier combo support."""
        self.log_event_timing()

        if event.type != ecodes.EV_KEY:
            return

        event_start = time.time()
        key_code = event.code
        key_name = ecodes.KEY.get(key_code, f"KEY_{key_code}")

        if event.value == 1:  # Key pressed down
            self.held_keys.add(key_code)

            # Check if a combo matches (any held modifier + this key)
            combo_fired = False
            for mod_code in self.modifier_keys:
                if mod_code in self.held_keys and mod_code != key_code:
                    combo = (mod_code, key_code)
                    if combo in self.combo_mapping:
                        mod_name = ecodes.KEY.get(mod_code, f"KEY_{mod_code}")
                        action_config = self.combo_mapping[combo]
                        self.logger.info(f"🔀 Combo: {mod_name}+{key_name}")
                        print(f"Combo: {mod_name}+{key_name}")
                        self._fire_action(action_config, f"{mod_name}+{key_name}")
                        self.modifier_used.add(mod_code)
                        combo_fired = True
                        break

            if not combo_fired:
                # If this is a modifier key, just track it — wait for release to fire normal action
                if key_code in self.modifier_keys:
                    self.logger.debug(f"Modifier {key_name} held, waiting for combo or release")
                # Normal key with mapping — handle companion hold or http fire
                elif key_code in self.key_mapping:
                    action_config = self.key_mapping[key_code]
                    if key_code in self.instant_keys:
                        # Instant keys (knobs) - rate limited, bypass queue
                        now = time.time()
                        last = self.instant_key_last_fire.get(key_code, 0)
                        if now - last >= self.instant_key_min_interval:
                            self.instant_key_last_fire[key_code] = now
                            self._fire_action(action_config, key_name, direct=True)
                        else:
                            self.logger.debug(f"Rate limited: {key_name} (too fast)")
                    elif action_config['type'] == 'companion':
                        page = action_config['page']
                        row = action_config['row']
                        col = action_config['col']
                        button_id = (page, row, col)
                        with self.state_lock:
                            already_pressed = button_id in self.pressed_buttons_threadsafe
                        if not already_pressed:
                            self.logger.info(f"🔽 Key pressed: {key_name} → HOLDING button at Page {page}, Row {row}, Column {col}")
                            print(f"Key pressed: {key_name} → HOLDING button at Page {page}, Row {row}, Column {col}")
                            self.press_companion_button_down(page, row, col)
                    elif action_config['type'] == 'http':
                        self._fire_action(action_config, key_name)

        elif event.value == 0:  # Key released
            self.held_keys.discard(key_code)

            # If modifier was released without being used in a combo, check for double-tap or fire normal action
            if key_code in self.modifier_keys:
                if key_code not in self.modifier_used:
                    # Check for double-tap
                    if key_code in self.double_tap_actions:
                        now = time.time()
                        last = self.double_tap_last_tap.get(key_code, 0)
                        if now - last <= self.double_tap_window:
                            # Double-tap detected
                            self.double_tap_last_tap[key_code] = 0  # Reset so triple-tap doesn't re-fire
                            action_config = self.double_tap_actions[key_code]
                            self.logger.info(f"👆👆 Double-tap: {key_name}")
                            print(f"Double-tap: {key_name}")
                            self._fire_action(action_config, f"double:{key_name}")
                        else:
                            self.double_tap_last_tap[key_code] = now
                            # Single tap — fire normal action if mapped
                            if key_code in self.key_mapping:
                                self.logger.info(f"🔼 Modifier {key_name} released (no combo) → firing normal action")
                                self._fire_action(self.key_mapping[key_code], key_name)
                    elif key_code in self.key_mapping:
                        self.logger.info(f"🔼 Modifier {key_name} released (no combo) → firing normal action")
                        self._fire_action(self.key_mapping[key_code], key_name)
                self.modifier_used.discard(key_code)

            # Instant keys don't need release handling
            elif key_code in self.instant_keys:
                pass

            # Release companion buttons on key up
            elif key_code in self.key_mapping:
                action_config = self.key_mapping[key_code]
                if action_config['type'] == 'companion':
                    page = action_config['page']
                    row = action_config['row']
                    col = action_config['col']
                    button_id = (page, row, col)
                    with self.state_lock:
                        is_pressed = button_id in self.pressed_buttons_threadsafe
                    if is_pressed:
                        self.logger.info(f"🔼 Key released: {key_name} → RELEASING button at Page {page}, Row {row}, Column {col}")
                        print(f"Key released: {key_name} → RELEASING button at Page {page}, Row {row}, Column {col}")
                        self.press_companion_button_up(page, row, col)

        # Log total event handling time
        event_end = time.time()
        event_duration = event_end - event_start
        ev_action = "PRESS" if event.value == 1 else "RELEASE"

        if event_duration > self.hang_threshold:
            self.logger.error(f"🐢 SLOW EVENT PROCESSING: {key_name} {ev_action} took {event_duration:.3f}s (hang detected!)")
        else:
            self.logger.debug(f"Event processed: {key_name} {ev_action} in {event_duration:.3f}s")

    def test_companion_connection(self):
        """Test connection to Companion button API."""
        print(f"Testing connection to Companion at {self.base_url}...")

        # Test basic connectivity first
        try:
            response = self.session.get(f"{self.base_url}/", timeout=5)
            print(f"✓ Companion is reachable: HTTP {response.status_code}")
        except requests.exceptions.RequestException as e:
            print(f"✗ Cannot reach Companion server: {e}")
            print(f"  Make sure Companion is running on {self.base_url}")
            return False

        # Test the button press API with the first companion button
        if not self.key_mapping:
            print("⚠ No button mappings configured!")
            return False

        # Find the first companion mapping for testing
        first_companion = None
        for action in self.key_mapping.values():
            if action['type'] == 'companion':
                first_companion = action
                break

        if not first_companion:
            print("⚠ No Companion button mappings configured (HTTP-only mode)")
            return True

        page, row, column = first_companion['page'], first_companion['row'], first_companion['col']
        print(f"Testing button press API with Page {page}, Row {row}, Column {column}...")

        test_url = f"{self.base_url}/api/location/{page}/{row}/{column}/press"

        try:
            response = self.session.head(test_url, timeout=5)

            if response.status_code in [200, 201, 204]:
                print(f"✓ Successfully connected to Companion button API")
                print(f"✓ Button at Page {page}, Row {row}, Column {column} exists (tested without pressing)")
                return True
            elif response.status_code == 404:
                print(f"⚠ Button API works but no button found at Page {page}, Row {row}, Column {column}")
                print(f"  The button press API is available, but you may need to:")
                print(f"    1. Create buttons at the configured locations")
                print(f"    2. Update the BUTTON_MAPPINGS in the script")
                return True  # API works, just no button at that location
            else:
                print(f"✗ Companion button API returned HTTP {response.status_code}")
                if response.text:
                    print(f"  Response: {response.text[:100]}")
                return False

        except requests.exceptions.RequestException as e:
            print(f"✗ Network error testing button API: {e}")
            return False

    def _print_mappings(self):
        """Print current button and combo mappings."""
        print("\nButton mappings:")
        for key_code, action in self.key_mapping.items():
            key_name = ecodes.KEY[key_code]
            if action['type'] == 'companion':
                print(f"  {key_name} → Companion Page {action['page']}, Row {action['row']}, Col {action['col']}")
            elif action['type'] == 'http':
                print(f"  {key_name} → {action.get('method', 'POST')} {action['url']}")
        if self.combo_mapping:
            print("\nCombo mappings:")
            for (mod_code, act_code), action in self.combo_mapping.items():
                mod_name = ecodes.KEY[mod_code]
                act_name = ecodes.KEY[act_code]
                print(f"  {mod_name}+{act_name} → {action.get('method', 'POST')} {action['url']}")

    def _event_loop(self):
        """Run the event loop on the current device. Returns on device disconnect."""
        loop_start = time.time()
        for event in self.device.read_loop():
            if not self.running:
                self.logger.info("Main event loop exiting (running=False)")
                return True  # Clean exit
            self.handle_key_event(event)

            # Periodic health check every 60 seconds
            now = time.time()
            if now - loop_start > 60:
                queue_stats = self.get_queue_stats()
                self.logger.info(f"🎮 Event loop health check: {self.event_count} events processed")
                self.logger.info(f"📊 Queue stats: {queue_stats['queued']} queued, {queue_stats['processed']} processed, {queue_stats['failed']} failed, {queue_stats['queue_size']} pending")
                if self.api_call_count > 0:
                    avg_api_time = self.total_api_time / self.api_call_count
                    self.logger.info(f"⚡ API performance: {self.api_call_count} calls, avg {avg_api_time:.3f}s/call")
                with self.state_lock:
                    pressed_count = len(self.pressed_buttons_threadsafe)
                if pressed_count > 0:
                    self.logger.info(f"🔘 Currently holding {pressed_count} buttons")
                loop_start = now
        return True  # read_loop ended normally

    def run(self):
        """Main run loop with automatic device reconnection."""
        print("Bitfocus Companion Keyboard Controller")
        print("=" * 40)

        # Test Companion connection first
        if not self.test_companion_connection():
            print("\nPlease start Companion and try again.")
            return False

        # List available devices
        print("\nScanning for input devices...")
        self.list_input_devices()

        # Find keyboard device
        self.device = self.find_keyboard_device()
        if not self.device:
            print("✗ No suitable keyboard device found!")
            print("Make sure your USB keyboard is connected and try again.")
            return False

        try:
            self.device.grab()
            print(f"\n✓ Grabbed exclusive access to device (OS will not see key events)")
        except Exception as e:
            print(f"⚠ Could not grab device exclusively: {e}")

        print(f"\n✓ Using device: {self.device.name}")
        print(f"✓ Device path: {self.device.path}")
        self._print_mappings()
        print(f"\nListening for key presses... (Ctrl+C to exit)")
        print("-" * 40)
        self.logger.info("🎮 Main event loop started, waiting for keyboard events...")

        while self.running:
            try:
                self._event_loop()
                if not self.running:
                    break

            except PermissionError:
                print(f"✗ Permission denied accessing {self.device.path}")
                print("This script must be run with sudo privileges.")
                return False

            except OSError as e:
                # Device disconnected (errno 19 = ENODEV)
                self.logger.warning(f"🔌 Device disconnected: {e}")
                print(f"\n⚠ Keyboard disconnected: {e}")

                # Clean up old device
                try:
                    self.device.close()
                except Exception:
                    pass
                self.device = None

                # Clear held key state
                self.held_keys.clear()
                self.modifier_used.clear()
                with self.state_lock:
                    self.pressed_buttons_threadsafe.clear()

                # Drain the HTTP queue to prevent stale requests
                while not self.http_queue.empty():
                    try:
                        self.http_queue.get_nowait()
                    except queue.Empty:
                        break

                # Wait and scan for device to reappear
                reconnect_interval = 3
                print(f"Waiting for keyboard to reconnect (checking every {reconnect_interval}s)...")
                while self.running:
                    time.sleep(reconnect_interval)
                    self.device = self.find_keyboard_device()
                    if self.device:
                        self.logger.info(f"🎮 Device reconnected: {self.device.name} at {self.device.path}")
                        print(f"\n✓ Keyboard reconnected: {self.device.name}")
                        print(f"✓ Device path: {self.device.path}")
                        try:
                            self.device.grab()
                            print("✓ Grabbed exclusive access to device")
                        except Exception as e:
                            print(f"⚠ Could not grab device exclusively: {e}")
                        print("Resuming key listening...")
                        print("-" * 40)
                        break

            except Exception as e:
                self.logger.error(f"Unexpected error: {type(e).__name__}: {e}")
                print(f"✗ Unexpected error: {e}")
                return False

        # Clean up
        if self.device:
            try:
                self.device.close()
            except Exception:
                pass

        return True

def main():
    """Main function."""
    import argparse
    import os

    # Parse command line arguments
    parser = argparse.ArgumentParser(description="Bitfocus Companion Keyboard Controller")
    parser.add_argument("--host", default="localhost", help="Companion host (default: localhost)")
    parser.add_argument("--port", type=int, default=8000, help="Companion port (default: 8000)")
    parser.add_argument("--api-key", help="Companion API key (if authentication required)")
    parser.add_argument("--test-only", action="store_true", help="Test connection and exit")
    parser.add_argument("--list-devices", action="store_true", help="List input devices and exit")

    args = parser.parse_args()

    # Check if running as root (only required for keyboard access, not for test)
    if not args.test_only and not args.list_devices and os.geteuid() != 0:
        print("This script requires sudo privileges to access input devices.")
        print("Please run: sudo python3 companion_keyboard_controller.py")
        print("Or use --test-only to test connection without keyboard access.")
        return

    controller = CompanionController(
        companion_host=args.host,
        companion_port=args.port,
        api_key=args.api_key
    )

    if args.list_devices:
        controller.list_input_devices()
        return

    if args.test_only:
        if controller.test_companion_connection():
            print("✓ Connection test passed!")
        else:
            print("✗ Connection test failed!")
        return

    controller.run()

if __name__ == "__main__":
    main()