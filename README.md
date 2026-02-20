# Bitfocus Companion Keyboard Controller

Controls Companion buttons directly via HTTP API using USB keyboard input.

## Features

- Direct button triggering (no custom variables needed)
- Press-and-hold support (button stays pressed while key is held)
- Retry mechanism for failed API calls
- Support for API authentication
- Improved error handling and connection reliability
- Easy configuration of button mappings
- Automatic button release on script exit

## Requirements

- sudo privileges (to access input devices, not needed for `--test-only`)
- Python 3
- evdev library: `pip install evdev`
- requests library: `pip install requests`

## Installation

1. Clone this repository:
   ```bash
   git clone <repository-url>
   cd keycontrol
   ```

2. Install required Python packages:
   ```bash
   pip install evdev requests
   ```

3. (Optional) Install as a systemd service:
   ```bash
   sudo cp companion-keyboard-controller.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable companion-keyboard-controller
   sudo systemctl start companion-keyboard-controller
   ```

## Usage

### Basic usage with default settings (localhost:8000)
```bash
sudo python3 companion_keyboard_controller.py
```

### Test connection without keyboard access
```bash
python3 companion_keyboard_controller.py --test-only
```

### Use custom host and port
```bash
sudo python3 companion_keyboard_controller.py --host 192.168.1.100 --port 8080
```

### Use with API authentication
```bash
sudo python3 companion_keyboard_controller.py --api-key your_api_key
```

### List available input devices
```bash
sudo python3 companion_keyboard_controller.py --list-devices
```

## Configuration

Edit the `BUTTON_MAPPINGS` dictionary in `companion_keyboard_controller.py` to configure your key mappings:

```python
BUTTON_MAPPINGS = {
    # Keyboard Key  # Page, Row, Column  # Description
    1:              (1, 0, 0),            # KEY_1 → Page 1, Row 0, Column 0
    2:              (1, 0, 2),            # KEY_2 → Page 1, Row 0, Column 2
    3:              (1, 0, 1),            # KEY_3 → Page 1, Row 0, Column 1
    # Add more mappings as needed
}
```

## Systemd Service

The included `companion-keyboard-controller.service` file allows you to run the controller as a system service that starts automatically on boot.

## License

This project is open source and available under standard licensing terms.