"""Select the requested TV output without changing an RDP session's routing."""
import json
import subprocess

HDMI = "alsa_output.pci-0000_00_03.0.hdmi-stereo"


def hdmi_fallback_active():
    from pathlib import Path
    try:
        path = Path.home() / ".config/game-room/audio-fallback.json"
        return json.loads(path.read_text()).get("active") is True
    except (OSError, ValueError, AttributeError):
        return False


def tv_output(env, *, require_hdmi=True):
    result = dict(env)
    if env.get("DISPLAY", "").split(".")[0] != ":0" or env.get("XRDP_SESSION") == "1":
        return result
    sinks = json.loads(subprocess.check_output(["pactl", "-f", "json", "list", "sinks"], env=env, text=True, timeout=4))
    sink = next((s for s in sinks if s["name"] == HDMI), None)
    if sink is not None and hdmi_fallback_active():
        # The TV guard moved sound to the computer's own speaker after HDMI dropouts;
        # follow the current default instead of forcing HDMI.
        return result
    if sink is None:
        if require_hdmi:
            raise RuntimeError("HDMI audio is unavailable. Turn on the TV and reopen the stream.")
        return result
    result.update(PULSE_SINK=sink["name"], SDL_AUDIODRIVER="pulseaudio", SDL_AUDIO_DEVICE_NAME=sink["description"])
    return result
