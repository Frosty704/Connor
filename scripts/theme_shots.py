"""Write what the core itself draws in VR (toast, pop-up card, caption, subtitles) for every color
preset, as PNGs, so they can be looked at without a headset. Touches nothing but the folder it's
given: no settings, no SteamVR, no running Connor.

    core\\.venv\\Scripts\\python scripts\\theme_shots.py %TEMP%\\connor\\vr-colors
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))

from connor import theme  # noqa: E402
from connor.modules.live_translation.subtitles import layout  # noqa: E402
from connor.vr import popup, render  # noqa: E402


def main(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    asked, reply = "What is the weather like this weekend", "Mostly sunny on Saturday and a little rain on Sunday."
    for preset in theme.PRESETS:
        theme.activate({"preset": preset})
        shots = {
            "toast-info": render.toast("Timer", "The oven timer is done.", "info"),
            "toast-warn": render.toast("Careful", "This one needs a look.", "warn"),
            "toast-error": render.toast("Error", "That did not work.", "error"),
            "toast-alarm": render.toast("Alarm", "Time to go.", "alarm"),
            "caption": render.transcript(asked, "final", reply),
            "card": popup.render_card("fact_check", {"verdict": "true", "claim": asked, "summary": reply}),
            "subtitles": layout("Wo ist der Bahnhof?", "Where is the train station?", True, "de", "en"),
        }
        for name, img in shots.items():
            img.save(out / f"{preset}-{name}.png")
    theme.activate(None)
    print(f"wrote {len(theme.PRESETS)} presets to {out}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(Path(sys.argv[1]))
