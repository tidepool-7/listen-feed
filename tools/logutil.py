"""Public-log helper. Actions logs are public. Never pass email or episode text."""
import sys


def log(message):
    text = str(message)
    if "\n" in text or len(text) > 300:
        text = "log line suppressed"
    sys.stdout.write(text + "\n")
    sys.stdout.flush()
