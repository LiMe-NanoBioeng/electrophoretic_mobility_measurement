"""Compare analysis.py with the MATLAB results saved in 20220818/matlab.mat (read-only).

    python validate_2022.py ..\\..\\20220818\\matlab.mat

Also checks that every image was paired with the log from the same run. The log name
is normally about 4 minutes later than the image name.
"""
import re
import sys
from datetime import datetime

import numpy as np
from scipy.io import loadmat

from analysis import arrival_times, mobility, split_marker


def stamps(s):
    image, log = (str(p).replace("\\", "/").split("/")[-1] for p in (s.ImageFile, s.TxtFile))
    a = datetime.strptime("20" + re.search(r"(\d{6}_\d{6})\.TIF", image, re.I)[1], "%Y%m%d_%H%M%S")
    b = datetime.strptime(log[:14], "%Y%m%d%H%M%S")
    return image, log, (b - a).total_seconds()


def main(path):
    rows = np.atleast_1d(loadmat(path, variable_names=["MobilityStruct"], squeeze_me=True,
                                 struct_as_record=False)["MobilityStruct"])
    d_marker, d_mob = [], []
    print("row image -> MATLAB marker s / Python marker s; mobilities x1e-9")
    for i, s in enumerate(rows):
        image, log, offset = stamps(s)
        elp, time = np.atleast_2d(s.elp), np.atleast_2d(s.time)
        peaks = np.atleast_1d(s.peakN)
        found = {j + 1: arrival_times(time[j], elp[j], int(n)) for j, n in enumerate(peaks)}
        marker, rest = split_marker(found, int(s.markerCh))
        py = np.sort([mobility(s.L, s.E, marker, t) for _, t in rest])
        ml = np.sort(np.atleast_1d(s.Mobility).astype(float))
        d_marker.append(marker - s.tarrivalmarker)
        same = len(py) == len(ml)
        if same:
            d_mob.extend(py - ml)
        flag = "" if 200 < offset < 270 else f"   <-- WRONG LOG? {log} is {offset / 60:.1f} min later"
        print(f"{i:2} {image:38} {s.tarrivalmarker:7.3f} / {marker:7.3f}; "
              f"{np.round(ml * 1e9, 2)} / {np.round(py * 1e9, 2)}{'' if same else '  PEAK COUNT'}{flag}")
    d_marker, d_mob = np.abs(d_marker), np.abs(d_mob)
    print(f"\nmarker time |difference|: median {np.median(d_marker):.4f} s, max {d_marker.max():.4f} s")
    print(f"mobility |difference|: median {np.median(d_mob):.2e}, max {d_mob.max():.2e} m2/Vs")


if __name__ == "__main__":
    main(sys.argv[1])
