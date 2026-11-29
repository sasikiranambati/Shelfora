"""Create the assets used by mobile_capture_check.cjs in OUT_DIR:
cam.y4m (fake camera video of a photographed invoice), gallery_p2.jpg, gallery_p3.jpg.

    backend/.venv/bin/python scripts/e2e/prepare_mobile_assets.py OUT_DIR
"""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np


def _write_y4m_still(bgr_frame: np.ndarray, dest: Path, frames: int = 20, fps: int = 10) -> None:
    """Write a raw YUV4MPEG2 (yuv420p) clip accepted by Chromium --use-file-for-fake-video-capture."""
    h, w = bgr_frame.shape[:2]
    yuv_i420 = cv2.cvtColor(bgr_frame, cv2.COLOR_BGR2YUV_I420).tobytes()
    header = f"YUV4MPEG2 W{w} H{h} F{fps}:1 Ip A1:1 C420jpeg\n".encode("ascii")
    frame_hdr = b"FRAME\n"
    with dest.open("wb") as fh:
        fh.write(header)
        for _ in range(frames):
            fh.write(frame_hdr)
            fh.write(yuv_i420)


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend" / "tests"))
from real_world_validation import photograph  # noqa: E402

out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)
fx = ROOT / "backend" / "tests" / "fixtures" / "ground_truth"
gt = json.loads((fx / "ground_truth.json").read_text(encoding="utf-8"))
p1 = cv2.imread(str(fx / "invoices" / gt["TC24_dairy_and_staples"]["filename"]))
p2 = cv2.imread(str(fx / "invoices" / gt["TC29_flours_and_pulses"]["filename"]))
frame = cv2.resize(cv2.imdecode(np.frombuffer(photograph(p1, "tilted", 5), np.uint8), 1), (1600, 1200))
cv2.imwrite(str(out / "cam_frame.png"), frame)
cv2.imwrite(str(out / "gallery_p2.jpg"), cv2.imdecode(np.frombuffer(photograph(p2, "upside_down", 9), np.uint8), 1))
cv2.imwrite(str(out / "gallery_p3.jpg"), cv2.imdecode(np.frombuffer(photograph(p1, "shadow", 11), np.uint8), 1))
y4m_path = out / "cam.y4m"
ffmpeg_bin = shutil.which("ffmpeg")
if ffmpeg_bin:
    subprocess.run([ffmpeg_bin, "-loglevel", "error", "-y", "-loop", "1", "-i", str(out / "cam_frame.png"), "-t", "2",
                    "-r", "10", "-pix_fmt", "yuv420p", str(y4m_path)], check=True)
else:
    _write_y4m_still(frame, y4m_path, frames=20, fps=10)
print(f"assets written to {out}")
