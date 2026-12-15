"""Does the voice package pickle allow-list accept real GPT-SoVITS weight files, and refuse a crafted one?

    core\.venv\Scripts\python -I scripts\dev\check_voice_pickles.py <folder with .ckpt and .pth files>

Reads each *.ckpt and *.pth in the folder (never copies, never loads a pickle: voicepack.pickle_globals reads the
streams with zipfile and pickletools), prints the globals each one imports, and exits 1 if the allow-list refuses
any real file. Then it builds a crafted file in memory (one that would run os.system if it were loaded) and
checks that is refused. Dev only: not part of the suite, because the real files are the owner's and are not in the
repo. The folder is required: there is no default."""
import io
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))
from connor.voice import voicepack  # noqa: E402


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: check_voice_pickles.py <folder with .ckpt and .pth files>")
        return 2
    folder = Path(sys.argv[1])
    files = sorted(p for p in folder.glob("*") if p.suffix in (".ckpt", ".pth"))
    if not files:
        print(f"no .ckpt or .pth files in {folder}")
        return 2
    bad = 0
    for p in files:
        try:
            globs = voicepack.pickle_globals(p)
            voicepack.check_pickle(p)
            print(f"ACCEPTED  {p.name}  ({p.stat().st_size // 1024 // 1024} MB)  globals: "
                  + ", ".join(sorted({f'{m}.{n}' for m, n in globs})))
        except voicepack.VoicePackError as e:
            bad += 1
            print(f"REFUSED   {p.name}: {e}")
    crafted = io.BytesIO()
    with zipfile.ZipFile(crafted, "w") as z:
        z.writestr("archive/data.pkl", b"cos\nsystem\n(S'echo crafted'\ntR.")       # never loaded
    try:
        voicepack.check_pickle(crafted)
        print("NOT REFUSED  the crafted file (os.system) was accepted: the allow-list is too wide")
        bad += 1
    except voicepack.VoicePackError as e:
        print(f"REFUSED   crafted file, as it should be: {e}")
    print("OK" if not bad else f"{bad} problem(s)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
