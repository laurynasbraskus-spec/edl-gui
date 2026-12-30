"""Device states and which action each one allows. The server enforces this table;
the web page only mirrors it."""

NO_DEVICE = "no_device"        # nothing on USB
ANDROID = "android"            # reachable over adb
EDL = "edl"                    # 9008 on USB, nobody has talked to it yet
SAHARA = "sahara"              # boot ROM is waiting for a loader
MEMORY_DUMP = "memory_dump"    # crashed into Sahara memory debug
FIREHOSE = "firehose"          # loader is running and configured
RESTARTING = "restarting"      # we sent a reset, waiting for USB to follow
DISCONNECTED = "disconnected"  # USB went away in the middle of a session
FAULT = "fault"                # needs a reconnect before anything else

# States in which a session is open, so losing USB is worth reporting.
SESSION = {SAHARA, MEMORY_DUMP, FIREHOSE}

ACTIONS = {
    "reboot_edl": {ANDROID},
    "connect": {EDL, FAULT},
    "load": {SAHARA},
    "partitions": {FIREHOSE},
    "read": {FIREHOSE},
    "reset": {SAHARA, MEMORY_DUMP, FIREHOSE},
}

FIREHOSE_RESET_MODES = ("reset", "off", "edl")


def reset_modes(state):
    """Sahara knows a single reset; Firehose takes a power mode."""
    if state == FIREHOSE:
        return list(FIREHOSE_RESET_MODES)
    return ["reset"] if state in ACTIONS["reset"] else []


def allowed(state, busy, link):
    if busy:
        return ["cancel"]
    names = [name for name, states in ACTIONS.items() if state in states]
    if state == FAULT and link != "edl":
        names.remove("connect")
    return names
